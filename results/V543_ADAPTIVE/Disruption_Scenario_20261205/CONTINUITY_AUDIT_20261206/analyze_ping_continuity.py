import csv
import re
import hashlib
import statistics
from pathlib import Path
from datetime import datetime, timezone
from decimal import Decimal

ROOT = Path("results/V543_ADAPTIVE/Disruption_Scenario_20261205")
OUT = ROOT / "CONTINUITY_AUDIT_20261206"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

def parse_iso_ns(line):
    m = re.fullmatch(
        r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\.(\d+)([+-]\d{4})",
        line.strip()
    )
    if not m:
        return None

    whole, fraction, offset = m.groups()
    dt = datetime.strptime(
        whole + offset, "%Y-%m-%dT%H:%M:%S%z"
    ).astimezone(timezone.utc)

    delta = dt - EPOCH
    whole_seconds = delta.days * 86400 + delta.seconds
    epoch_value = (
        Decimal(whole_seconds)
        + Decimal(fraction) / (Decimal(10) ** len(fraction))
    )
    return epoch_value

PING_PATTERN = re.compile(
    r"^\[(\d+\.\d+)\].*icmp_seq=(\d+).*time=([\d.]+)\s*ms"
)
SUMMARY_PATTERN = re.compile(
    r"(\d+) packets transmitted,\s*(\d+) received"
)

rows = []
source_files = []

for method in ("Baseline", "Adaptive"):
    folder = ROOT / method
    prefix = (
        "disruption_baseline"
        if method == "Baseline"
        else "adaptive_disruption"
    )

    for run in range(1, 6):
        tag = f"{run:02d}"
        stem = f"{prefix}_run{tag}"

        timeline = folder / f"{stem}_link_timeline.txt"
        ping_file = folder / f"{stem}_ping.log"

        if not timeline.is_file() or not ping_file.is_file():
            raise SystemExit(f"Missing source file for {method} Run{tag}")

        source_files.extend([timeline, ping_file])

        times = [
            parse_iso_ns(line)
            for line in timeline.read_text().splitlines()
        ]
        times = [x for x in times if x is not None]

        if len(times) < 2:
            raise SystemExit(f"Invalid timeline for {method} Run{tag}")

        down, up = times[-2], times[-1]
        if up <= down:
            raise SystemExit(f"Invalid link marker order: {method} Run{tag}")

        ping_text = ping_file.read_text(errors="replace")
        summary = SUMMARY_PATTERN.search(ping_text)

        if not summary:
            raise SystemExit(f"Ping summary missing: {method} Run{tag}")

        sent, received = map(int, summary.groups())
        if sent <= 0 or received > sent:
            raise SystemExit(f"Invalid ping counts: {method} Run{tag}")

        replies = []
        for line in ping_text.splitlines():
            m = PING_PATTERN.search(line)
            if m:
                replies.append((Decimal(m.group(1)), int(m.group(2))))

        replies.sort(key=lambda x: x[0])

        before = [r for r in replies if r[0] < down]
        inside = [r for r in replies if down <= r[0] <= up]
        after = [r for r in replies if r[0] > up]

        if not before or not after:
            raise SystemExit(
                f"Missing successful ping before/after markers: {method} Run{tag}"
            )

        last_before = before[-1]
        first_after = after[0]

        segment = [
            r for r in replies
            if last_before[0] <= r[0] <= first_after[0]
        ]

        gaps = [
            (
                segment[i+1][0] - segment[i][0],
                segment[i][1],
                segment[i+1][1]
            )
            for i in range(len(segment)-1)
        ]

        if not gaps:
            raise SystemExit(f"No inter-reply gap available: {method} Run{tag}")

        max_gap, gap_start_seq, gap_end_seq = max(gaps, key=lambda x: x[0])

        rows.append({
            "method": method,
            "run": tag,
            "link_down_marker_utc_epoch": str(down),
            "link_up_marker_utc_epoch": str(up),
            "marker_interval_s": f"{float(up-down):.9f}",
            "ping_sent": sent,
            "ping_received": received,
            "overall_icmp_loss_pct": f"{(sent-received)/sent*100:.6f}",
            "successful_replies_inside_marker_window": len(inside),
            "last_success_before_marker_seq": last_before[1],
            "last_success_before_marker_delta_s": f"{float(last_before[0]-down):.6f}",
            "first_success_after_marker_seq": first_after[1],
            "first_success_after_marker_delta_s": f"{float(first_after[0]-up):.6f}",
            "maximum_inter_reply_gap_s": f"{float(max_gap):.9f}",
            "gap_start_sequence": gap_start_seq,
            "gap_end_sequence": gap_end_seq,
        })

