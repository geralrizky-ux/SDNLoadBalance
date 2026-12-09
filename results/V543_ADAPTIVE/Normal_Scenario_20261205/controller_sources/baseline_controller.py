from ryu.base import app_manager
from ryu.controller import ofp_event
from ryu.controller.handler import (
    CONFIG_DISPATCHER,
    MAIN_DISPATCHER,
    DEAD_DISPATCHER,
    set_ev_cls,
)
from ryu.ofproto import ofproto_v1_3
from ryu.lib.packet import (
    packet, ethernet, ether_types, ipv4, tcp, udp
)
from ryu.lib import hub
import time


class AdaptiveController(app_manager.RyuApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    # DPID aktual dari empat switch GNS3.
    S1 = 0x5e8ad40ab841
    S2 = 0x6a78e4b45c44
    S3 = 0xeea535180b45
    S4 = 0x3e0bc652a744

    # Flooding dibatasi untuk mengurangi risiko loop broadcast.
    FLOOD_PORTS = {
        S1: [1, 2, 3],
        S2: [1, 2, 3],
        S3: [1, 3],
        S4: [1, 3],
    }

    # Format hop: (DPID, port_masuk, port_keluar).
    # H1 = 10.0.0.1 pada S1 port 3.
    # H2 = 10.0.0.2 pada S4 port 3.
    FORWARD_PATHS = {
        "A": [
            (S1, 3, 1),
            (S2, 1, 2),
            (S4, 1, 3),
        ],
        "B": [
            (S1, 3, 2),
            (S3, 1, 2),
            (S4, 2, 3),
        ],
    }

    REVERSE_PATHS = {
        "A": [
            (S4, 3, 1),
            (S2, 2, 1),
            (S1, 1, 3),
        ],
        "B": [
            (S4, 3, 2),
            (S3, 2, 1),
            (S1, 2, 3),
        ],
    }

    # Kapasitas nominal dalam Mbps.
    # Port lain menggunakan asumsi 100 Mbps.
    PORT_CAPACITY_MBPS = {
        (S2, 1): 50.0,
        (S2, 2): 50.0,
        (S4, 1): 50.0,
        (S3, 2): 100.0,
        (S4, 2): 100.0,
    }
    DEFAULT_CAPACITY_MBPS = 100.0
    MIGRATION_COOLDOWN_SEC = 15.0
    FLOW_HOLD_DOWN_SEC = 30.0
    REQUIRED_STABLE_SAMPLES = 3

    def __init__(self, *args, **kwargs):
        super(AdaptiveController, self).__init__(*args, **kwargs)

        self.datapaths = {}
        self.mac_to_port = {}
        self.port_stats = {}
        self.port_rate_mbps = {}
        self.flow_stats_previous = {}
        self.flow_rate_mbps = {}
        self.flow_path_uncertain = set()
        self.flow_observed_path = {}
        self.tie_next = "A"
        # Menjaga pilihan jalur tetap konsisten per aliran.
        self.flow_path_cache = {}
        self.flow_details = {}
        self.last_migration_time = 0.0
        self.migration_candidate_counts = {}
        self.flow_last_migration = {}
        self.barrier_waiters = {}

        self.logger.info("Adaptive GNS3 controller v4 started")
        self.monitor_thread = hub.spawn(self._monitor)
        # Baseline: adaptive migration dinonaktifkan.

    @set_ev_cls(
        ofp_event.EventOFPSwitchFeatures,
        CONFIG_DISPATCHER
    )
    def switch_features_handler(self, ev):
        dp = ev.msg.datapath
        parser = dp.ofproto_parser
        ofp = dp.ofproto

        # Hapus flow lama saat switch terhubung.
        dp.send_msg(parser.OFPFlowMod(
            datapath=dp,
            command=ofp.OFPFC_DELETE,
            out_port=ofp.OFPP_ANY,
            out_group=ofp.OFPG_ANY,
        ))

        # Buat ulang meter bottleneck pada S2.
        if dp.id == self.S2:
            dp.send_msg(parser.OFPMeterMod(
                datapath=dp,
                command=ofp.OFPMC_DELETE,
                flags=0,
                meter_id=1,
                bands=[],
            ))

            dp.send_msg(parser.OFPMeterMod(
                datapath=dp,
                command=ofp.OFPMC_ADD,
                flags=ofp.OFPMF_KBPS | ofp.OFPMF_BURST,
                meter_id=1,
                bands=[
                    parser.OFPMeterBandDrop(
                        rate=50000,
                        burst_size=1000,
                    )
                ],
            ))

            self.logger.info(
                "METER_CONFIGURED dpid=%016x meter=1 rate=50000kbps",
                dp.id,
            )

        # Paket yang belum cocok dikirim ke controller.
        actions = [
            parser.OFPActionOutput(
                ofp.OFPP_CONTROLLER,
                ofp.OFPCML_NO_BUFFER
            )
        ]
        dp.send_msg(parser.OFPFlowMod(
            datapath=dp,
            priority=0,
            match=parser.OFPMatch(),
            instructions=[
                parser.OFPInstructionActions(
                    ofp.OFPIT_APPLY_ACTIONS,
                    actions
                )
            ],
        ))

        self.logger.info(
            "Switch ready: dpid=%016x", dp.id
        )

    @set_ev_cls(
        ofp_event.EventOFPStateChange,
        [MAIN_DISPATCHER, DEAD_DISPATCHER]
    )
    def state_change_handler(self, ev):
        dp = ev.datapath

        if ev.state == MAIN_DISPATCHER:
            self.datapaths[dp.id] = dp
            self.logger.info(
                "Switch active: dpid=%016x", dp.id
            )

        elif ev.state == DEAD_DISPATCHER:
            self.datapaths.pop(dp.id, None)

    @set_ev_cls(
        ofp_event.EventOFPFlowRemoved,
        MAIN_DISPATCHER
    )
    def flow_removed_handler(self, ev):
        msg = ev.msg
        dp = msg.datapath

        if msg.reason != dp.ofproto.OFPRR_IDLE_TIMEOUT:
            return

        match = msg.match
        src = match.get("ipv4_src")
        dst = match.get("ipv4_dst")
        proto = match.get("ip_proto")

        if {src, dst} != {"10.0.0.1", "10.0.0.2"}:
            return

        direction = (
            "forward" if src == "10.0.0.1" else "reverse"
        )
        source_dpid = (
            self.S1 if direction == "forward" else self.S4
        )

        # Hanya kedaluwarsa pada switch sumber yang menghapus
        # catatan flow; timeout pada hop downstream diabaikan.
        if dp.id != source_dpid:
            return

        sport = match.get("tcp_src")
        dport = match.get("tcp_dst")

        if proto == 17:
            sport = match.get("udp_src")
            dport = match.get("udp_dst")

        flow_key = (src, dst, proto, sport, dport)

        self.flow_details.pop(flow_key, None)
        self.flow_stats_previous.pop(flow_key, None)
        self.flow_rate_mbps.pop(flow_key, None)
        self.flow_path_uncertain.discard(flow_key)
        self.flow_observed_path.pop(flow_key, None)
        self.flow_path_cache.pop(flow_key, None)
        self.migration_candidate_counts.pop(flow_key, None)
        self.flow_last_migration.pop(flow_key, None)

        self.logger.info(
            "FLOW_EXPIRED direction=%s src=%s dst=%s "
            "proto=%s sport=%s dport=%s",
            direction, src, dst, proto, sport, dport
        )

    def _monitor(self):
        # Ambil statistik port setiap 3 detik.
        while True:
            for dp in list(self.datapaths.values()):
                req = dp.ofproto_parser.OFPPortStatsRequest(
                    dp, 0, dp.ofproto.OFPP_ANY
                )
                dp.send_msg(req)

            # FlowStats hanya diminta dari switch sumber:
            # S1 untuk forward dan S4 untuk reverse.
            for dpid in (self.S1, self.S4):
                dp = self.datapaths.get(dpid)
                if dp is None:
                    continue

                flow_req = dp.ofproto_parser.OFPFlowStatsRequest(dp)
                dp.send_msg(flow_req)

            hub.sleep(3)

    @set_ev_cls(
        ofp_event.EventOFPFlowStatsReply,
        MAIN_DISPATCHER
    )
    def flow_stats_reply_handler(self, ev):
        dp = ev.msg.datapath
        now = time.time()

        for stat in ev.msg.body:
            if stat.priority != 100:
                continue

            match = stat.match
            src = match.get("ipv4_src")
            dst = match.get("ipv4_dst")
            proto = match.get("ip_proto")

            if src is None or dst is None or proto is None:
                continue

            if {src, dst} != {"10.0.0.1", "10.0.0.2"}:
                continue

            direction = (
                "forward" if src == "10.0.0.1" else "reverse"
            )
            source_dpid = (
                self.S1 if direction == "forward" else self.S4
            )

            if dp.id != source_dpid:
                continue

            sport = match.get("tcp_src")
            dport = match.get("tcp_dst")

            if proto == 17:
                sport = match.get("udp_src")
                dport = match.get("udp_dst")

            flow_key = (src, dst, proto, sport, dport)

            if flow_key not in self.flow_details:
                continue

            # Baca output port dari instruksi OpenFlow aktual.
            output_port = None
            for instruction in stat.instructions:
                if instruction.type != dp.ofproto.OFPIT_APPLY_ACTIONS:
                    continue

                for action in instruction.actions:
                    if action.type == dp.ofproto.OFPAT_OUTPUT:
                        output_port = action.port
                        break

                if output_port is not None:
                    break

            # Port sumber 1 = A dan 2 = B.
            observed_path = {
                1: "A",
                2: "B",
            }.get(output_port)

            if observed_path is not None:
                self.flow_observed_path[flow_key] = observed_path
                cached_path = self.flow_path_cache.get(flow_key)

                if cached_path != observed_path:
                    self.logger.warning(
                        "FLOW_PATH_RECONCILED direction=%s "
                        "sport=%s dport=%s cached=%s observed=%s "
                        "output_port=%s",
                        direction, sport, dport,
                        cached_path, observed_path, output_port
                    )

                    self.flow_path_cache[flow_key] = observed_path

                if flow_key in self.flow_path_uncertain:
                    self.flow_path_uncertain.discard(flow_key)
                    self.logger.info(
                        "FLOW_PATH_VERIFIED direction=%s "
                        "sport=%s dport=%s path=%s output_port=%s",
                        direction, sport, dport,
                        observed_path, output_port
                    )

            elif flow_key in self.flow_path_uncertain:
                self.logger.warning(
                    "FLOW_PATH_STILL_UNCERTAIN sport=%s dport=%s",
                    sport, dport
                )
                continue

            previous = self.flow_stats_previous.get(flow_key)
            byte_count = stat.byte_count

            self.flow_stats_previous[flow_key] = (
                byte_count,
                now,
            )

            if previous is None:
                continue

            old_bytes, old_time = previous
            elapsed = now - old_time

            if elapsed <= 0 or byte_count < old_bytes:
                continue

            rate_mbps = (
                (byte_count - old_bytes) * 8
                / elapsed / 1_000_000
            )

            self.flow_rate_mbps[flow_key] = rate_mbps

            self.logger.info(
                "FLOW_METRIC direction=%s src=%s dst=%s "
                "proto=%s sport=%s dport=%s rate=%.3fMbps",
                direction,
                src,
                dst,
                proto,
                sport,
                dport,
                rate_mbps,
            )

    @set_ev_cls(
        ofp_event.EventOFPPortStatsReply,
        MAIN_DISPATCHER
    )
    def port_stats_reply_handler(self, ev):
        dp = ev.msg.datapath
        now = time.time()

        for stat in ev.msg.body:
            # Abaikan port LOCAL OpenFlow.
            if stat.port_no >= 0xffffff00:
                continue

            key = (dp.id, stat.port_no)
            old = self.port_stats.get(key)

            self.port_stats[key] = (
                stat.tx_bytes,
                stat.rx_bytes,
                now,
            )

            # Sampel pertama menjadi baseline penghitung.
            if old is None:
                continue

            elapsed = now - old[2]
            if elapsed <= 0:
                continue

            tx_delta = max(0, stat.tx_bytes - old[0])
            rx_delta = max(0, stat.rx_bytes - old[1])

            # Estimasi laju berdasarkan delta byte.
            # Menggunakan arah tertinggi agar tidak menjumlahkan
            # trafik TX dan RX pada link yang sama dua kali.
            rate = (
                max(tx_delta, rx_delta)
                * 8 / elapsed / 1_000_000
            )
            self.port_rate_mbps[key] = rate

            capacity = self.PORT_CAPACITY_MBPS.get(
                key, self.DEFAULT_CAPACITY_MBPS
            )
            utilization = min(1.0, rate / capacity)

            self.logger.info(
                "PORT_METRIC dpid=%016x port=%d "
                "rate=%.3fMbps util=%.1f%% capacity=%.1fMbps",
                dp.id,
                stat.port_no,
                rate,
                utilization * 100,
                capacity,
            )

    def _path_metrics(self, path_name, direction):
        # Pilih definisi jalur sesuai arah trafik.
        path_map = (
            self.FORWARD_PATHS
            if direction == "forward"
            else self.REVERSE_PATHS
        )

        hops = path_map[path_name]

        # Gunakan port keluar pada setiap link antar-switch.
        # Hop terakhir menuju host tidak dihitung.
        edges = [
            (dpid, out_port)
            for dpid, in_port, out_port in hops[:-1]
        ]

        utils = []

        for key in edges:
            rate = self.port_rate_mbps.get(key, 0.0)
            capacity = self.PORT_CAPACITY_MBPS.get(
                key, self.DEFAULT_CAPACITY_MBPS
            )
            utils.append(min(1.0, rate / capacity))

        max_util = max(utils, default=0.0)

        # Estimasi delay antrean, bukan pengukuran RTT langsung.
        delay_est_ms = (
            2.0
            + 5.0 * max_util / max(0.05, 1.0 - max_util)
        )

        # Skor lebih rendah lebih diutamakan.
        score = (
            0.65 * max_util
            + 0.35 * min(delay_est_ms / 50.0, 1.0)
        )

        return max_util, delay_est_ms, score, hops

    def _projected_path_utilization(
        self, path_name, direction, additional_flow_mbps
    ):
        path_map = (
            self.FORWARD_PATHS
            if direction == "forward"
            else self.REVERSE_PATHS
        )
        hops = path_map[path_name]
        edges = [
            (dpid, out_port)
            for dpid, in_port, out_port in hops[:-1]
        ]

        projected_utils = []
        for key in edges:
            # Jangan mengasumsikan kapasitas tersedia jika
            # statistik port belum pernah diterima.
            if key not in self.port_rate_mbps:
                return float("inf")

            current_rate = self.port_rate_mbps[key]
            capacity = self.PORT_CAPACITY_MBPS.get(
                key, self.DEFAULT_CAPACITY_MBPS
            )

            if capacity <= 0:
                return float("inf")

            projected_utils.append(
                (current_rate + additional_flow_mbps) / capacity
            )

        return max(projected_utils, default=float("inf"))

    def _choose_path(self, direction):
        # Baseline: static routing melalui Path A.
        path_map = (
            self.FORWARD_PATHS
            if direction == "forward"
            else self.REVERSE_PATHS
        )
        chosen = "A"
        hops = path_map[chosen]

        self.logger.info(
            "BASELINE_STATIC_SELECT direction=%s path=A",
            direction,
        )

        return chosen, hops

    @set_ev_cls(ofp_event.EventOFPBarrierReply, MAIN_DISPATCHER)
    def barrier_reply_handler(self, ev):
        key = (ev.msg.datapath.id, ev.msg.xid)
        waiter = self.barrier_waiters.get(key)
        if waiter is not None:
            waiter.set()

    def _wait_for_barriers(self, dpids, timeout=3.0):
        unique_dpids = list(dict.fromkeys(dpids))
        pending = []

        for dpid in unique_dpids:
            if dpid not in self.datapaths:
                self.logger.error(
                    "BARRIER_ABORT datapath_unavailable dpid=%016x",
                    dpid
                )
                return False

        for dpid in unique_dpids:
            dp = self.datapaths[dpid]
            req = dp.ofproto_parser.OFPBarrierRequest(dp)
            dp.set_xid(req)
            key = (dp.id, req.xid)
            waiter = hub.Event()
            self.barrier_waiters[key] = waiter
            pending.append((key, waiter))
            dp.send_msg(req)

        success = True
        try:
            for key, waiter in pending:
                try:
                    with hub.Timeout(timeout):
                        waiter.wait()
                except hub.Timeout:
                    self.logger.error(
                        "BARRIER_TIMEOUT dpid=%016x xid=%s",
                        key[0], key[1]
                    )
                    success = False
        finally:
            for key, _ in pending:
                self.barrier_waiters.pop(key, None)

        return success

    def _delete_path(self, path, match_fields):
        # Hapus hanya flow controller priority 100 yang cocok.
        for dpid, in_port, out_port in path:
            dp = self.datapaths.get(dpid)
            if dp is None:
                continue

            parser = dp.ofproto_parser
            ofp = dp.ofproto
            match = parser.OFPMatch(
                in_port=in_port,
                **match_fields
            )

            dp.send_msg(parser.OFPFlowMod(
                datapath=dp,
                command=ofp.OFPFC_DELETE_STRICT,
                priority=100,
                match=match,
                out_port=ofp.OFPP_ANY,
                out_group=ofp.OFPG_ANY,
            ))

    def _reevaluate_flows(self):
        # Evaluasi berkala; tidak mengubah flow saat metrik belum siap.
        while True:
            hub.sleep(3)

            for flow_key, details in list(self.flow_details.items()):
                if flow_key in self.flow_path_uncertain:
                    continue

                if (time.time() - self.last_migration_time
                        < self.MIGRATION_COOLDOWN_SEC):
                    continue
                direction, match_fields = details
                current = self.flow_path_cache.get(flow_key)

                if current not in ("A", "B"):
                    continue

                alternate = "B" if current == "A" else "A"
                current_metrics = self._path_metrics(
                    current, direction
                )
                alternate_metrics = self._path_metrics(
                    alternate, direction
                )

                # Tunggu sampai FlowStats memiliki sampel bandwidth.
                flow_rate = self.flow_rate_mbps.get(flow_key)
                if flow_rate is None:
                    self.migration_candidate_counts.pop(
                        flow_key, None
                    )
                    continue

                projected_alt_util = self._projected_path_utilization(
                    alternate, direction, flow_rate
                )
                capacity_available = projected_alt_util <= 0.85

                current_util = current_metrics[0]
                alternate_util = alternate_metrics[0]
                current_score = current_metrics[2]
                alternate_score = alternate_metrics[2]

                # Hindari migrasi karena fluktuasi kecil.
                congested = current_util >= 0.80
                utilization_improved = (
                    alternate_util <= current_util - 0.20
                )
                score_improved = (
                    alternate_score + 0.05 < current_score
                )

                now = time.time()

                # Setelah migrasi, tahan flow agar tidak langsung
                # berpindah kembali selama masa hold-down.
                last_move = self.flow_last_migration.get(
                    flow_key, 0.0
                )
                if now - last_move < self.FLOW_HOLD_DOWN_SEC:
                    self.migration_candidate_counts.pop(
                        flow_key, None
                    )
                    continue

                conditions_met = (
                    congested
                    and utilization_improved
                    and score_improved
                    and capacity_available
                )

                if not capacity_available:
                    self.logger.info(
                        "MIGRATION_BLOCKED_CAPACITY direction=%s "
                        "path=%s flow_rate=%.3fMbps "
                        "projected_util=%.1f%% limit=85.0%%",
                        direction,
                        alternate,
                        flow_rate,
                        projected_alt_util * 100,
                    )

                if not conditions_met:
                    self.migration_candidate_counts.pop(
                        flow_key, None
                    )
                    continue

                # Migrasi hanya setelah kondisi baik bertahan
                # selama beberapa siklus evaluasi.
                count = self.migration_candidate_counts.get(
                    flow_key, 0
                ) + 1
                self.migration_candidate_counts[flow_key] = count

                if count < self.REQUIRED_STABLE_SAMPLES:
                    continue

                self.migration_candidate_counts.pop(
                    flow_key, None
                )

                paths = (
                    self.FORWARD_PATHS
                    if direction == "forward"
                    else self.REVERSE_PATHS
                )

                self.logger.warning(
                    "PATH_MIGRATION direction=%s "
                    "src=%s dst=%s proto=%s sport=%s dport=%s "
                    "old=%s new=%s old_util=%.1f%% new_util=%.1f%% "
                    "old_score=%.3f new_score=%.3f",
                    direction,
                    flow_key[0],
                    flow_key[1],
                    flow_key[2],
                    flow_key[3],
                    flow_key[4],
                    current,
                    alternate,
                    current_util * 100,
                    alternate_util * 100,
                    current_score,
                    alternate_score,
                )

                # Make-before-break:
                # 1. Pasang hop downstream pada jalur baru terlebih dahulu.
                # 2. Alihkan switch sumber ke jalur baru.
                # 3. Hapus hop downstream jalur lama, tanpa menghapus
                #    aturan sumber yang baru saja diganti.
                old_path = paths[current]
                new_path = paths[alternate]

                # Path disusun dari switch sumber menuju tujuan.
                # _install_path memasang hop secara terbalik.
                if not self._install_path(new_path[1:], match_fields):
                    self.logger.error(
                        "MBB_ABORT phase=downstream_install "
                        "direction=%s src=%s dst=%s proto=%s "
                        "sport=%s dport=%s",
                        direction, *flow_key
                    )
                    continue

                # Tunggu konfirmasi pemasangan hop downstream.
                downstream_dpids = [hop[0] for hop in new_path[1:]]
                if not self._wait_for_barriers(downstream_dpids):
                    self.logger.error(
                        "MBB_ABORT phase=downstream direction=%s "
                        "src=%s dst=%s proto=%s sport=%s dport=%s",
                        direction, *flow_key
                    )
                    continue

                self.logger.info(
                    "MBB_DOWNSTREAM_CONFIRMED direction=%s "
                    "src=%s dst=%s proto=%s sport=%s dport=%s dpids=%s",
                    direction, *flow_key, downstream_dpids
                )

                # Alihkan switch sumber hanya setelah downstream siap.
                if not self._install_path(new_path[:1], match_fields):
                    self.logger.error(
                        "MBB_ABORT phase=source_install "
                        "direction=%s src=%s dst=%s proto=%s "
                        "sport=%s dport=%s",
                        direction, *flow_key
                    )
                    continue

                if not self._wait_for_barriers([new_path[0][0]]):
                    self.flow_path_uncertain.add(flow_key)
                    self.migration_candidate_counts.pop(
                        flow_key, None
                    )
                    self.logger.error(
                        "MBB_SOURCE_UNCONFIRMED direction=%s "
                        "src=%s dst=%s proto=%s sport=%s dport=%s "
                        "action=wait_for_flowstats",
                        direction, *flow_key
                    )
                    continue

                self.logger.info(
                    "MBB_SOURCE_CONFIRMED direction=%s "
                    "src=%s dst=%s proto=%s sport=%s dport=%s dpid=%016x",
                    direction, *flow_key, new_path[0][0]
                )

                self.flow_path_cache[flow_key] = alternate
                self.flow_path_uncertain.discard(flow_key)

                # Bersihkan hop lama selain switch sumber.
                old_downstream_dpids = [hop[0] for hop in old_path[1:]]
                self._delete_path(old_path[1:], match_fields)
                if not self._wait_for_barriers(old_downstream_dpids):
                    self.logger.warning(
                        "MBB_CLEANUP_UNCONFIRMED direction=%s "
                        "src=%s dst=%s proto=%s sport=%s dport=%s",
                        direction, *flow_key
                    )
                else:
                    self.logger.info(
                        "MBB_OLD_PATH_CLEANED direction=%s "
                        "src=%s dst=%s proto=%s sport=%s dport=%s dpids=%s",
                        direction, *flow_key, old_downstream_dpids
                    )

                self.last_migration_time = time.time()
                self.flow_last_migration[flow_key] = time.time()

    def _install_path(self, path, match_fields):
        # Pastikan semua datapath tersedia sebelum mengirim FlowMod.
        for dpid, in_port, out_port in path:
            if dpid not in self.datapaths:
                self.logger.error(
                    "FLOW_INSTALL_ABORT datapath_unavailable "
                    "dpid=%016x",
                    dpid,
                )
                return False

        # Siapkan switch tujuan terlebih dahulu agar flow di hilir
        # sudah dikirim sebelum flow pada switch sumber.
        for dpid, in_port, out_port in reversed(path):
            dp = self.datapaths.get(dpid)

            parser = dp.ofproto_parser
            match = parser.OFPMatch(
                in_port=in_port,
                **match_fields
            )
            actions = [
                parser.OFPActionOutput(out_port)
            ]

            instructions = []

            # Meter hanya untuk jalur A yang melewati S2.
            if dpid == self.S2:
                instructions.append(
                    parser.OFPInstructionMeter(1)
                )

            instructions.append(
                parser.OFPInstructionActions(
                    dp.ofproto.OFPIT_APPLY_ACTIONS,
                    actions,
                )
            )

            dp.send_msg(parser.OFPFlowMod(
                datapath=dp,
                priority=100,
                idle_timeout=60,
                flags=dp.ofproto.OFPFF_SEND_FLOW_REM,
                match=match,
                instructions=instructions,
            ))

            self.logger.info(
                "FLOW_INSTALL dpid=%016x in=%d out=%d",
                dpid, in_port, out_port
            )

        return True

    @set_ev_cls(
        ofp_event.EventOFPPacketIn,
        MAIN_DISPATCHER
    )
    def packet_in_handler(self, ev):
        msg = ev.msg
        dp = msg.datapath
        parser = dp.ofproto_parser
        ofp = dp.ofproto
        in_port = msg.match["in_port"]

        pkt = packet.Packet(msg.data)
        eth = pkt.get_protocol(ethernet.ethernet)

        if eth is None:
            return

        if eth.ethertype == ether_types.ETH_TYPE_LLDP:
            return

        src = eth.src
        dst = eth.dst

        self.mac_to_port.setdefault(dp.id, {})
        self.mac_to_port[dp.id][src] = in_port

        ip_pkt = pkt.get_protocol(ipv4.ipv4)

        # Adaptive routing untuk trafik H1 <-> H2.
        if (
            ip_pkt is not None
            and {ip_pkt.src, ip_pkt.dst}
            == {"10.0.0.1", "10.0.0.2"}
        ):
            direction = (
                "forward"
                if ip_pkt.src == "10.0.0.1"
                else "reverse"
            )

            tcp_pkt = pkt.get_protocol(tcp.tcp)
            udp_pkt = pkt.get_protocol(udp.udp)

            # Identitas aliran berdasarkan alamat IP, protokol,
            # dan port transport jika tersedia.
            l4_src = None
            l4_dst = None

            if tcp_pkt is not None:
                l4_src = tcp_pkt.src_port
                l4_dst = tcp_pkt.dst_port
            elif udp_pkt is not None:
                l4_src = udp_pkt.src_port
                l4_dst = udp_pkt.dst_port

            flow_key = (
                ip_pkt.src,
                ip_pkt.dst,
                ip_pkt.proto,
                l4_src,
                l4_dst,
            )

            path_name = self.flow_path_cache.get(flow_key)

            if path_name is None:
                path_name, _ = self._choose_path(direction)
                self.flow_path_cache[flow_key] = path_name

                self.logger.info(
                    "FLOW_PATH_PIN direction=%s path=%s "
                    "src=%s dst=%s proto=%d sport=%s dport=%s",
                    direction,
                    path_name,
                    ip_pkt.src,
                    ip_pkt.dst,
                    ip_pkt.proto,
                    l4_src,
                    l4_dst,
                )

            paths = (
                self.FORWARD_PATHS
                if direction == "forward"
                else self.REVERSE_PATHS
            )
            path = paths[path_name]

            fields = {
                "eth_type": ether_types.ETH_TYPE_IP,
                "eth_src": src,
                "eth_dst": dst,
                "ipv4_src": ip_pkt.src,
                "ipv4_dst": ip_pkt.dst,
                "ip_proto": ip_pkt.proto,
            }

            if tcp_pkt is not None:
                fields["tcp_src"] = tcp_pkt.src_port
                fields["tcp_dst"] = tcp_pkt.dst_port

            elif udp_pkt is not None:
                fields["udp_src"] = udp_pkt.src_port
                fields["udp_dst"] = udp_pkt.dst_port

            self.flow_details[flow_key] = (
                direction,
                dict(fields),
            )
            stale_hop = False

            # Keluarkan paket dari port yang sesuai dengan
            # switch dan port masuk tempat Packet-In terjadi.
            current_hop = next(
                (
                    hop for hop in path
                    if hop[0] == dp.id and hop[1] == in_port
                ),
                None,
            )

            if current_hop is None:
                # Paket mungkin masih tiba melalui jalur sebelumnya
                # ketika migrasi flow sedang berlangsung.
                alternate_name = "B" if path_name == "A" else "A"
                alternate_path = paths[alternate_name]

                current_hop = next(
                    (
                        hop for hop in alternate_path
                        if hop[0] == dp.id and hop[1] == in_port
                    ),
                    None,
                )

                if current_hop is not None:
                    stale_hop = True
                    self.logger.warning(
                        "PATH_STALE_HOP_FALLBACK selected=%s "
                        "fallback=%s direction=%s "
                        "dpid=%016x in_port=%d out_port=%d",
                        path_name,
                        alternate_name,
                        direction,
                        dp.id,
                        in_port,
                        current_hop[2],
                    )
                else:
                    self.logger.warning(
                        "PATH_HOP_NOT_FOUND path=%s direction=%s "
                        "dpid=%016x in_port=%d",
                        path_name, direction, dp.id, in_port
                    )
                    return

            # Jangan memasang ulang jalur terpilih ketika
            # paket ini masih datang melalui hop jalur lama.
            if not stale_hop:
                if not self._install_path(path, fields):
                    self.logger.error(
                        "PACKET_FORWARD_ABORT flow_install_failed "
                        "direction=%s path=%s dpid=%016x",
                        direction,
                        path_name,
                        dp.id,
                    )
                    return

            out_port = current_hop[2]
            actions = [
                parser.OFPActionOutput(out_port)
            ]

            self.logger.info(
                "PACKET_FORWARD path=%s direction=%s "
                "dpid=%016x in=%d out=%d",
                path_name,
                direction,
                dp.id,
                in_port,
                out_port,
            )

            data = (
                None
                if msg.buffer_id != ofp.OFP_NO_BUFFER
                else msg.data
            )

            dp.send_msg(parser.OFPPacketOut(
                datapath=dp,
                buffer_id=msg.buffer_id,
                in_port=in_port,
                actions=actions,
                data=data,
            ))
            return

        # Fallback MAC learning untuk ARP dan trafik lain.
        out_port = self.mac_to_port[dp.id].get(dst)

        if out_port is not None and out_port != in_port:
            actions = [
                parser.OFPActionOutput(out_port)
            ]
        else:
            actions = [
                parser.OFPActionOutput(port)
                for port in self.FLOOD_PORTS.get(dp.id, [])
                if port != in_port
            ]

        if not actions:
            return

        data = (
            None
            if msg.buffer_id != ofp.OFP_NO_BUFFER
            else msg.data
        )

        dp.send_msg(parser.OFPPacketOut(
            datapath=dp,
            buffer_id=msg.buffer_id,
            in_port=in_port,
            actions=actions,
            data=data,
        ))
