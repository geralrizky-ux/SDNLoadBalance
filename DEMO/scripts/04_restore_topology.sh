#!/bin/bash

S2="GNS3.S2.f7f56168-425b-4879-af8e-4a6f43f6cca4"
H1="GNS3.H1.f7f56168-425b-4879-af8e-4a6f43f6cca4"

STAMP=$(date '+%Y%m%d_%H%M%S')
LOG="logs/RESTORE/restore_${STAMP}.log"

mkdir -p logs/RESTORE

echo "================================================"
echo "       SDN DEMO - TOPOLOGY RESTORATION"
echo "================================================"

{
    echo "=== TOPOLOGY RESTORATION ==="
    echo "Start: $(date)"
    echo
} | tee "$LOG"

echo "[1] Memeriksa container S2..."
if ! docker inspect -f '{{.State.Running}}' "$S2" 2>/dev/null | grep -q true; then
    echo "ERROR: Container S2 tidak berjalan." | tee -a "$LOG"
    exit 1
fi

echo "[2] Mengaktifkan S2 eth2..."
if docker exec "$S2" ip link set eth2 up; then
    echo "Perintah UP berhasil." | tee -a "$LOG"
else
    echo "ERROR: Gagal mengaktifkan S2 eth2." | tee -a "$LOG"
    exit 1
fi

echo
echo "[3] Memeriksa status S2 eth2..."
docker exec "$S2" ip -o link show eth2 | tee -a "$LOG"

if ! docker exec "$S2" ip -o link show eth2 |
    grep -q '<[^>]*UP[^>]*>'; then
    echo "ERROR: S2 eth2 belum berstatus UP." | tee -a "$LOG"
    exit 1
fi

echo
echo "[4] Memeriksa koneksi H1 ke H2..."
if docker exec "$H1" ping -c 3 -W 2 10.0.0.2 2>&1 | tee -a "$LOG"; then
    echo "Pemeriksaan ping selesai." | tee -a "$LOG"
else
    echo "PERINGATAN: Ping H1 ke H2 gagal." | tee -a "$LOG"
fi

{
    echo
    echo "Finish: $(date)"
    echo "Restoration command: SUCCESS"
} | tee -a "$LOG"

echo
echo "TOPOLOGY RESTORATION SELESAI"
echo "Log: $LOG"
