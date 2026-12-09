#!/usr/bin/env bash
set -Eeuo pipefail

ROOT="$HOME/sdn-project/results/V543_ADAPTIVE/Disruption_Scenario_20261205"
RUN_DIR="$ROOT/Adaptive"
BASE="adaptive_disruption_run04"
SCRIPT="$(readlink -f "$0")"

H1="412d21210e81"
H2="bd7cc53986c9"
H3="0fb80780fade"
S1="a107f7455ede"
S2="104b1d111c3a"
S3="680227534ce5"
S4="20379d80068d"

CTRL_LOG="$RUN_DIR/controller_adaptive_disruption_run04_controller.log"
CTRL_PID_FILE="$RUN_DIR/controller_adaptive_disruption_run04_controller.pid"
CTRL_SOURCE="$HOME/sdn-project/adaptive_controller_gns3_v5_4_3_adaptive.py"
EXPECTED_SHA="2e6067ec66ae9543a9e95351572e47d35d9d98ef02cdc471eda1ecb910ac5523"

echo "========== ADAPTIVE DISRUPTION RUN04 PREFLIGHT =========="

CTRL_PID="$(cat "$CTRL_PID_FILE")"
kill -0 "$CTRL_PID"
CTRL_CMD="$(tr '\0' ' ' < "/proc/$CTRL_PID/cmdline")"
[[ "$CTRL_CMD" == *adaptive_controller_gns3_v5_4_3_adaptive.py* ]]

CURRENT_SHA="$(sha256sum "$CTRL_SOURCE" | awk '{print $1}')"
[ "$CURRENT_SHA" = "$EXPECTED_SHA" ]

sudo -n true

ESTAB_COUNT="$(sudo -n ss -tnp | awk '$1=="ESTAB" && $4 ~ /:6633$/ {n++} END {print n+0}')"
[ "$ESTAB_COUNT" -eq 4 ]

docker top "$H2" | grep -q 'iperf3 -s -p 5201'

if docker top "$H1" | grep -q 'iperf3 -c'; then
    echo "ERROR: Klien iPerf3 H1 masih aktif."
    exit 1
fi

if docker top "$H3" | grep -q 'iperf3 -c'; then
    echo "ERROR: Klien iPerf3 H3 masih aktif."
    exit 1
fi

PID_H1="$(docker inspect -f '{{.State.Pid}}' "$H1")"
PID_S2="$(docker inspect -f '{{.State.Pid}}' "$S2")"
PID_S3="$(docker inspect -f '{{.State.Pid}}' "$S3")"

for SPEC in \
    "S1:$S1:eth1" \
    "S1:$S1:eth2" \
    "S2:$S2:eth1" \
    "S2:$S2:eth2" \
    "S3:$S3:eth1" \
    "S3:$S3:eth2" \
    "S4:$S4:eth1" \
    "S4:$S4:eth2"; do

    NAME="${SPEC%%:*}"
    REST="${SPEC#*:}"
    CID="${REST%%:*}"
    IFACE="${REST##*:}"

    STATE="$(docker exec "$CID" ovs-vsctl get Interface "$IFACE" link_state)"
    echo "$NAME $IFACE = $STATE"

    [ "$STATE" = "up" ] || {
        echo "ERROR: Interface belum UP."
        exit 1
    }
done

TBF_A="$(sudo -n nsenter -t "$PID_S2" -n tc -s qdisc show dev eth2)"
TBF_B="$(sudo -n nsenter -t "$PID_S3" -n tc -s qdisc show dev eth2)"

echo "$TBF_A" | grep -q 'rate 50Mbit burst 128Kb lat 50ms'
echo "$TBF_B" | grep -q 'rate 100Mbit burst 256Kb lat 50ms'

[ -f "$CTRL_LOG" ]

for SUFFIX in \
    tcp.log ping.log flow_before.txt flow_during_down.txt \
    flow_after.txt link_timeline.txt link_down_snapshot.txt \
    tc_before.txt tc_after.txt controller_events.txt \
    metadata.txt SHA256SUMS.txt; do

    [ ! -e "$RUN_DIR/${BASE}_${SUFFIX}" ] || {
        echo "ERROR: Hasil $SUFFIX sudah ada. Tidak menimpa."
        exit 1
    }
