#!/bin/bash
set -Eeuo pipefail

ROOT="$HOME/sdn-project/results/V543_ADAPTIVE/Disruption_Scenario_20261205"
RUN_DIR="$ROOT/Baseline"
CTRL_LOG="$RUN_DIR/controller_baseline_disruption.log"
CTRL_PID=$(cat "$RUN_DIR/controller_baseline.pid")

TCP_LOG="$RUN_DIR/disruption_baseline_run01_tcp.log"
PING_LOG="$RUN_DIR/disruption_baseline_run01_ping.log"
FLOW_BEFORE="$RUN_DIR/disruption_baseline_run01_flow_before.txt"
FLOW_DOWN="$RUN_DIR/disruption_baseline_run01_flow_during_down.txt"
FLOW_AFTER="$RUN_DIR/disruption_baseline_run01_flow_after.txt"
LINK_LOG="$RUN_DIR/disruption_baseline_run01_link_timeline.txt"
LINK_DOWN="$RUN_DIR/disruption_baseline_run01_link_down_snapshot.txt"
TC_BEFORE="$RUN_DIR/disruption_baseline_run01_tc_before.txt"
TC_AFTER="$RUN_DIR/disruption_baseline_run01_tc_after.txt"
EVENT_LOG="$RUN_DIR/disruption_baseline_run01_controller_events.txt"
MANIFEST="$RUN_DIR/SHA256SUMS_BASELINE_RUN01.txt"

cd "$RUN_DIR"

echo "========== VALIDASI RUNNER =========="
kill -0 "$CTRL_PID"
[ "$(ss -tnp | grep ':6633' | grep -c ESTAB || true)" -eq 4 ]

for F in "$TCP_LOG" "$PING_LOG" "$FLOW_BEFORE" "$FLOW_DOWN" \
         "$FLOW_AFTER" "$LINK_LOG" "$LINK_DOWN" "$TC_BEFORE" \
         "$TC_AFTER" "$EVENT_LOG" "$MANIFEST"; do
    [ ! -e "$F" ] || {
        echo "ERROR: $F sudah ada. Tidak menimpa."
        exit 1
    }
done

for C in 412d21210e81 0fb80780fade; do
    if docker top "$C" 2>/dev/null | grep -q 'iperf3 -c'; then
        echo "ERROR: Klien iPerf3 masih aktif."
        exit 1
    fi
done

echo "Controller PID $CTRL_PID aktif; empat switch terhubung."

PID_H1=$(docker inspect -f '{{.State.Pid}}' 412d21210e81)
PID_S2=$(docker inspect -f '{{.State.Pid}}' 104b1d111c3a)
PID_S3=$(docker inspect -f '{{.State.Pid}}' 680227534ce5)

restore_link() {
    sudo -n nsenter -t "$PID_S2" -n ip link set dev eth2 up
}
trap restore_link EXIT

sudo -n true
restore_link
sleep 2

for SPEC in \
    "S2:104b1d111c3a:eth2" \
    "S4:20379d80068d:eth1" \
    "S3:680227534ce5:eth1" \
    "S3:680227534ce5:eth2" \
    "S4:20379d80068d:eth2"; do
    NAME="${SPEC%%:*}"
    REST="${SPEC#*:}"
    CID="${REST%%:*}"
    IFACE="${REST##*:}"
    STATE=$(docker exec "$CID" ovs-vsctl get Interface "$IFACE" link_state)
    echo "$NAME $IFACE = $STATE"
    [ "$STATE" = "up" ] || {
        echo "ERROR: Link belum pulih."
        exit 1
    }
done

LOG_START_LINE=$(wc -l < "$CTRL_LOG")

dump_flows() {
    LABEL="$1"
    DEST="$2"
    {
        echo "========== $LABEL =========="
        date -u
        for ENTRY in \
            "S1:a107f7455ede" \
            "S2:104b1d111c3a" \
            "S3:680227534ce5" \
            "S4:20379d80068d"; do
            NAME="${ENTRY%%:*}"
            CID="${ENTRY##*:}"
            echo
            echo "========== $NAME =========="
            docker exec "$CID" ovs-ofctl -O OpenFlow13 dump-flows br0
        done
    } > "$DEST"
}

