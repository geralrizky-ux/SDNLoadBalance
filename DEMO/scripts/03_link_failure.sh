#!/bin/bash

H1="GNS3.H1.f7f56168-425b-4879-af8e-4a6f43f6cca4"
H2="GNS3.H2.f7f56168-425b-4879-af8e-4a6f43f6cca4"
S2="GNS3.S2.f7f56168-425b-4879-af8e-4a6f43f6cca4"

TCP_DURATION=60
FAILURE_DELAY=10
LINK_DOWN_DURATION=20
TCP_RATE="20M"
PORT=5201

STAMP=$(date '+%Y%m%d_%H%M%S')
LOG="logs/LINK_FAILURE/link_failure_${STAMP}.log"

mkdir -p logs/LINK_FAILURE

LINK_CHANGED=0
TCP_PID=""

restore_link() {
    if [ "$LINK_CHANGED" -eq 1 ]; then
        echo
        echo "[RESTORE] Mengaktifkan kembali S2 eth2..."
        docker exec "$S2" ip link set eth2 up
        LINK_CHANGED=0
        echo "[RESTORE] Perintah pemulihan link telah dijalankan."
    fi
}

cleanup() {
    restore_link
}

trap cleanup EXIT
trap 'echo "[STOP] Pengujian dihentikan."; exit 130' INT
trap 'echo "[STOP] Pengujian dihentikan."; exit 143' TERM

echo "================================================"
echo "       SDN ADAPTIVE LOAD BALANCING DEMO"
echo "             LINK FAILURE SCENARIO"
echo "================================================"
echo "TCP duration : ${TCP_DURATION}s"
echo "TCP rate     : ${TCP_RATE}"
echo "Failure at   : ${FAILURE_DELAY}s"
echo "Link down    : ${LINK_DOWN_DURATION}s"
echo "Log          : ${LOG}"
echo

{
    echo "=== LINK FAILURE DEMO ==="
    echo "Start: $(date)"
    echo "TCP duration: ${TCP_DURATION}s"
    echo "TCP rate: ${TCP_RATE}"
    echo "Failure delay: ${FAILURE_DELAY}s"
    echo "Link down duration: ${LINK_DOWN_DURATION}s"
    echo
} | tee "$LOG"

echo "[1] Memeriksa container..."
for C in "$H1" "$H2" "$S2"; do
    if ! docker inspect -f '{{.State.Running}}' "$C" 2>/dev/null | grep -q true; then
        echo "ERROR: Container tidak berjalan: $C" | tee -a "$LOG"
        exit 1
    fi
done

echo "[2] Memeriksa koneksi H1 ke H2..."
if ! docker exec "$H1" ping -c 2 -W 2 10.0.0.2; then
    echo "ERROR: H1 tidak dapat menjangkau H2." | tee -a "$LOG"
    exit 1
fi

echo "[3] Memeriksa server TCP H2..."
if ! docker exec "$H2" sh -c 'ss -lnt 2>/dev/null | grep -q ":5201 "'; then
    echo "ERROR: Server TCP H2 port 5201 belum aktif." | tee -a "$LOG"
    exit 1
fi

echo "[4] Memastikan S2 eth2 dalam kondisi UP..."
if ! docker exec "$S2" ip link set eth2 up; then
    echo "ERROR: Tidak dapat mengaktifkan S2 eth2." | tee -a "$LOG"
    exit 1
fi

echo
echo "[5] Memulai TCP H1 -> H2..."
echo

docker exec "$H1" iperf3 \
    -c 10.0.0.2 -p "$PORT" \
    -t "$TCP_DURATION" -b "$TCP_RATE" -i 1 2>&1 |
    tee -a "$LOG" &

TCP_PID=$!

echo "[6] Menunggu ${FAILURE_DELAY} detik sebelum link failure..."
sleep "$FAILURE_DELAY"

if ! kill -0 "$TCP_PID" 2>/dev/null; then
    echo "ERROR: Proses TCP sudah berhenti sebelum link failure." | tee -a "$LOG"
    wait "$TCP_PID"
    exit 1
fi

echo
echo "[7] MEMATIKAN S2 eth2..."
echo "Waktu: $(date)" | tee -a "$LOG"

if ! docker exec "$S2" ip link set eth2 down; then
    echo "ERROR: Gagal mematikan S2 eth2." | tee -a "$LOG"
    exit 1
fi

LINK_CHANGED=1

echo "S2 eth2 DOWN selama ${LINK_DOWN_DURATION} detik." | tee -a "$LOG"

sleep "$LINK_DOWN_DURATION"

echo
echo "[8] MEMULIHKAN S2 eth2..."
echo "Waktu: $(date)" | tee -a "$LOG"

if docker exec "$S2" ip link set eth2 up; then
    LINK_CHANGED=0
    echo "S2 eth2 UP kembali." | tee -a "$LOG"
else
    echo "ERROR: Pemulihan gagal. Pengaman akan mencoba kembali." | tee -a "$LOG"
    exit 1
fi

echo
echo "[9] Menunggu TCP selesai..."
wait "$TCP_PID"
TCP_RESULT=$?

{
    echo
    echo "=== LINK FAILURE DEMO FINISHED ==="
    echo "Finish: $(date)"
    echo "TCP exit code: $TCP_RESULT"
    echo "Link restoration: $([ "$LINK_CHANGED" -eq 0 ] && echo "UP command successful" || echo "CHECK REQUIRED")"
} | tee -a "$LOG"

echo
echo "================================================"
if [ "$TCP_RESULT" -eq 0 ]; then
    echo "LINK FAILURE SCENARIO SELESAI"
else
    echo "LINK FAILURE SCENARIO SELESAI DENGAN ERROR"
fi
echo "Hasil tersimpan: $LOG"
echo "================================================"

exit "$TCP_RESULT"