done

WORK_DIR="$(mktemp -d "$RUN_DIR/.run04_work.XXXXXX")"
INJECTED=0

TCP_LOG="$WORK_DIR/${BASE}_tcp.log"
PING_LOG="$WORK_DIR/${BASE}_ping.log"
FLOW_BEFORE="$WORK_DIR/${BASE}_flow_before.txt"
FLOW_DOWN="$WORK_DIR/${BASE}_flow_during_down.txt"
FLOW_AFTER="$WORK_DIR/${BASE}_flow_after.txt"
LINK_LOG="$WORK_DIR/${BASE}_link_timeline.txt"
LINK_DOWN="$WORK_DIR/${BASE}_link_down_snapshot.txt"
TC_BEFORE="$WORK_DIR/${BASE}_tc_before.txt"
TC_AFTER="$WORK_DIR/${BASE}_tc_after.txt"
EVENT_LOG="$WORK_DIR/${BASE}_controller_events.txt"
META="$WORK_DIR/${BASE}_metadata.txt"
MANIFEST="$WORK_DIR/${BASE}_SHA256SUMS.txt"

restore_link() {
    sudo -n nsenter -t "$PID_S2" -n ip link set dev eth2 up
}

on_exit() {
    local RC=$?

    if [ "$INJECTED" -eq 1 ]; then
        echo "SAFETY: Memulihkan S2 eth2."
        restore_link || echo "WARNING: Pemulihan interface gagal."
    fi

    if [ "$RC" -ne 0 ] && [ -n "${WORK_DIR:-}" ] && [ -d "$WORK_DIR" ]; then
        echo "RUNNER_EXIT_CODE=$RC" > "$WORK_DIR/runner_exit_status.txt"
        echo "Bukti sementara dipertahankan di: $WORK_DIR"
    fi
}
trap on_exit EXIT

dump_flows() {
    local LABEL="$1"
    local DEST="$2"

    {
        echo "========== $LABEL =========="
        date -u +'%Y-%m-%dT%H:%M:%S.%N%z'

        for ENTRY in \
            "S1:$S1" "S2:$S2" "S3:$S3" "S4:$S4"; do

            local NAME="${ENTRY%%:*}"
            local CID="${ENTRY##*:}"

            echo
            echo "========== $NAME =========="
            docker exec "$CID" ovs-ofctl -O OpenFlow13 dump-flows br0
        done
    } > "$DEST"
}

assert_path_a_rule() {
    local CID="$1"
    local IN_PORT="$2"
    local OUT_PORT="$3"
    local RULE

    RULE="$(
        docker exec "$CID" ovs-ofctl -O OpenFlow13 dump-flows br0 |
        grep "tp_src=$TCP_SPORT" |
        grep "tp_dst=5201" |
        head -1 || true
    )"

    echo "RULE: $RULE"

    [[ "$RULE" == *"in_port=$IN_PORT"* ]] &&
    [[ "$RULE" == *"actions=output:$OUT_PORT"* ]]
}

echo "Controller PID: $CTRL_PID"
echo "OpenFlow established connections: $ESTAB_COUNT"
echo "Controller SHA256: $CURRENT_SHA"
echo "TBF Path A/B: sesuai konfigurasi."
echo "Preflight berhasil."

LOG_START_LINE="$(wc -l < "$CTRL_LOG")"

{
    echo "EXPERIMENT_START"
    date -u +'%Y-%m-%dT%H:%M:%S.%N%z'
    echo "Controller PID=$CTRL_PID"
    echo "Controller SHA256=$CURRENT_SHA"
    echo "TCP target=10.0.0.2:5201 rate=20Mbps duration=180s"
    echo "Ping interval=0.2s duration=180s"
} > "$LINK_LOG"

{
    echo "PATH A / S2 eth2"
    printf '%s\n' "$TBF_A"
    echo
    echo "PATH B / S3 eth2"
    printf '%s\n' "$TBF_B"
} > "$TC_BEFORE"

echo "========== MULAI TRAFIK =========="

sudo -n nsenter -t "$PID_H1" -n \
    ping -D -n -i 0.2 -w 180 10.0.0.2 \
    > "$PING_LOG" 2>&1 &
PING_PID=$!

