#!/bin/bash

BASE="$(cd "$(dirname "$0")/.." && pwd)"
SUMMARY="$BASE/DEMO_SUMMARY.txt"

{
    echo "======================================================"
    echo "       SDN ADAPTIVE LOAD BALANCING - DEMO SUMMARY"
    echo "======================================================"
    echo "Tanggal rekap : $(date)"
    echo "Direktori     : $BASE"
    echo

    for SCENARIO in NORMAL CONGESTION LINK_FAILURE RESTORE; do
        echo
        echo "======================================================"
        echo "SCENARIO: $SCENARIO"
        echo "======================================================"

        DIR="$BASE/logs/$SCENARIO"

        if [ ! -d "$DIR" ]; then
            echo "Direktori log belum tersedia."
            continue
        fi

        FILES=$(find "$DIR" -maxdepth 1 -type f -name '*.log' | sort)

        if [ -z "$FILES" ]; then
            echo "Belum ada log pengujian."
            continue
        fi

        while IFS= read -r FILE; do
            [ -z "$FILE" ] && continue

            echo
            echo "FILE: $(basename "$FILE")"
            echo "----------------------------------------------"

            grep -Ei \
            'sender|receiver|retransmits|lost/total|datagrams|jitter|S2 eth2|PATH STATUS|ACTIVE PATH|Path     :|TCP exit code|UDP exit code|LINK RESTORED|RESTORATION|SCENARIO SELESAI|DEMO FINISHED|Finish:' \
            "$FILE" | tail -n 30 || echo "Tidak ditemukan ringkasan metrik."

        done <<< "$FILES"
    done

    echo
    echo "======================================================"
    echo "AKHIR REKAP DEMO"
    echo "======================================================"
    echo "Catatan:"
    echo "- Hasil ini merupakan data demonstrasi."
    echo "- Tidak digabungkan dengan dataset resmi V5.4.3."
    echo "- Kesimpulan harus didasarkan pada log dan bukti yang tersedia."
} | tee "$SUMMARY"

echo
echo "Rekap berhasil dibuat:"
echo "$SUMMARY"
