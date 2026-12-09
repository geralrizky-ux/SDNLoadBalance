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
    # ARP broadcast menggunakan spanning tree Path A
    # untuk menghindari loop pada topologi diamond.
    FLOOD_PORTS = {
        # Spanning tree ARP:
        # S1-S2-S4-S3, dengan host pada masing-masing switch.
        # Link S1-S3 tidak digunakan untuk broadcast agar tidak loop.
        S1: [1, 3],
        S2: [1, 2, 3],
        S3: [2, 3],
        S4: [1, 2, 3],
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
        (S1, 1): 50.0,
        (S2, 1): 50.0,
        (S2, 2): 50.0,
        (S4, 1): 50.0,
        (S3, 2): 100.0,
        (S4, 2): 100.0,
    }
    DEFAULT_CAPACITY_MBPS = 100.0
    MIGRATION_COOLDOWN_SEC = 15.0
    FLOW_HOLD_DOWN_SEC = 30.0
    EXPERIMENT_MODE = "ADAPTIVE"  # BASELINE atau ADAPTIVE
    MIN_FLOW_RATE_MBPS = 1.0
    REQUIRED_STABLE_SAMPLES = 3
    FLOW_STATS_REQUEST_TIMEOUT_SEC = 15.0

    def __init__(self, *args, **kwargs):
        super(AdaptiveController, self).__init__(*args, **kwargs)

        self.datapaths = {}
        self.mac_to_port = {}
        self.port_stats = {}
        self.port_rate_mbps = {}
        self.flow_stats_previous = {}
        self.flow_rate_mbps = {}
        self.flow_path_uncertain = set()
        self.link_failover_running = False
        self.path_a_unavailable = False
        self._link_failure_event_seen = False
        self.path_a_ports = {
            (self.S1, 1), (self.S2, 1),
            (self.S2, 2), (self.S4, 1),
        }
        self.path_a_port_states = {
            key: None for key in self.path_a_ports
        }
        self.path_change_semaphore = hub.Semaphore(1)
        self.flow_observed_path = {}
        self.tie_next = "A"
        # Menjaga pilihan jalur tetap konsisten per aliran.
        self.flow_path_cache = {}
        self.debug_migration_started_ns = {}
        self.debug_cleanup_completed_ns = {}
        self.debug_fallback_counts = {}
        self.flow_details = {}
        self.last_migration_time = 0.0
        self.migration_candidate_counts = {}
        self.flow_last_migration = {}
        self.barrier_waiters = {}
        self.barrier_failures = set()
        # Serialisasi seluruh operasi Barrier, termasuk audit periodik.
        self.barrier_semaphore = hub.Semaphore(1)
        self.flowmod_audit_interval_sec = 5.0
        self.flowmod_audit_barrier_timeout_sec = 3.0

        # Pelacakan FlowMod berdasarkan DPID, sesi datapath, dan XID.
        self.flowmod_pending = {}
        self.flowmod_history = []
        self.barrier_flowmods = {}
        self.flowmod_history_limit = 1000
        # Cleanup yang belum mendapatkan konfirmasi barrier.
        self.flow_cleanup_pending = {}

        # Mencegah instalasi background UDP ganda saat PacketIn berulang.
        self.background_udp_pending = set()
        self.background_udp_semaphore = hub.Semaphore(1)

        # Konteks migrasi yang source barrier-nya belum terkonfirmasi.
        self.flow_source_pending = {}
        # Melacak FlowStats request dan respons multipart.
        self.flow_stats_requests = {}
        self.flow_stats_reply_parts = {}

        self.logger.info("Adaptive GNS3 controller V5 Link-Failure Recovery started")
        self.monitor_thread = hub.spawn(self._monitor)
        self.migration_thread = hub.spawn(self._reevaluate_flows)
        self.flowmod_audit_thread = hub.spawn(
            self._audit_pending_flowmods
        )

    def _record_flowmod_history(self, record):
        self.flowmod_history.append(dict(record))

        if len(self.flowmod_history) > self.flowmod_history_limit:
            self.flowmod_history = self.flowmod_history[
                -self.flowmod_history_limit:
            ]

    def _send_flowmod(self, dp, flow_mod, operation, details=None):
        # XID ditetapkan sebelum pesan dikirim agar dapat dilacak.
        dp.set_xid(flow_mod)

        key = (
            dp.id,
            id(dp),
            flow_mod.xid,
        )

        record = {
            "dpid": dp.id,
            "session_id": id(dp),
            "xid": flow_mod.xid,
            "operation": operation,
            "details": dict(details or {}),
            "status": "SENT",
            "created_at": time.time(),
        }

        self.flowmod_pending[key] = record

        try:
            dp.send_msg(flow_mod)
        except Exception:
            record["status"] = "SEND_FAILED"
            record["finished_at"] = time.time()

            self.flowmod_pending.pop(key, None)
            self._record_flowmod_history(record)

            self.logger.exception(
                "FLOWMOD_SEND_FAILED dpid=%016x xid=%s operation=%s",
                dp.id,
                flow_mod.xid,
                operation,
            )
            return False

        self.logger.info(
            "FLOWMOD_SENT dpid=%016x xid=%s operation=%s details=%s",
            dp.id,
            flow_mod.xid,
            operation,
            record["details"],
        )

        return True

    @set_ev_cls(
        ofp_event.EventOFPSwitchFeatures,
        CONFIG_DISPATCHER
    )
    def switch_features_handler(self, ev):
        dp = ev.msg.datapath
        parser = dp.ofproto_parser
        ofp = dp.ofproto

        # Hapus flow lama saat switch terhubung.
        delete_flow = parser.OFPFlowMod(
            datapath=dp,
            command=ofp.OFPFC_DELETE,
            out_port=ofp.OFPP_ANY,
            out_group=ofp.OFPG_ANY,
        )
        delete_ok = self._send_flowmod(
            dp,
            delete_flow,
            "BOOTSTRAP_DELETE",
            {"scope": "all"},
        )

        # Paket yang belum cocok dikirim ke controller.
        actions = [
            parser.OFPActionOutput(
                ofp.OFPP_CONTROLLER,
                ofp.OFPCML_NO_BUFFER
            )
        ]
        table_miss_flow = parser.OFPFlowMod(
            datapath=dp,
            priority=0,
            match=parser.OFPMatch(),
            instructions=[
                parser.OFPInstructionActions(
                    ofp.OFPIT_APPLY_ACTIONS,
                    actions
                )
            ],
        )

        table_miss_ok = self._send_flowmod(
            dp,
            table_miss_flow,
            "TABLE_MISS",
            {"priority": 0},
        )

        self.logger.info(
            "Switch ready: dpid=%016x "
            "bootstrap_delete=%s table_miss=%s",
            dp.id,
            delete_ok,
            table_miss_ok,
        )

        if any(dpid == dp.id for dpid, _ in self.path_a_ports):
            request = parser.OFPPortDescStatsRequest(dp, 0)
            dp.send_msg(request)
            self.logger.info(
                "PATH_A_PORT_DESC_REQUESTED dpid=%016x",
                dp.id
            )

    def _clear_flow_stats_requests_for_datapath(self, dp):
        stale_keys = [
            key
            for key, info in self.flow_stats_requests.items()
            if info.get("datapath") is dp
        ]

        for key in stale_keys:
            self.flow_stats_requests.pop(key, None)
            self.flow_stats_reply_parts.pop(key, None)

        if stale_keys:
            self.logger.info(
                "FLOW_STATS_SESSION_CLEARED "
                "dpid=%016x requests=%d",
                dp.id,
                len(stale_keys)
            )

    @set_ev_cls(
        ofp_event.EventOFPStateChange,
        [MAIN_DISPATCHER, DEAD_DISPATCHER]
    )
    def state_change_handler(self, ev):
        dp = ev.datapath

        if ev.state == MAIN_DISPATCHER:
            previous_dp = self.datapaths.get(dp.id)

            if previous_dp is not None and previous_dp is not dp:
                self._clear_flow_stats_requests_for_datapath(
                    previous_dp
                )

            self.datapaths[dp.id] = dp
            self.logger.info(
                "Switch active: dpid=%016x", dp.id
            )

        elif ev.state == DEAD_DISPATCHER:
            current_dp = self.datapaths.get(dp.id)

            # Event DEAD dari sesi lama tidak boleh menghapus sesi baru.
            if current_dp is dp:
                self.datapaths.pop(dp.id, None)

                # Status port dari sesi yang terputus tidak boleh
                # dianggap masih valid saat switch tersambung kembali.
                for port_key in self.path_a_ports:
                    if port_key[0] == dp.id:
                        self.path_a_port_states[port_key] = None
                        self.logger.warning(
                            "PATH_A_PORT_STATE_RESET dpid=%016x port=%d",
                            port_key[0], port_key[1]
                        )

            # Gagalkan Barrier dan evaluasi FlowMod sesi yang terputus.
            for key, waiter in list(self.barrier_waiters.items()):
                if key[0] == dp.id and key[1] == id(dp):
                    self.barrier_failures.add(key)
                    self._finalize_barrier_flowmods(
                        key, "SESSION_LOST"
                    )
                    waiter.set()

            # FlowMod yang belum terkait Barrier juga tidak boleh
            # tertinggal sebagai SENT setelah sesi datapath berakhir.
            stale_flow_keys = [
                key for key in self.flowmod_pending
                if key[0] == dp.id and key[1] == id(dp)
            ]

            for flow_key in stale_flow_keys:
                record = self.flowmod_pending.pop(flow_key)

                if record.get("status") != "ERROR":
                    record["status"] = "SESSION_LOST"

                record["finished_at"] = time.time()
                self._record_flowmod_history(record)

                self.logger.warning(
                    "FLOWMOD_AUDIT_RESULT dpid=%016x xid=%s "
                    "operation=%s status=%s",
                    record["dpid"],
                    record["xid"],
                    record["operation"],
                    record["status"],
                )

            self._clear_flow_stats_requests_for_datapath(dp)

    # Link failure handler: Path A -> Path B
    def _link_failure_worker(self, failed_dpid, failed_port):
        acquired = False
        self.logger.warning(
            "LINK_FAILOVER_WORKER_STARTED failed_dpid=%016x port=%d",
            failed_dpid, failed_port
        )

        try:
            self.logger.warning(
                "LINK_FAILOVER_WAITING_SEMAPHORE failed_dpid=%016x port=%d",
                failed_dpid, failed_port
            )

            wait_started = time.monotonic()
            next_wait_log = wait_started + 1.0

            while not acquired:
                acquired = self.path_change_semaphore.acquire(False)

                if acquired:
                    break

                now = time.monotonic()

                if now >= wait_started + 10.0:
                    self.logger.error(
                        "LINK_FAILOVER_SEMAPHORE_TIMEOUT "
                        "failed_dpid=%016x port=%d waited=%.3fs",
                        failed_dpid, failed_port, now - wait_started
                    )
                    return

                if now >= next_wait_log:
                    self.logger.warning(
                        "LINK_FAILOVER_STILL_WAITING_SEMAPHORE "
                        "failed_dpid=%016x port=%d waited=%.3fs",
                        failed_dpid, failed_port, now - wait_started
                    )
                    next_wait_log = now + 1.0

                hub.sleep(0.05)

            self.logger.warning(
                "LINK_FAILOVER_SEMAPHORE_ACQUIRED "
                "failed_dpid=%016x port=%d waited=%.3fs",
                failed_dpid, failed_port,
                time.monotonic() - wait_started
            )

            flow_items = list(self.flow_details.items())
            self.logger.warning(
                "LINK_FAILOVER_FLOW_SCAN_START total_flows=%d",
                len(flow_items)
            )

            eligible_flows = 0

            for flow_key, details in flow_items:
                if flow_key in self.flow_path_uncertain:
                    self.logger.warning(
                        "LINK_FAILOVER_FLOW_SKIPPED reason=path_uncertain flow=%s",
                        flow_key
                    )
                    continue

                if flow_key in self.flow_cleanup_pending:
                    self.logger.warning(
                        "LINK_FAILOVER_FLOW_SKIPPED reason=cleanup_pending flow=%s",
                        flow_key
                    )
                    continue

                direction, match_fields = details
                current = self.flow_path_cache.get(flow_key)

                if current != "A":
                    self.logger.info(
                        "LINK_FAILOVER_FLOW_SKIPPED reason=not_on_path_a "
                        "flow=%s current=%s",
                        flow_key, current
                    )
                    continue

                eligible_flows += 1
                paths = (
                    self.FORWARD_PATHS
                    if direction == "forward"
                    else self.REVERSE_PATHS
                )
                old_path = paths["A"]
                new_path = paths["B"]

                self.logger.warning(
                    "LINK_FAILOVER_FLOW direction=%s "
                    "src=%s dst=%s proto=%s sport=%s dport=%s old=A new=B",
                    direction, *flow_key
                )

                if not self._install_path(
                    new_path[1:],
                    match_fields,
                    {
                        "flow_key": flow_key,
                        "direction": direction,
                        "reason": "link_failure_downstream",
                    },
                ):
                    self.logger.error(
                        "LINK_FAILOVER_ABORT phase=downstream_install flow=%s",
                        flow_key
                    )
                    continue

                downstream_dpids = [hop[0] for hop in new_path[1:]]

                if not self._wait_for_barriers(downstream_dpids):
                    self.logger.error(
                        "LINK_FAILOVER_ABORT phase=downstream_barrier flow=%s",
                        flow_key
                    )
                    delete_ok = self._delete_path(new_path[1:], match_fields)
                    if delete_ok:
                        self._wait_for_barriers(downstream_dpids)
                    continue

                self.logger.info(
                    "LINK_FAILOVER_DOWNSTREAM_CONFIRMED flow=%s",
                    flow_key
                )

                if not self._install_path(
                    new_path[:1],
                    match_fields,
                    {
                        "flow_key": flow_key,
                        "direction": direction,
                        "reason": "link_failure_source",
                    },
                ):
                    self.logger.error(
                        "LINK_FAILOVER_ABORT phase=source_install flow=%s",
                        flow_key
                    )
                    delete_ok = self._delete_path(new_path[1:], match_fields)
                    if delete_ok:
                        self._wait_for_barriers(downstream_dpids)
                    continue

                if not self._wait_for_barriers([new_path[0][0]]):
                    self.flow_source_pending[flow_key] = {
                        "direction": direction,
                        "old_path_name": "A",
                        "new_path_name": "B",
                        "old_path": list(old_path),
                        "new_path": list(new_path),
                        "match_fields": dict(match_fields),
                        "source_dpid": new_path[0][0],
                        "created_at": time.time(),
                    }
                    self.flow_path_uncertain.add(flow_key)
                    self.logger.error(
                        "LINK_FAILOVER_SOURCE_UNCONFIRMED flow=%s",
                        flow_key
                    )
                    continue

                self.flow_path_cache[flow_key] = "B"
                self.flow_path_uncertain.discard(flow_key)

                self.logger.warning(
                    "LINK_FAILOVER_SOURCE_CONFIRMED flow=%s",
                    flow_key
                )

                self._queue_cleanup(
                    flow_key,
                    old_path[1:],
                    match_fields,
                    direction,
                    "link_failure_old_path_cleanup"
                )
                self._retry_pending_cleanups()

                self.last_migration_time = time.time()
                self.flow_last_migration[flow_key] = time.time()

                self.logger.warning(
                    "LINK_FAILOVER_COMPLETED flow=%s path=B",
                    flow_key
                )

            self.logger.warning(
                "LINK_FAILOVER_FLOW_SCAN_FINISHED total_flows=%d "
                "eligible_flows=%d",
                len(flow_items), eligible_flows
            )

        except Exception:
            self.logger.exception(
                "LINK_FAILOVER_WORKER_EXCEPTION "
                "failed_dpid=%016x port=%d",
                failed_dpid, failed_port
            )

        finally:
            if acquired:
                self.path_change_semaphore.release()

            self.link_failover_running = False
            self._maybe_confirm_path_a_recovery()

            self.logger.warning(
                "LINK_FAILOVER_WORKER_EXIT failed_dpid=%016x "
                "port=%d semaphore_acquired=%s path_a_unavailable=%s",
                failed_dpid, failed_port,
                acquired, self.path_a_unavailable
            )

    def _maybe_confirm_path_a_recovery(self):
        if self.link_failover_running:
            return

        if not all(
            state is True
            for state in self.path_a_port_states.values()
        ):
            return

        if not (
            self.path_a_unavailable
            or self._link_failure_event_seen
        ):
            return

        self.path_a_unavailable = False
        self._link_failure_event_seen = False

        self.logger.warning(
            "PATH_A_RECOVERY_CONFIRMED all_ports_up=%s",
            len(self.path_a_port_states)
        )

    @set_ev_cls(
        ofp_event.EventOFPPortDescStatsReply,
        MAIN_DISPATCHER
    )
    def port_desc_stats_reply_handler(self, ev):
        msg = ev.msg
        dp = msg.datapath
        ofp = dp.ofproto

        for desc in msg.body:
            key = (dp.id, desc.port_no)
            if key not in self.path_a_ports:
                continue

            link_down = bool(desc.state & ofp.OFPPS_LINK_DOWN)
            admin_down = bool(desc.config & ofp.OFPPC_PORT_DOWN)
            port_is_up = not (link_down or admin_down)
            self.path_a_port_states[key] = port_is_up

            # Deteksi kondisi Path A yang sudah terputus saat startup.
            if not port_is_up:
                self.path_a_unavailable = True
                self.logger.warning(
                    "PATH_A_UNAVAILABLE_AT_STARTUP "
                    "dpid=%016x port=%d state=%s config=%s",
                    dp.id, desc.port_no, desc.state, desc.config
                )

        self.logger.info(
            "PATH_A_PORT_DESC_RECEIVED dpid=%016x states=%s",
            dp.id,
            {
                port: self.path_a_port_states[(dp.id, port)]
                for dpid, port in self.path_a_ports
                if dpid == dp.id
            }
        )
        self._maybe_confirm_path_a_recovery()

    @set_ev_cls(
        ofp_event.EventOFPPortStatus,
        MAIN_DISPATCHER
    )
    def port_status_handler(self, ev):
        msg = ev.msg
        dp = msg.datapath
        desc = msg.desc
        port_no = desc.port_no
        ofp = dp.ofproto

        # Port yang menjadi bagian dari Path A.
        path_a_ports = {
            (self.S1, 1),
            (self.S2, 1),
            (self.S2, 2),
            (self.S4, 1),
        }

        port_key = (dp.id, port_no)
        if port_key not in path_a_ports:
            return

        is_delete = msg.reason == ofp.OFPPR_DELETE
        link_down = bool(desc.state & ofp.OFPPS_LINK_DOWN)
        admin_down = bool(desc.config & ofp.OFPPC_PORT_DOWN)
        is_down = is_delete or link_down or admin_down

        self.path_a_port_states[port_key] = not is_down

        if not is_down:
            self.logger.info(
                "PATH_A_PORT_UP dpid=%016x port=%d reason=%s",
                dp.id, port_no, msg.reason
            )
            self._maybe_confirm_path_a_recovery()
            return

        self.path_a_unavailable = True
        self.logger.warning(
            "LINK_FAILURE_DETECTED dpid=%016x port=%d "
            "reason=%s state=%s config=%s",
            dp.id, port_no, msg.reason, desc.state, desc.config
        )

        if self._link_failure_event_seen:
            self.logger.info("LINK_FAILURE_DUPLICATE_IGNORED")
            return

        self._link_failure_event_seen = True
        self.link_failover_running = True
        hub.spawn(
            self._link_failure_worker,
            dp.id,
            port_no
        )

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

        # Background UDP expiration: log only, never enter MBB state.
        if proto == 17:
            sport = match.get("udp_src")
            dport = match.get("udp_dst")

            background = None
            if (
                src == "10.0.0.3" and dst == "10.0.0.2"
                and dport == 5202
            ) or (
                src == "10.0.0.2" and dst == "10.0.0.3"
                and sport == 5202
            ):
                background = "H3"
                source_dpid = self.S2 if src == "10.0.0.3" else self.S4

            elif (
                src == "10.0.0.4" and dst == "10.0.0.2"
                and dport == 5203
            ) or (
                src == "10.0.0.2" and dst == "10.0.0.4"
                and sport == 5203
            ):
                background = "H4"
                source_dpid = self.S3 if src == "10.0.0.4" else self.S4

            if background is not None:
                if dp.id == source_dpid:
                    self.logger.info(
                        "BACKGROUND_UDP_EXPIRED flow=%s "
                        "src=%s dst=%s proto=%s sport=%s dport=%s "
                        "dpid=%016x reason=IDLE_TIMEOUT",
                        background, src, dst, proto, sport, dport, dp.id
                    )
                return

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

        pending_source = self.flow_source_pending.pop(flow_key, None)
        if pending_source is not None:
            self._queue_cleanup(
                flow_key,
                pending_source["old_path"][1:],
                pending_source["match_fields"],
                pending_source["direction"],
                "source_expired_cleanup_old"
            )
            self._queue_cleanup(
                flow_key,
                pending_source["new_path"][1:],
                pending_source["match_fields"],
                pending_source["direction"],
                "source_expired_cleanup_new"
            )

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

    def _prune_flow_stats_requests(self, now=None):
        if now is None:
            now = time.time()

        expired = []
        for request_key, request_info in list(
            self.flow_stats_requests.items()
        ):
            age = now - request_info["sent_at"]
            if age > self.FLOW_STATS_REQUEST_TIMEOUT_SEC:
                expired.append(request_key)

        for request_key in expired:
            self.flow_stats_requests.pop(request_key, None)
            self.flow_stats_reply_parts.pop(request_key, None)
            self.logger.warning(
                "FLOW_STATS_REQUEST_EXPIRED dpid=%016x xid=%s",
                request_key[0],
                request_key[1]
            )

        # Bersihkan buffer multipart yatim jika request-nya sudah tidak ada.
        for request_key in list(self.flow_stats_reply_parts):
            if request_key not in self.flow_stats_requests:
                self.flow_stats_reply_parts.pop(request_key, None)

    def _audit_pending_flowmods(self):
        """Audit FlowMod pending melalui Barrier periodik."""
        while True:
            hub.sleep(self.flowmod_audit_interval_sec)

            try:
                active_dpids = set()

                # Hanya audit FlowMod milik sesi datapath yang masih aktif.
                for flow_key in list(self.flowmod_pending.keys()):
                    dpid, session_id, _xid = flow_key
                    dp = self.datapaths.get(dpid)

                    if dp is not None and id(dp) == session_id:
                        active_dpids.add(dpid)

                if not active_dpids:
                    continue

                dpids = sorted(active_dpids)
                pending_count = sum(
                    1
                    for flow_key in self.flowmod_pending
                    if flow_key[0] in active_dpids
                    and (
                        self.datapaths.get(flow_key[0]) is not None
                        and id(self.datapaths[flow_key[0]]) == flow_key[1]
                    )
                )

                self.logger.info(
                    "FLOWMOD_PERIODIC_AUDIT_START dpids=%s pending=%s",
                    dpids,
                    pending_count,
                )

                result = self._wait_for_barriers(
                    dpids,
                    timeout=self.flowmod_audit_barrier_timeout_sec,
                )

                self.logger.info(
                    "FLOWMOD_PERIODIC_AUDIT_FINISHED dpids=%s "
                    "result=%s",
                    dpids,
                    "CONFIRMED_NO_ERROR" if result else "NOT_CONFIRMED",
                )

            except Exception:
                self.logger.exception("FLOWMOD_PERIODIC_AUDIT_EXCEPTION")

    def _monitor(self):
        # Ambil statistik port setiap 3 detik.
        while True:
            self._prune_flow_stats_requests()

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
                dp.set_xid(flow_req)

                request_key = (dp.id, flow_req.xid)
                self.flow_stats_requests[request_key] = {
                    "sent_at": time.time(),
                    "datapath": dp,
                }

                try:
                    dp.send_msg(flow_req)
                except Exception:
                    self.flow_stats_requests.pop(request_key, None)
                    self.flow_stats_reply_parts.pop(request_key, None)
                    self.logger.exception(
                        "FLOW_STATS_REQUEST_SEND_FAILED "
                        "dpid=%016x xid=%s",
                        dp.id,
                        flow_req.xid
                    )

            hub.sleep(3)

    @set_ev_cls(
        ofp_event.EventOFPFlowStatsReply,
        MAIN_DISPATCHER
    )
    def flow_stats_reply_handler(self, ev):
        dp = ev.msg.datapath
        now = time.time()

        request_key = (dp.id, ev.msg.xid)
        request_info = self.flow_stats_requests.get(request_key)

        # Abaikan reply yang tidak memiliki request tercatat.
        if request_info is None:
            return

        # Cegah reply dari sesi koneksi switch yang sudah lama.
        if request_info["datapath"] is not dp:
            self.flow_stats_requests.pop(request_key, None)
            self.flow_stats_reply_parts.pop(request_key, None)
            self.logger.warning(
                "FLOW_STATS_STALE_DATAPATH_REPLY "
                "dpid=%016x xid=%s",
                dp.id,
                ev.msg.xid
            )
            return

        reply_parts = self.flow_stats_reply_parts.setdefault(
            request_key, []
        )
        reply_parts.extend(ev.msg.body)

        if ev.msg.flags & dp.ofproto.OFPMPF_REPLY_MORE:
            return

        # Hanya proses setelah multipart reply selesai.
        stats_body = reply_parts
        request_sent_at = request_info["sent_at"]

        self.flow_stats_reply_parts.pop(request_key, None)
        self.flow_stats_requests.pop(request_key, None)

        for stat in stats_body:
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
                pending = self.flow_source_pending.get(flow_key)

                # Request harus dikirim setelah source barrier timeout.
                if (
                    pending is not None
                    and request_sent_at < pending["created_at"]
                ):
                    self.logger.warning(
                        "FLOW_SOURCE_RECOVERY_STALE_REPLY "
                        "sport=%s dport=%s request_sent_at=%.6f "
                        "uncertain_since=%.6f",
                        sport,
                        dport,
                        request_sent_at,
                        pending["created_at"]
                    )
                    continue

                self.flow_observed_path[flow_key] = observed_path

                if pending is not None:
                    if observed_path == pending["new_path_name"]:
                        self.flow_path_cache[flow_key] = observed_path
                        self.flow_source_pending.pop(flow_key, None)
                        self.flow_path_uncertain.discard(flow_key)

                        self._queue_cleanup(
                            flow_key,
                            pending["old_path"][1:],
                            pending["match_fields"],
                            pending["direction"],
                            "source_recovery_new_path"
                        )
                        self.logger.info(
                            "FLOW_SOURCE_RECOVERED direction=%s "
                            "sport=%s dport=%s observed=%s "
                            "decision=keep_new_cleanup_old",
                            direction, sport, dport, observed_path
                        )

                    elif observed_path == pending["old_path_name"]:
                        self.flow_path_cache[flow_key] = observed_path
                        self.flow_source_pending.pop(flow_key, None)
                        self.flow_path_uncertain.discard(flow_key)

                        self._queue_cleanup(
                            flow_key,
                            pending["new_path"][1:],
                            pending["match_fields"],
                            pending["direction"],
                            "source_recovery_old_path"
                        )
                        self.logger.warning(
                            "FLOW_SOURCE_RECOVERED direction=%s "
                            "sport=%s dport=%s observed=%s "
                            "decision=keep_old_rollback_new",
                            direction, sport, dport, observed_path
                        )

                    else:
                        self.logger.warning(
                            "FLOW_SOURCE_STILL_UNCERTAIN "
                            "sport=%s dport=%s observed=%s",
                            sport, dport, observed_path
                        )
                        continue

                elif flow_key in self.flow_path_uncertain:
                    # Jangan menghapus uncertain tanpa konteks migrasi.
                    self.logger.warning(
                        "FLOW_SOURCE_UNCERTAIN_NO_CONTEXT "
                        "sport=%s dport=%s observed=%s",
                        sport, dport, observed_path
                    )
                    continue

                else:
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

            # Estimasi laju trafik keluar (TX) pada port.
            # Pemilihan jalur menggunakan port keluar sesuai arah.
            rate = (
                tx_delta * 8 / elapsed / 1_000_000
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
        # Jangan memilih Path A selama link failure atau failover.
        if self.path_a_unavailable or self.link_failover_running:
            util, delay, score, hops = self._path_metrics("B", direction)
            self.logger.warning(
                "PATH_A_UNAVAILABLE_FORCE_PATH_B direction=%s "
                "util_est=%.1f%% delay_est=%.2fms score=%.3f",
                direction, util * 100, delay, score
            )
            return "B", hops

        metrics = {
            name: self._path_metrics(name, direction)
            for name in ("A", "B")
        }

        path_map = (
            self.FORWARD_PATHS
            if direction == "forward"
            else self.REVERSE_PATHS
        )

        # Pastikan seluruh link antar-switch sudah memiliki
        # minimal satu sampel PortStats.
        ready = {}
        for name, hops in path_map.items():
            edges = [
                (dpid, out_port)
                for dpid, in_port, out_port in hops[:-1]
            ]
            ready[name] = all(
                key in self.port_rate_mbps for key in edges
            )

        a = metrics["A"]
        b = metrics["B"]

        self.logger.info(
            "PATH_COMPARE direction=%s "
            "A(ready=%s util=%.1f%% score=%.3f) "
            "B(ready=%s util=%.1f%% score=%.3f)",
            direction,
            ready["A"], a[0] * 100, a[2],
            ready["B"], b[0] * 100, b[2],
        )

        # Jika kedua jalur sudah terukur, gunakan skor adaptif.
        if ready["A"] and ready["B"]:
            if abs(a[2] - b[2]) < 0.03:
                chosen = self.tie_next
                self.tie_next = (
                    "B" if self.tie_next == "A" else "A"
                )
                reason = "near_tie"
            else:
                chosen = "A" if a[2] < b[2] else "B"
                reason = "lower_score"

        # Jika hanya satu jalur terukur dan masih di bawah
        # batas utilisasi, prioritaskan jalur tersebut.
        elif ready["A"] and a[0] <= 0.85:
            chosen = "A"
            reason = "only_measured_path_A"

        elif ready["B"] and b[0] <= 0.85:
            chosen = "B"
            reason = "only_measured_path_B"

        # Cold-start atau kedua jalur terukur tetapi sudah padat:
        # gunakan fallback nominal berkapasitas lebih tinggi.
        else:
            chosen = "B"
            reason = "cold_start_or_no_safe_measured_path"
            self.logger.warning(
                "PATH_FALLBACK direction=%s path=B "
                "A_ready=%s B_ready=%s "
                "A_util=%.1f%% B_util=%.1f%%",
                direction,
                ready["A"],
                ready["B"],
                a[0] * 100,
                b[0] * 100,
            )

        util, delay, score, hops = metrics[chosen]

        self.logger.info(
            "ADAPTIVE_SELECT direction=%s path=%s "
            "util_est=%.1f%% delay_est=%.2fms "
            "score=%.3f reason=%s",
            direction,
            chosen,
            util * 100,
            delay,
            score,
            reason,
        )

        return chosen, hops

    def _finalize_barrier_flowmods(self, barrier_key, status):
        flow_keys = self.barrier_flowmods.pop(barrier_key, [])
        has_error = False

        for flow_key in flow_keys:
            record = self.flowmod_pending.get(flow_key)

            if record is None:
                continue

            # Pertahankan ERROR jika switch sudah melaporkannya.
            if record.get("status") == "ERROR":
                has_error = True
            else:
                record["status"] = status

            record["finished_at"] = time.time()

            self.flowmod_pending.pop(flow_key, None)
            self._record_flowmod_history(record)

            log_method = (
                self.logger.error
                if record["status"] == "ERROR"
                else self.logger.info
            )

            log_method(
                "FLOWMOD_AUDIT_RESULT dpid=%016x xid=%s "
                "operation=%s status=%s",
                record["dpid"],
                record["xid"],
                record["operation"],
                record["status"],
            )

        return has_error

    @set_ev_cls(ofp_event.EventOFPBarrierReply, MAIN_DISPATCHER)
    def barrier_reply_handler(self, ev):
        key = (
            ev.msg.datapath.id,
            id(ev.msg.datapath),
            ev.msg.xid,
        )
        waiter = self.barrier_waiters.get(key)
        if waiter is not None:
            flowmod_error = self._finalize_barrier_flowmods(
                key,
                "CONFIRMED_NO_ERROR"
            )

            if flowmod_error:
                self.barrier_failures.add(key)
                self.logger.error(
                    "BARRIER_FAILED_FLOWMOD_ERROR "
                    "dpid=%016x xid=%s",
                    key[0],
                    key[2],
                )

            waiter.set()

    @set_ev_cls(
        ofp_event.EventOFPErrorMsg,
        [CONFIG_DISPATCHER, MAIN_DISPATCHER]
    )
    def openflow_error_handler(self, ev):
        msg = ev.msg
        dp = msg.datapath

        key = (
            dp.id,
            id(dp),
            msg.xid,
        )

        record = self.flowmod_pending.get(key)

        error_data = getattr(msg, "data", b"") or b""
        if isinstance(error_data, bytes):
            error_data = error_data[:64].hex()
        else:
            error_data = repr(error_data)[:128]

        if record is not None:
            record["status"] = "ERROR"
            record["error_type"] = msg.type
            record["error_code"] = msg.code
            record["error_data"] = error_data
            record["error_at"] = time.time()

            self.logger.error(
                "FLOWMOD_ERROR_MATCHED dpid=%016x xid=%s "
                "operation=%s type=%s code=%s data=%s",
                dp.id,
                msg.xid,
                record["operation"],
                msg.type,
                msg.code,
                error_data,
            )
        else:
            self.logger.error(
                "OPENFLOW_ERROR_UNMATCHED dpid=%016x xid=%s "
                "type=%s code=%s data=%s",
                dp.id,
                msg.xid,
                msg.type,
                msg.code,
                error_data,
            )

    def _wait_for_barriers(self, dpids, timeout=3.0):
        # Satu Barrier operation pada satu waktu agar snapshot FlowMod
        # tidak diproses bersamaan oleh migrasi, cleanup, dan audit.
        with self.barrier_semaphore:
            return self._wait_for_barriers_locked(dpids, timeout)

    def _wait_for_barriers_locked(self, dpids, timeout=3.0):
        unique_dpids = list(dict.fromkeys(dpids))
        pending = []
        success = True
        deadline = time.monotonic() + timeout

        for dpid in unique_dpids:
            if dpid not in self.datapaths:
                self.logger.error(
                    "BARRIER_ABORT datapath_unavailable dpid=%016x",
                    dpid
                )
                return False

        try:
            for dpid in unique_dpids:
                dp = self.datapaths.get(dpid)

                if dp is None:
                    self.logger.error(
                        "BARRIER_ABORT datapath_disappeared dpid=%016x",
                        dpid
                    )
                    success = False
                    continue

                req = dp.ofproto_parser.OFPBarrierRequest(dp)
                dp.set_xid(req)

                key = (dp.id, id(dp), req.xid)
                waiter = hub.Event()

                # Ambil FlowMod yang sudah dikirim pada sesi ini
                # sebelum Barrier dikirim ke switch.
                flow_keys = [
                    flow_key
                    for flow_key in self.flowmod_pending
                    if (
                        flow_key[0] == dp.id
                        and flow_key[1] == id(dp)
                    )
                ]

                self.barrier_flowmods[key] = flow_keys

                self.barrier_failures.discard(key)
                self.barrier_waiters[key] = waiter
                pending.append((key, waiter))

                try:
                    dp.send_msg(req)
                except Exception:
                    self.barrier_failures.add(key)
                    self._finalize_barrier_flowmods(
                        key, "BARRIER_SEND_FAILED"
                    )
                    waiter.set()
                    success = False

                    self.logger.exception(
                        "BARRIER_SEND_FAILED dpid=%016x xid=%s",
                        dp.id, req.xid
                    )

            for key, waiter in pending:
                remaining_time = deadline - time.monotonic()

                if remaining_time <= 0:
                    success = False
                    self.logger.error(
                        "BARRIER_TIMEOUT dpid=%016x xid=%s",
                        key[0], key[2]
                    )
                    self._finalize_barrier_flowmods(
                        key, "BARRIER_TIMEOUT"
                    )
                    continue

                try:
                    with hub.Timeout(remaining_time):
                        waiter.wait()
                except hub.Timeout:
                    success = False
                    self.logger.error(
                        "BARRIER_TIMEOUT dpid=%016x xid=%s",
                        key[0], key[2]
                    )
                    self._finalize_barrier_flowmods(
                        key, "BARRIER_TIMEOUT"
                    )
                    continue

                if key in self.barrier_failures:
                    success = False
                    self.logger.error(
                        "BARRIER_FAILED dpid=%016x xid=%s "
                        "reason=flowmod_error_disconnect_or_send_error",
                        key[0], key[2]
                    )

            if success:
                self.logger.info(
                    "BARRIER_CONFIRMED dpids=%s",
                    unique_dpids
                )

            return success

        finally:
            for key, _ in pending:
                self.barrier_waiters.pop(key, None)
                self.barrier_failures.discard(key)

    def _delete_path(self, path, match_fields):
        # Pastikan seluruh datapath tersedia sebelum mengirim delete.
        for dpid, in_port, out_port in path:
            if dpid not in self.datapaths:
                self.logger.error(
                    "FLOW_DELETE_ABORT datapath_unavailable dpid=%016x",
                    dpid
                )
                return False

        # Hapus hanya flow controller priority 100 yang cocok.
        for dpid, in_port, out_port in path:
            dp = self.datapaths[dpid]
            parser = dp.ofproto_parser
            ofp = dp.ofproto
            match = parser.OFPMatch(
                in_port=in_port,
                **match_fields
            )

            flow_mod = parser.OFPFlowMod(
                datapath=dp,
                command=ofp.OFPFC_DELETE_STRICT,
                priority=100,
                match=match,
                out_port=ofp.OFPP_ANY,
                out_group=ofp.OFPG_ANY,
            )

            if not self._send_flowmod(
                dp,
                flow_mod,
                "DELETE_STRICT",
                {
                    "in_port": in_port,
                    "out_port": out_port,
                    **match_fields,
                },
            ):
                self.logger.error(
                    "FLOW_DELETE_SEND_FAILED dpid=%016x", dpid
                )
                return False

        return True

    def _queue_cleanup(self, flow_key, path, match_fields,
                       direction, reason):
        if not path:
            return

        task = {
            "path": list(path),
            "match_fields": dict(match_fields),
            "direction": direction,
            "reason": reason,
        }
        self.flow_cleanup_pending.setdefault(flow_key, []).append(task)

        self.logger.warning(
            "MBB_CLEANUP_QUEUED direction=%s reason=%s "
            "src=%s dst=%s proto=%s sport=%s dport=%s",
            direction, reason, *flow_key
        )

    def _retry_pending_cleanups(self):
        for flow_key, tasks in list(self.flow_cleanup_pending.items()):
            remaining = []

            for task in tasks:
                path = task["path"]
                dpids = [hop[0] for hop in path]

                delete_sent = self._delete_path(
                    path, task["match_fields"]
                )

                barrier_ok = False
                if delete_sent:
                    barrier_ok = self._wait_for_barriers(dpids)

                if delete_sent and barrier_ok:
                    self.logger.info(
                        "MBB_CLEANUP_RETRY_CONFIRMED "
                        "direction=%s reason=%s "
                        "src=%s dst=%s proto=%s sport=%s dport=%s "
                        "dpids=%s wall_ns=%d mono_ns=%d",
                        task["direction"], task["reason"],
                        *flow_key, dpids,
                        time.time_ns(), time.monotonic_ns()
                    )
                else:
                    remaining.append(task)
                    self.logger.warning(
                        "MBB_CLEANUP_RETRY_PENDING "
                        "direction=%s reason=%s "
                        "src=%s dst=%s proto=%s sport=%s dport=%s",
                        task["direction"], task["reason"], *flow_key
                    )

            if remaining:
                self.flow_cleanup_pending[flow_key] = remaining
            else:
                self.flow_cleanup_pending.pop(flow_key, None)
                cleanup_mono_ns = time.monotonic_ns()
                self.debug_cleanup_completed_ns[flow_key] = cleanup_mono_ns
                migration_start_ns = self.debug_migration_started_ns.get(flow_key)
                migration_elapsed_ns = (
                    cleanup_mono_ns - migration_start_ns
                    if migration_start_ns is not None else None
                )
                self.logger.info(
                    "MBB_CLEANUP_QUEUE_EMPTY "
                    "src=%s dst=%s proto=%s sport=%s dport=%s "
                    "wall_ns=%d mono_ns=%d migration_elapsed_ns=%s",
                    *flow_key,
                    time.time_ns(), cleanup_mono_ns,
                    migration_elapsed_ns
                )

    def _reevaluate_flows(self):
        # Evaluasi berkala; tidak mengubah flow saat metrik belum siap.
        while True:
            hub.sleep(3)

            # Coba ulang cleanup sebelum mengevaluasi migrasi baru.
            self._retry_pending_cleanups()

            # Baseline tidak melakukan migrasi akibat congestion.
            # Monitoring dan link failure recovery tetap aktif.
            if self.EXPERIMENT_MODE == "BASELINE":
                continue

            # Prioritaskan flow dengan throughput terbesar.
            # Flow tanpa sampel bandwidth ditempatkan paling akhir.
            prioritized_flows = sorted(
                list(self.flow_details.items()),
                key=lambda item: self.flow_rate_mbps.get(item[0], -1.0),
                reverse=True
            )

            self.path_change_semaphore.acquire()
            try:
                for flow_key, details in prioritized_flows:
                    if self.path_a_unavailable or self.link_failover_running:
                        break
                    if flow_key in self.flow_path_uncertain:
                        continue

                    if flow_key in self.flow_cleanup_pending:
                        continue

                    direction, match_fields = details

                    # Abaikan flow berkecepatan sangat rendah agar
                    # koneksi kontrol tidak memicu migrasi yang tidak
                    # memberikan manfaat berarti.
                    flow_rate = self.flow_rate_mbps.get(flow_key)
                    if (
                        flow_rate is None
                        or flow_rate < self.MIN_FLOW_RATE_MBPS
                    ):
                        self.migration_candidate_counts.pop(
                            flow_key, None
                        )
                        continue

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

                    migration_mono_ns = time.monotonic_ns()
                    self.debug_migration_started_ns[flow_key] = migration_mono_ns
                    self.debug_cleanup_completed_ns.pop(flow_key, None)

                    self.logger.warning(
                        "PATH_MIGRATION direction=%s "
                        "src=%s dst=%s proto=%s sport=%s dport=%s "
                        "old=%s new=%s old_util=%.1f%% new_util=%.1f%% "
                        "old_score=%.3f new_score=%.3f "
                        "wall_ns=%d mono_ns=%d",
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
                        time.time_ns(),
                        migration_mono_ns,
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
                    if not self._install_path(
                        new_path[1:],
                        match_fields,
                        {
                            "flow_key": flow_key,
                            "direction": direction,
                            "reason": "partial_downstream_install",
                        },
                    ):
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

                        # Rollback aturan downstream jalur baru.
                        rollback_delete_sent = self._delete_path(
                            new_path[1:], match_fields
                        )
                        rollback_barrier_ok = False
                        if rollback_delete_sent:
                            rollback_barrier_ok = self._wait_for_barriers(
                                downstream_dpids
                            )
                        rollback_ok = (
                            rollback_delete_sent and rollback_barrier_ok
                        )
                        self.logger.warning(
                            "MBB_ROLLBACK phase=downstream_barrier "
                            "direction=%s success=%s",
                            direction, rollback_ok
                        )
                        if not rollback_ok:
                            self._queue_cleanup(
                                flow_key, new_path[1:], match_fields,
                                direction, "rollback_downstream_barrier"
                            )
                        continue

                    self.logger.info(
                        "MBB_DOWNSTREAM_CONFIRMED direction=%s "
                        "src=%s dst=%s proto=%s sport=%s dport=%s dpids=%s "
                        "wall_ns=%d mono_ns=%d",
                        direction, *flow_key, downstream_dpids,
                        time.time_ns(), time.monotonic_ns()
                    )

                    # Batalkan congestion MBB jika Path A gagal di tengah proses.
                    if self.path_a_unavailable or self.link_failover_running:
                        rollback_sent = self._delete_path(
                            new_path[1:], match_fields
                        )
                        if rollback_sent:
                            self._wait_for_barriers(downstream_dpids)
                        self.logger.warning(
                            "MBB_ABORT reason=link_failure_preemption "
                            "flow=%s", flow_key
                        )
                        continue

                    # Alihkan switch sumber hanya setelah downstream siap.
                    if not self._install_path(
                        new_path[:1],
                        match_fields,
                        {
                            "flow_key": flow_key,
                            "direction": direction,
                            "reason": "partial_source_install",
                        },
                    ):
                        self.logger.error(
                            "MBB_ABORT phase=source_install "
                            "direction=%s src=%s dst=%s proto=%s "
                            "sport=%s dport=%s",
                            direction, *flow_key
                        )

                        # Source belum dialihkan; bersihkan downstream baru.
                        rollback_delete_sent = self._delete_path(
                            new_path[1:], match_fields
                        )
                        rollback_barrier_ok = False
                        if rollback_delete_sent:
                            rollback_barrier_ok = self._wait_for_barriers(
                                downstream_dpids
                            )
                        rollback_ok = (
                            rollback_delete_sent and rollback_barrier_ok
                        )
                        self.logger.warning(
                            "MBB_ROLLBACK phase=source_install "
                            "direction=%s success=%s",
                            direction, rollback_ok
                        )
                        if not rollback_ok:
                            self._queue_cleanup(
                                flow_key, new_path[1:], match_fields,
                                direction, "rollback_source_install"
                            )
                        continue

                    if not self._wait_for_barriers([new_path[0][0]]):
                        self.flow_source_pending[flow_key] = {
                            "direction": direction,
                            "old_path_name": current,
                            "new_path_name": alternate,
                            "old_path": list(old_path),
                            "new_path": list(new_path),
                            "match_fields": dict(match_fields),
                            "source_dpid": new_path[0][0],
                            "created_at": time.time(),
                        }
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
                        "src=%s dst=%s proto=%s sport=%s dport=%s dpid=%016x "
                        "wall_ns=%d mono_ns=%d",
                        direction, *flow_key, new_path[0][0],
                        time.time_ns(), time.monotonic_ns()
                    )

                    self.flow_path_cache[flow_key] = alternate
                    self.flow_path_uncertain.discard(flow_key)

                    # Simpan cleanup jalur lama agar kegagalan dapat diulang.
                    self._queue_cleanup(
                        flow_key, old_path[1:], match_fields,
                        direction, "old_path_cleanup"
                    )
                    self._retry_pending_cleanups()

                    self.last_migration_time = time.time()
                    self.flow_last_migration[flow_key] = time.time()
            finally:
                self.path_change_semaphore.release()

    def _install_path(
        self, path, match_fields, cleanup_context=None
    ):
        # Pastikan semua datapath tersedia sebelum mengirim FlowMod.
        for dpid, in_port, out_port in path:
            if dpid not in self.datapaths:
                self.logger.error(
                    "FLOW_INSTALL_ABORT datapath_unavailable "
                    "dpid=%016x",
                    dpid,
                )
                return False

        # Catat hop yang FlowMod-nya berhasil dikirim.
        sent_hops = []

        # Pertahankan urutan pemasangan downstream ke upstream.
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

            instructions = [
                parser.OFPInstructionActions(
                    dp.ofproto.OFPIT_APPLY_ACTIONS,
                    actions,
                )
            ]

            flow_mod = parser.OFPFlowMod(
                datapath=dp,
                priority=100,
                idle_timeout=60,
                flags=dp.ofproto.OFPFF_SEND_FLOW_REM,
                match=match,
                instructions=instructions,
            )

            if not self._send_flowmod(
                dp,
                flow_mod,
                "INSTALL",
                {
                    "in_port": in_port,
                    "out_port": out_port,
                    **match_fields,
                },
            ):
                self.logger.error(
                    "FLOW_INSTALL_PARTIAL_FAILED "
                    "dpid=%016x sent_hops=%d",
                    dpid,
                    len(sent_hops),
                )

                # Rollback hanya hop yang sebelumnya berhasil dikirim.
                if sent_hops:
                    rollback_sent = self._delete_path(
                        sent_hops, match_fields
                    )

                    rollback_dpids = list(dict.fromkeys(
                        hop[0] for hop in sent_hops
                    ))

                    rollback_barrier = False
                    if rollback_sent:
                        rollback_barrier = self._wait_for_barriers(
                            rollback_dpids
                        )

                    rollback_ok = (
                        rollback_sent and rollback_barrier
                    )

                    self.logger.warning(
                        "FLOW_INSTALL_PARTIAL_ROLLBACK "
                        "success=%s hops=%s",
                        rollback_ok,
                        sent_hops,
                    )

                    # Simpan pekerjaan jika rollback belum terkonfirmasi.
                    if not rollback_ok and cleanup_context:
                        self._queue_cleanup(
                            cleanup_context["flow_key"],
                            sent_hops,
                            match_fields,
                            cleanup_context["direction"],
                            cleanup_context["reason"],
                        )

                return False

            sent_hops.append((dpid, in_port, out_port))

            self.logger.info(
                "FLOW_INSTALL_SENT dpid=%016x in=%d out=%d",
                dpid, in_port, out_port
            )

        return True

    def _install_background_udp_worker(
        self, dp, in_port, out_port, path, fields,
        flow_key, direction, background,
        src_ip, dst_ip, src_port, dst_port, packet_data
    ):
        path_dpids = [hop[0] for hop in path]
        delete_sent = False
        rollback_barrier = False

        try:
            installed = self._install_path(
                path, fields,
                {
                    "flow_key": flow_key,
                    "direction": direction,
                    "reason": "background_udp_partial_install",
                },
            )

            if not installed:
                self.logger.error(
                    "BACKGROUND_UDP_INSTALL_FAILED flow=%s",
                    background,
                )
                return

            if not self._wait_for_barriers(path_dpids):
                delete_sent = self._delete_path(path, fields)
                rollback_barrier = (
                    self._wait_for_barriers(path_dpids)
                    if delete_sent else False
                )

                if not (delete_sent and rollback_barrier):
                    self._queue_cleanup(
                        flow_key, path, fields, direction,
                        "background_udp_barrier_rollback",
                    )

                self.logger.error(
                    "BACKGROUND_UDP_INSTALL_UNCONFIRMED "
                    "flow=%s rollback_sent=%s rollback_confirmed=%s "
                    "cleanup_queued=%s",
                    background, delete_sent, rollback_barrier,
                    not (delete_sent and rollback_barrier),
                )
                return

            self.logger.info(
                "BACKGROUND_UDP_INSTALL_CONFIRMED "
                "flow=%s dpids=%s src=%s dst=%s sport=%d dport=%d",
                background, path_dpids,
                src_ip, dst_ip, src_port, dst_port,
            )

            parser = dp.ofproto_parser
            ofp = dp.ofproto

            dp.send_msg(parser.OFPPacketOut(
                datapath=dp,
                buffer_id=ofp.OFP_NO_BUFFER,
                in_port=in_port,
                actions=[parser.OFPActionOutput(out_port)],
                data=packet_data,
            ))

            self.logger.info(
                "BACKGROUND_UDP_FORWARD flow=%s direction=%s "
                "dpid=%016x in=%d out=%d",
                background, direction, dp.id, in_port, out_port,
            )

        except Exception:
            self.logger.exception(
                "BACKGROUND_UDP_WORKER_EXCEPTION flow=%s",
                background,
            )
        finally:
            with self.background_udp_semaphore:
                self.background_udp_pending.discard(flow_key)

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

        # Dedicated static routing untuk background UDP H3/H4 <-> H2.
        udp_pkt = pkt.get_protocol(udp.udp)

        if ip_pkt is not None and udp_pkt is not None:
            background = None

            if (
                ip_pkt.src == "10.0.0.3"
                and ip_pkt.dst == "10.0.0.2"
                and udp_pkt.dst_port == 5202
            ) or (
                ip_pkt.src == "10.0.0.2"
                and ip_pkt.dst == "10.0.0.3"
                and udp_pkt.src_port == 5202
            ):
                background = "H3"

            elif (
                ip_pkt.src == "10.0.0.4"
                and ip_pkt.dst == "10.0.0.2"
                and udp_pkt.dst_port == 5203
            ) or (
                ip_pkt.src == "10.0.0.2"
                and ip_pkt.dst == "10.0.0.4"
                and udp_pkt.src_port == 5203
            ):
                background = "H4"

            if background is not None:
                forward = ip_pkt.src != "10.0.0.2"

                if background == "H3":
                    path = (
                        [
                            (self.S2, 3, 2),
                            (self.S4, 1, 3),
                        ]
                        if forward else
                        [
                            (self.S4, 3, 1),
                            (self.S2, 2, 3),
                        ]
                    )
                else:
                    path = (
                        [
                            (self.S3, 3, 2),
                            (self.S4, 2, 3),
                        ]
                        if forward else
                        [
                            (self.S4, 3, 2),
                            (self.S3, 2, 3),
                        ]
                    )

                fields = {
                    "eth_type": ether_types.ETH_TYPE_IP,
                    "ipv4_src": ip_pkt.src,
                    "ipv4_dst": ip_pkt.dst,
                    "ip_proto": 17,
                    "udp_src": udp_pkt.src_port,
                    "udp_dst": udp_pkt.dst_port,
                }

                current_hop = next(
                    (
                        hop for hop in path
                        if hop[0] == dp.id and hop[1] == in_port
                    ),
                    None,
                )

                if current_hop is None:
                    self.logger.error(
                        "BACKGROUND_UDP_HOP_NOT_FOUND "
                        "flow=%s src=%s dst=%s sport=%d dport=%d "
                        "dpid=%016x in_port=%d",
                        background, ip_pkt.src, ip_pkt.dst,
                        udp_pkt.src_port, udp_pkt.dst_port,
                        dp.id, in_port,
                    )
                    return

                background_flow_key = (
                    ip_pkt.src, ip_pkt.dst, ip_pkt.proto,
                    udp_pkt.src_port, udp_pkt.dst_port,
                )
                background_direction = (
                    "forward" if forward else "reverse"
                )

                packet_data = bytes(msg.data)
                out_port = current_hop[2]

                with self.background_udp_semaphore:
                    if background_flow_key in self.background_udp_pending:
                        self.logger.info(
                            "BACKGROUND_UDP_INSTALL_IN_PROGRESS "
                            "flow=%s src=%s dst=%s sport=%d dport=%d",
                            background, ip_pkt.src, ip_pkt.dst,
                            udp_pkt.src_port, udp_pkt.dst_port,
                        )
                        return

                    self.background_udp_pending.add(background_flow_key)

                try:
                    hub.spawn(
                        self._install_background_udp_worker,
                        dp,
                        in_port,
                        out_port,
                        path,
                        fields,
                        background_flow_key,
                        background_direction,
                        background,
                        ip_pkt.src,
                        ip_pkt.dst,
                        udp_pkt.src_port,
                        udp_pkt.dst_port,
                        packet_data,
                    )
                except Exception:
                    with self.background_udp_semaphore:
                        self.background_udp_pending.discard(
                            background_flow_key
                        )
                    self.logger.exception(
                        "BACKGROUND_UDP_WORKER_SPAWN_FAILED flow=%s",
                        background,
                    )
                return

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

            if self.path_a_unavailable or self.link_failover_running:
                path_name = "B"
                self.flow_path_cache[flow_key] = "B"

                self.logger.warning(
                    "PACKET_IN_FORCE_PATH_B direction=%s "
                    "src=%s dst=%s proto=%d",
                    direction, ip_pkt.src, ip_pkt.dst, ip_pkt.proto
                )

            elif path_name is None:
                if self.EXPERIMENT_MODE == "BASELINE":
                    path_name = "A"
                    self.logger.info(
                        "BASELINE_PATH_SELECTED direction=%s path=A",
                        direction
                    )
                else:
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
            fallback_seq = 0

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
                    fallback_key = (flow_key, dp.id, in_port)
                    fallback_seq = self.debug_fallback_counts.get(fallback_key, 0) + 1
                    self.debug_fallback_counts[fallback_key] = fallback_seq
                    fallback_mono_ns = time.monotonic_ns()
                    migration_start_ns = self.debug_migration_started_ns.get(flow_key)
                    cleanup_done_ns = self.debug_cleanup_completed_ns.get(flow_key)
                    since_migration_ns = (
                        fallback_mono_ns - migration_start_ns
                        if migration_start_ns is not None else None
                    )
                    since_cleanup_ns = (
                        fallback_mono_ns - cleanup_done_ns
                        if cleanup_done_ns is not None else None
                    )
                    self.logger.warning(
                        "PATH_STALE_HOP_FALLBACK selected=%s "
                        "fallback=%s direction=%s "
                        "src=%s dst=%s proto=%s sport=%s dport=%s "
                        "dpid=%016x in_port=%d out_port=%d "
                        "fallback_seq=%d wall_ns=%d mono_ns=%d "
                        "since_migration_ns=%s since_cleanup_ns=%s",
                        path_name,
                        alternate_name,
                        direction,
                        flow_key[0],
                        flow_key[1],
                        flow_key[2],
                        flow_key[3],
                        flow_key[4],
                        dp.id,
                        in_port,
                        current_hop[2],
                        fallback_seq,
                        time.time_ns(),
                        fallback_mono_ns,
                        since_migration_ns,
                        since_cleanup_ns,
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
                if not self._install_path(
                    path,
                    fields,
                    {
                        "flow_key": flow_key,
                        "direction": direction,
                        "reason": "partial_packet_in_install",
                    },
                ):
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
                "src=%s dst=%s proto=%s sport=%s dport=%s "
                "stale_hop=%s dpid=%016x in=%d out=%d "
                "fallback_seq=%d wall_ns=%d mono_ns=%d",
                path_name,
                direction,
                flow_key[0],
                flow_key[1],
                flow_key[2],
                flow_key[3],
                flow_key[4],
                stale_hop,
                dp.id,
                in_port,
                out_port,
                fallback_seq,
                time.time_ns(),
                time.monotonic_ns(),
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

        # Fallback MAC learning dengan flooding adaptif.
        out_port = self.mac_to_port[dp.id].get(dst)

        if out_port is not None and out_port != in_port:
            actions = [
                parser.OFPActionOutput(out_port)
            ]
        else:
            # ARP dari H4 masuk melalui S3 port 3.
            # Teruskan menuju S4 melalui port 2 pada semua kondisi.
            if dp.id == self.S3 and in_port == 3:
                flood_ports = [2]

            elif self.path_a_unavailable or self.link_failover_running:
                adaptive_flood_ports = {
                    self.S1: [2, 3],
                    self.S2: [],
                    self.S3: [1, 2],
                    self.S4: [2, 3],
                }
                flood_ports = adaptive_flood_ports.get(dp.id, [])

            else:
                flood_ports = self.FLOOD_PORTS.get(dp.id, [])

            actions = [
                parser.OFPActionOutput(port)
                for port in flood_ports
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
