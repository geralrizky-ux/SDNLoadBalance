#!/bin/bash

H1="GNS3.H1.f7f56168-425b-4879-af8e-4a6f43f6cca4"
H2="GNS3.H2.f7f56168-425b-4879-af8e-4a6f43f6cca4"

DURATION=60
RATE="20M"
PORT=5201

STAMP=$(date '+%Y%m%d_%H%M%S')
LOG="logs/NORMAL/normal_${STAMP}.log"

mkdir -p logs/NORMAL

echo "================================================"
echo "       SDN ADAPTIVE LOAD BALANCING DEMO"
echo "              NORMAL SCENARIO"
echo "================================================"
echo "Waktu     : $(date)"
echo "Duration  : ${DURATION} seconds"
echo "TCP Rate  : ${RATE}"
echo "Log       : ${LOG}"
echo

echo "[1] Memeriksa container..."
for C in "$H1" "$H2"; do
    if ! docker inspect -f '{{.State.Running}}' "$C" 2>/dev/null | grep -q true; then
        echo "ERROR: Container tidak berjalan: $C"
        exit 1
    fi
done

echo "[2] Memeriksa koneksi H1 ke H2..."
if ! docker exec "$H1" ping -c 2 -W 2 10.0.0.2; then
    echo "ERROR: H1 tidak dapat menjangkau H2."
    exit 1
fi

echo
echo "[3] Menjalankan TCP Normal Scenario..."
echo "==============================================="

docker exec "$H1" iperf3 \
    -c 10.0.0.2 \
    -p "$PORT" \
    -t "$DURATION" \
    -b "$RATE" \
    -i 1 2>&1 | tee "$LOG"

RESULT=${PIPESTATUS[0]}

echo
echo "==============================================="
if [ "$RESULT" -eq 0 ]; then
    echo "NORMAL SCENARIO SELESAI"
else
    echo "NORMAL SCENARIO GAGAL (exit code $RESULT)"
fi

echo "Hasil tersimpan: $LOG"
echo "==============================================="

exit "$RESULT"