docker exec "$H1" \
    sh -c 'iperf3 -c 10.0.0.2 -p 5201 -t 180 -b 20M -i 1' \
    > "$TCP_LOG" 2>&1 &
TCP_PID=$!

sleep 25

dump_flows "BEFORE FAILURE" "$FLOW_BEFORE"

sed -n "$((LOG_START_LINE + 1)),\$p" "$CTRL_LOG" > "$EVENT_LOG"

PIN_LINE="$(
    grep -E \
    'FLOW_PATH_PIN direction=forward path=[AB] src=10\.0\.0\.1 dst=10\.0\.0\.2 proto=6 sport=[0-9]+ dport=5201' \
    "$EVENT_LOG" | tail -1 || true
)"

if [ -z "$PIN_LINE" ]; then
    echo "ERROR: Pin TCP forward port 5201 tidak ditemukan."
    echo "Tidak melakukan injeksi gangguan."
    wait "$TCP_PID" || true
    wait "$PING_PID" || true
    echo "PREFLIGHT_REJECTED: TCP flow pin tidak ditemukan." > "$META"
    sed -n "$((LOG_START_LINE + 1)),\$p" "$CTRL_LOG" > "$EVENT_LOG"
    ABORT_DIR="$RUN_DIR/preflight_rejected_${BASE}_$(date -u +%H%M%S)"
    mv "$WORK_DIR" "$ABORT_DIR"
    WORK_DIR=""
    echo "Bukti preflight disimpan di $ABORT_DIR"
    exit 21
fi

TCP_SPORT="$(sed -E 's/.*sport=([0-9]+) dport=5201.*/\1/' <<< "$PIN_LINE")"
TCP_PATH="$(sed -E 's/.*path=([AB]).*/\1/' <<< "$PIN_LINE")"

echo "TCP source port: $TCP_SPORT"
echo "TCP forward path: $TCP_PATH"

PATH_A_OK=0

if [ "$TCP_PATH" = "A" ] &&
   assert_path_a_rule "$S1" 3 1 &&
   assert_path_a_rule "$S2" 1 2 &&
   assert_path_a_rule "$S4" 1 3; then
    PATH_A_OK=1
fi

if [ "$PATH_A_OK" -ne 1 ]; then
    echo "ERROR: TCP tidak terbukti melewati Path A."
    echo "Tidak melakukan injeksi gangguan."
    wait "$TCP_PID" || true
    wait "$PING_PID" || true
    sed -n "$((LOG_START_LINE + 1)),\$p" "$CTRL_LOG" > "$EVENT_LOG"
    {
        echo "PREFLIGHT_REJECTED"
        echo "TCP_SPORT=$TCP_SPORT"
        echo "TCP_PATH=$TCP_PATH"
        echo "Path A rule validation=FAILED"
    } > "$META"
    ABORT_DIR="$RUN_DIR/preflight_rejected_${BASE}_$(date -u +%H%M%S)"
    mv "$WORK_DIR" "$ABORT_DIR"
    WORK_DIR=""
    echo "Bukti preflight disimpan di $ABORT_DIR"
    exit 22
fi

{
    echo "PREFLIGHT=PASS"
    echo "TCP_SPORT=$TCP_SPORT"
    echo "TCP_DPORT=5201"
    echo "TCP_FORWARD_PATH=A"
    echo "S1: in_port=3 out_port=1"
    echo "S2: in_port=1 out_port=2"
    echo "S4: in_port=1 out_port=3"
    echo "Controller SHA256=$CURRENT_SHA"
} > "$META"

echo "TCP 5-tuple dan Path A terverifikasi."
echo "========== LINK DOWN S2 ETH2 =========="

INJECTED=1
date -u +'%Y-%m-%dT%H:%M:%S.%N%z' | tee -a "$LINK_LOG"
sudo -n nsenter -t "$PID_S2" -n ip link set dev eth2 down

sleep 2

