#!/bin/bash

H1="GNS3.H1.f7f56168-425b-4879-af8e-4a6f43f6cca4"
H2="GNS3.H2.f7f56168-425b-4879-af8e-4a6f43f6cca4"
H3="GNS3.H3.f7f56168-425b-4879-af8e-4a6f43f6cca4"

TCP_DURATION=60
UDP_DURATION=55
UDP_DELAY=5

TCP_RATE="20M"
UDP_RATE="35M"

STAMP=$(date '+%Y%m%d_%H%M%S')
LOG="logs/CONGESTION/congestion_${STAMP}.log"

mkdir -p logs/CONGESTION

echo "================================================"
echo "       SDN ADAPTIVE LOAD BALANCING DEMO"
echo "             CONGESTION SCENARIO"
echo "================================================"
echo "TCP : H1 -> H2 | ${TCP_RATE} | ${TCP_DURATION}s"
echo "UDP : H3 -> H2 | ${UDP_RATE} | ${UDP_DURATION}s"
echo "UDP delay       : ${UDP_DELAY}s"
echo "Log             : ${LOG}"
echo

echo "[1] Memeriksa container..."
for C in "$H1" "$H2" "$H3"; do
    if ! docker inspect -f '{{.State.Running}}' "$C" 2>/dev/null | grep -q true; then
        echo "ERROR: Container tidak berjalan: $C"
        exit 1
    fi
done

echo "[2] Memeriksa aplikasi iPerf3..."
for C in "$H1" "$H3" "$H2"; do
    if ! docker exec "$C" iperf3 --version >/dev/null 2>&1; then
        echo "ERROR: iPerf3 tidak tersedia di $C"
        exit 1
    fi
done

echo "[3] Memeriksa koneksi H1 dan H3 ke H2..."
if ! docker exec "$H1" ping -c 2 -W 2 10.0.0.2; then
    echo "ERROR: H1 tidak dapat menjangkau H2."
    exit 1
fi

if ! docker exec "$H3" ping -c 2 -W 2 10.0.0.2; then
    echo "ERROR: H3 tidak dapat menjangkau H2."
    exit 1
fi

echo
echo "[4] Memeriksa server iPerf3 H2..."
if ! docker exec "$H2" sh -c 'ss -lnt 2>/dev/null | grep -q ":5201 "'; then
    echo "ERROR: Server TCP H2 port 5201 belum aktif."
    exit 1
fi

if ! docker exec "$H2" sh -c 'ss -lnt 2>/dev/null | grep -q ":5202 "'; then
    echo "ERROR: Server UDP H2 port 5202 belum aktif."
    exit 1
fi

echo "Server TCP 5201 : READY"
echo "Server UDP 5202 : READY"

echo
echo "[5] Memulai TCP H1 -> H2..."
echo "UDP akan dimulai ${UDP_DELAY} detik kemudian."
echo

{
    echo "=== CONGESTION DEMO ==="
    echo "Start: $(date)"
    echo "TCP target: $TCP_RATE, duration: ${TCP_DURATION}s"
    echo "UDP target: $UDP_RATE, duration: ${UDP_DURATION}s"
    echo
} | tee "$LOG"

set -o pipefail

docker exec "$H1" iperf3 \
    -c 10.0.0.2 -p 5201 \
    -t "$TCP_DURATION" -b "$TCP_RATE" -i 1 2>&1 |
    sed 's/^/[TCP H1-H2] /' | tee -a "$LOG" &

TCP_PID=$!

sleep "$UDP_DELAY"

echo
echo "[6] Memulai UDP background H3 -> H2..."
echo

docker exec "$H3" iperf3 \
    -c 10.0.0.2 -p 5202 \
    -u -b "$UDP_RATE" \
    -t "$UDP_DURATION" -i 1 2>&1 |
    sed 's/^/[UDP H3-H2] /' | tee -a "$LOG" &

UDP_PID=$!

wait "$TCP_PID"
TCP_RESULT=$?

wait "$UDP_PID"
UDP_RESULT=$?

{
    echo
    echo "=== DEMO FINISHED ==="
    echo "Finish: $(date)"
    echo "TCP exit code: $TCP_RESULT"
    echo "UDP exit code: $UDP_RESULT"
} | tee -a "$LOG"

echo
echo "================================================"
if [ "$TCP_RESULT" -eq 0 ] && [ "$UDP_RESULT" -eq 0 ]; then
    echo "CONGESTION SCENARIO SELESAI"
else
    echo "CONGESTION SCENARIO SELESAI DENGAN ERROR"
fi
echo "Hasil tersimpan: $LOG"
echo "================================================"

if [ "$TCP_RESULT" -ne 0 ] || [ "$UDP_RESULT" -ne 0 ]; then
    exit 1
fi