echo
echo "========== TBF SEBELUM =========="
{
    echo "PATH A / S2 eth2"
    sudo -n nsenter -t "$PID_S2" -n tc -s qdisc show dev eth2
    echo
    echo "PATH B / S3 eth2"
    sudo -n nsenter -t "$PID_S3" -n tc -s qdisc show dev eth2
} > "$TC_BEFORE"

echo
echo "========== MULAI TRAFIK =========="
date -u | tee "$LINK_LOG"

sudo -n nsenter -t "$PID_H1" -n \
    ping -D -n -i 0.2 -w 180 10.0.0.2 \
    > "$PING_LOG" 2>&1 &
PING_PID=$!

docker exec 412d21210e81 \
    sh -c 'iperf3 -c 10.0.0.2 -p 5201 -t 180 -b 20M -i 1' \
    > "$TCP_LOG" 2>&1 &
TCP_PID=$!

sleep 25
dump_flows "BEFORE FAILURE" "$FLOW_BEFORE"

echo
echo "========== LINK DOWN S2 ETH2 =========="
date -u +'%Y-%m-%dT%H:%M:%S.%N%z' | tee -a "$LINK_LOG"
sudo -n nsenter -t "$PID_S2" -n ip link set dev eth2 down
sleep 2

{
    echo "Timestamp:"
    date -u +'%Y-%m-%dT%H:%M:%S.%N%z'
    echo
    echo "S2 eth2:"
    sudo -n nsenter -t "$PID_S2" -n ip -o link show dev eth2
    echo
    echo "S2 OpenFlow:"
    docker exec 104b1d111c3a ovs-ofctl -O OpenFlow13 show br0
    echo
    echo "S4 OpenFlow:"
    docker exec 20379d80068d ovs-ofctl -O OpenFlow13 show br0
    echo
    echo "Path B S3 eth2:"
    docker exec 680227534ce5 ovs-vsctl get Interface eth2 link_state
    echo
    echo "Path B S4 eth2:"
    docker exec 20379d80068d ovs-vsctl get Interface eth2 link_state
} > "$LINK_DOWN"

dump_flows "DURING LINK FAILURE" "$FLOW_DOWN"

echo "Link ditahan DOWN selama total sekitar 20 detik."
sleep 18

echo
echo "========== RESTORE PATH A =========="
restore_link
date -u +'%Y-%m-%dT%H:%M:%S.%N%z' | tee -a "$LINK_LOG"
sleep 5
dump_flows "AFTER RECOVERY" "$FLOW_AFTER"

echo
echo "========== MENUNGGU TCP DAN PING =========="
set +e
wait "$TCP_PID"
TCP_RC=$?
wait "$PING_PID"
PING_RC=$?
set -e

restore_link
trap - EXIT

echo "TCP exit code: $TCP_RC"
echo "Ping exit code: $PING_RC"

echo
echo "========== TBF SESUDAH =========="
{
    echo "PATH A / S2 eth2"
    sudo -n nsenter -t "$PID_S2" -n tc -s qdisc show dev eth2
    echo
    echo "PATH B / S3 eth2"
    sudo -n nsenter -t "$PID_S3" -n tc -s qdisc show dev eth2
} > "$TC_AFTER"

sed -n "$((LOG_START_LINE + 1)),\$p" "$CTRL_LOG" \
    > "$EVENT_LOG"

echo
echo "========== TCP SUMMARY =========="
grep -E 'local .*connected to|0\.00-.*(sender|receiver)|iperf Done' \
    "$TCP_LOG" || true

echo
echo "========== PING SUMMARY =========="
tail -8 "$PING_LOG"

echo
echo "========== CHECKSUM RUN01 =========="
sha256sum \
    "$SCRIPT" "$TCP_LOG" "$PING_LOG" \
    "$FLOW_BEFORE" "$FLOW_DOWN" "$FLOW_AFTER" \
    "$LINK_LOG" "$LINK_DOWN" "$TC_BEFORE" "$TC_AFTER" "$EVENT_LOG" \
    | tee "$MANIFEST"

echo
echo "========== RUN01 SELESAI =========="
date -u