{
    echo "========== LINK DOWN SNAPSHOT =========="
    date -u +'%Y-%m-%dT%H:%M:%S.%N%z'
    echo
    echo "S2 eth2:"
    sudo -n nsenter -t "$PID_S2" -n ip -o link show dev eth2
    echo
    echo "S2 OpenFlow:"
    docker exec "$S2" ovs-ofctl -O OpenFlow13 show br0
    echo
    echo "S4 OpenFlow:"
    docker exec "$S4" ovs-ofctl -O OpenFlow13 show br0
    echo
    echo "Path B S3 eth2:"
    docker exec "$S3" ovs-vsctl get Interface eth2 link_state
    echo
    echo "Path B S4 eth2:"
    docker exec "$S4" ovs-vsctl get Interface eth2 link_state
} > "$LINK_DOWN"

dump_flows "DURING LINK FAILURE" "$FLOW_DOWN"

echo "Link down dipertahankan sekitar 20 detik."
sleep 18

echo "========== RESTORE PATH A =========="
restore_link
INJECTED=0
date -u +'%Y-%m-%dT%H:%M:%S.%N%z' | tee -a "$LINK_LOG"

sleep 5
dump_flows "AFTER RECOVERY" "$FLOW_AFTER"

echo "========== MENUNGGU TCP DAN PING =========="

if wait "$TCP_PID"; then TCP_RC=0; else TCP_RC=$?; fi
if wait "$PING_PID"; then PING_RC=0; else PING_RC=$?; fi

restore_link

{
    echo "PATH A / S2 eth2"
    sudo -n nsenter -t "$PID_S2" -n tc -s qdisc show dev eth2
    echo
    echo "PATH B / S3 eth2"
    sudo -n nsenter -t "$PID_S3" -n tc -s qdisc show dev eth2
} > "$TC_AFTER"

sed -n "$((LOG_START_LINE + 1)),\$p" "$CTRL_LOG" > "$EVENT_LOG"

{
    echo "TCP_EXIT_CODE=$TCP_RC"
    echo "PING_EXIT_CODE=$PING_RC"
    echo "TCP_SPORT=$TCP_SPORT"
    echo "TCP_FORWARD_PATH_BEFORE_FAILURE=A"
    echo "END_TIME_UTC=$(date -u +'%Y-%m-%dT%H:%M:%S.%N%z')"
} >> "$META"

echo
echo "========== FAILOVER EVIDENCE CHECK =========="

if grep -q 'LINK_FAILURE_DETECTED' "$EVENT_LOG"; then
    echo "LINK_FAILURE_DETECTED: ditemukan"
else
    echo "WARNING: LINK_FAILURE_DETECTED tidak ditemukan"
fi

if grep -q 'LINK_FAILOVER_COMPLETED.*path=B' "$EVENT_LOG"; then
    echo "LINK_FAILOVER_COMPLETED: ditemukan"
else
    echo "WARNING: LINK_FAILOVER_COMPLETED belum ditemukan"
fi

if grep -q 'PATH_A_RECOVERY_CONFIRMED' "$EVENT_LOG"; then
    echo "PATH_A_RECOVERY_CONFIRMED: ditemukan"
else
    echo "INFO: PATH_A_RECOVERY_CONFIRMED belum ditemukan"
fi

echo
echo "========== TCP SUMMARY =========="
grep -E 'local .*connected to|0\.00-.*(sender|receiver)|iperf Done' \
    "$TCP_LOG" || true

echo
echo "========== PING SUMMARY =========="
tail -8 "$PING_LOG"

echo
echo "========== CHECKSUM =========="

(
    cd "$WORK_DIR"
    sha256sum \
        "$SCRIPT" \
        "${BASE}_tcp.log" \
        "${BASE}_ping.log" \
        "${BASE}_flow_before.txt" \
        "${BASE}_flow_during_down.txt" \
        "${BASE}_flow_after.txt" \
        "${BASE}_link_timeline.txt" \
        "${BASE}_link_down_snapshot.txt" \
        "${BASE}_tc_before.txt" \
        "${BASE}_tc_after.txt" \
        "${BASE}_controller_events.txt" \
        "${BASE}_metadata.txt" \
        > "${BASE}_SHA256SUMS.txt"
)

mv "$WORK_DIR"/* "$RUN_DIR"/
rmdir "$WORK_DIR"
WORK_DIR=""

echo
echo "========== ADAPTIVE DISRUPTION RUN04 DATA CAPTURED =========="
echo "TCP exit code: $TCP_RC"
echo "Ping exit code: $PING_RC"
echo "Output directory: $RUN_DIR"
date -u