csv_path = OUT / "disruption_ping_continuity_per_run_20261206.csv"
with csv_path.open("w", newline="", encoding="utf-8") as f:
    writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
    writer.writeheader()
    writer.writerows(rows)

summary_path = OUT / "disruption_ping_continuity_summary_20261206.txt"

groups = {}
for row in rows:
    groups.setdefault(row["method"], []).append(
        float(row["maximum_inter_reply_gap_s"])
    )

baseline = groups["Baseline"]
adaptive = groups["Adaptive"]

def describe(values):
    return (
        f"n={len(values)}, mean={statistics.mean(values):.6f} s, "
        f"sample SD={statistics.stdev(values):.6f} s, "
        f"min={min(values):.6f} s, max={max(values):.6f} s"
    )

reduction = (
    (statistics.mean(baseline)-statistics.mean(adaptive))
    / statistics.mean(baseline) * 100
)

lines = [
    "DISRUPTION — ICMP CONTINUITY AUDIT",
    "Date: 6 December 2026",
    "",
    "Maximum ICMP inter-reply gap (last successful reply before the",
    "link-down marker through the first successful reply after the",
    "link-up marker):",
    "",
    "Baseline: " + describe(baseline),
    "Adaptive: " + describe(adaptive),
    "",
    f"Absolute mean gap difference: {statistics.mean(baseline)-statistics.mean(adaptive):.6f} s",
    f"Adaptive relative mean gap reduction: {reduction:.4f}%",
    "",
    "ICMP responses inside the link marker interval:",
]

for method in ("Baseline", "Adaptive"):
    values = [
        int(row["successful_replies_inside_marker_window"])
        for row in rows if row["method"] == method
    ]
    lines.append(
        f"{method}: per-run={values}; "
        f"total={sum(values)} across 5 runs"
    )

lines += [
    "",
    "Interpretation and limitations:",
    "1. This metric measures the largest observed interval between",
    "   consecutive successful ICMP replies around the disruption window.",
    "2. It is not exact controller detection latency, network convergence",
    "   time, or end-to-end recovery time.",
    "3. Link markers bracket shell commands: link-down marker is written",
    "   before the interface-down command; link-up marker is written",
    "   after the interface-up command. Marker interval is not exact",
    "   physical interface-down duration.",
    "4. The ping logs use epoch timestamps and the timeline uses UTC ISO",
    "   timestamps; both are compared on the same Unix time basis.",
    "5. The source experiment logs are read-only inputs. These derived",
    "   results are supplementary and do not replace original metrics.",
    "",
    "Source files: five Baseline and five Adaptive timeline/ping pairs.",
]

summary_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

# Hash every source file used by this audit.
with (OUT / "INPUT_SHA256SUMS.txt").open("w", encoding="utf-8") as f:
    for path in sorted(source_files):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        f.write(f"{digest}  {path.as_posix()}\n")

print("AUDIT ROWS:", len(rows))
print("BASELINE:", describe(baseline))
print("ADAPTIVE:", describe(adaptive))
print(f"MEAN GAP REDUCTION: {reduction:.4f}%")
print("CSV:", csv_path)
print("SUMMARY:", summary_path)
print("SOURCE HASHES:", len(source_files))
