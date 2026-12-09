#!/bin/bash

S1="GNS3.OpenVswitch-1.f7f56168-425b-4879-af8e-4a6f43f6cca4"
S2="GNS3.S2.f7f56168-425b-4879-af8e-4a6f43f6cca4"
S3="GNS3.S3.f7f56168-425b-4879-af8e-4a6f43f6cca4"
S4="GNS3.S4.f7f56168-425b-4879-af8e-4a6f43f6cca4"

SCENARIO="${1:-MONITORING}"
STAMP=$(date '+%Y%m%d_%H%M%S')
LOG="../DEMO/logs/${SCENARIO}/monitor_${STAMP}.log"

mkdir -p "../DEMO/logs/${SCENARIO}"

get_flows() {
    docker exec "$1" ovs-ofctl -O OpenFlow13 dump-flows br0 2>/dev/null |
    awk '
    /tcp/ && /nw_src=10.0.0.1/ && /nw_dst=10.0.0.2/ && /tp_dst=5201/ {
        p=b=s=o="-"
        if (match($0,/n_packets=[0-9]+/)) p=substr($0,RSTART+10,RLENGTH-10)
        if (match($0,/n_bytes=[0-9]+/)) b=substr($0,RSTART+8,RLENGTH-8)
        if (match($0,/tp_src=[0-9]+/)) s=substr($0,RSTART+7,RLENGTH-7)
        if (match($0,/actions=output:[0-9]+/)) o=substr($0,RSTART+15,RLENGTH-15)
        print "sport=" s " packets=" p " bytes=" b " output=" o
    }'
}

while true; do
    T=$(date '+%Y-%m-%d %H:%M:%S')

    F1=$(get_flows "$S1")
    F2=$(get_flows "$S2")
    F3=$(get_flows "$S3")
    F4=$(get_flows "$S4")

    A="NO"
    B="NO"
    [[ -n "$F2" ]] && A="YES"
    [[ -n "$F3" ]] && B="YES"

    if [[ -z "$F1" ]]; then
        STATUS="IDLE - NO ACTIVE TCP FLOW"
    elif echo "$F1" | grep -q 'output=1' &&
         echo "$F1" | grep -q 'output=2'; then
        STATUS="MULTIPLE PATHS - CHECK FLOWS"
    elif echo "$F1" | grep -q 'output=1'; then
        STATUS="PATH A - S1 > S2 > S4"
    elif echo "$F1" | grep -q 'output=2'; then
        STATUS="PATH B - S1 > S3 > S4"
    else
        STATUS="PATH UNKNOWN - CHECK FLOW"
    fi

    LINK=$(docker exec "$S2" ip -o link show eth2 2>/dev/null)
    if echo "$LINK" | grep -q '<[^>]*UP[^>]*>'; then
        LINK_STATUS="UP"
    else
        LINK_STATUS="DOWN / UNAVAILABLE"
    fi

    {
        echo "======================================================"
        echo "SDN ADAPTIVE LOAD BALANCING DEMO MONITOR"
        echo "Scenario : $SCENARIO"
        echo "Waktu    : $T"
        echo "Path     : $STATUS"
        echo "S2 eth2  : $LINK_STATUS"
        echo "Path A flow at S2: $A"
        echo "Path B flow at S3: $B"
        echo
        echo "[S1]"; echo "${F1:-No matching forward flow}"
        echo "[S2]"; echo "${F2:-No matching forward flow}"
        echo "[S3]"; echo "${F3:-No matching forward flow}"
        echo "[S4]"; echo "${F4:-No matching forward flow}"
        echo
    } >> "$LOG"

    clear
    echo "======================================================"
    echo "       SDN ADAPTIVE LOAD BALANCING - DEMO MONITOR"
    echo "======================================================"
    echo "Scenario : $SCENARIO"
    echo "Waktu    : $T"
    echo
    echo "PATH STATUS : $STATUS"
    echo "S2 eth2     : $LINK_STATUS"
    echo "Path A flow : $A"
    echo "Path B flow : $B"
    echo
    echo "---------------- SWITCH FLOWS -----------------------"
    echo "[S1]"; echo "${F1:-No matching forward flow}"; echo
    echo "[S2]"; echo "${F2:-No matching forward flow}"; echo
    echo "[S3]"; echo "${F3:-No matching forward flow}"; echo
    echo "[S4]"; echo "${F4:-No matching forward flow}"; echo
    echo "Log: $LOG"
    echo "Refresh 2 detik | CTRL+C untuk berhenti"

    sleep 2
done
