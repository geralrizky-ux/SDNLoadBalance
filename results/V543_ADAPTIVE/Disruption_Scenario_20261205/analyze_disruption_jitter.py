import csv
import re
import calendar
import statistics
from pathlib import Path
from decimal import Decimal
from datetime import datetime

DATASETS = {
    "Baseline": "Baseline/disruption_baseline_run",
    "Adaptive": "Adaptive/adaptive_disruption_run",
}

CSV_OUTPUT = Path("disruption_jitter_per_run.csv")
TXT_OUTPUT = Path("disruption_jitter_summary.txt")

def iso_epoch_ns(value):
    m = re.fullmatch(
        r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})\.(\d+)([+-]\d{4})',
        value
    )
    if not m:
        raise ValueError(f"Timestamp tidak valid: {value}")

    dt = datetime.strptime(
        m.group(1) + m.group(3),
        "%Y-%m-%dT%H:%M:%S%z"
    )

    return (
        Decimal(calendar.timegm(dt.utctimetuple()))
        + Decimal("0." + m.group(2))
    )

def load_replies(path):
    replies = []

    pattern = re.compile(
        r'^\[(\d+(?:\.\d+)?)\].*?'
        r'(?:icmp_seq|seq)=(\d+).*?'
        r'time=([\d.]+)\s*ms'
    )

    for line in path.read_text(errors="replace").splitlines():
        m = pattern.search(line)
        if m:
            replies.append((
                int(m.group(2)),
                Decimal(m.group(1)),
                Decimal(m.group(3))
            ))

    # Satu sampel untuk setiap nomor urut ICMP.
    unique = {}
    for seq, timestamp, rtt in replies:
        unique.setdefault(seq, (seq, timestamp, rtt))

    return sorted(unique.values(), key=lambda x: x[0])

def calculate_jitter(replies, down=None, up=None):
    variations = []

    for first, second in zip(replies, replies[1:]):
        seq1, time1, rtt1 = first
        seq2, time2, rtt2 = second

        # Hanya pasangan ICMP yang berurutan dan waktunya meningkat.
        if seq2 != seq1 + 1 or time2 <= time1:
            continue

        if down is not None:
            if not (down <= time1 < up and down <= time2 < up):
                continue

        variations.append(abs(rtt2 - rtt1))

    return variations

def stats(values):
    numbers = [float(x) for x in values if x is not None]

    if not numbers:
        return None, None, None, None

    return (
        statistics.mean(numbers),
        statistics.stdev(numbers) if len(numbers) >= 2 else 0.0,
        min(numbers),
        max(numbers),
    )

rows = []

for dataset, prefix in DATASETS.items():
    for run in range(1, 6):
        base = f"{prefix}{run:02d}"

        ping_file = Path(base + "_ping.log")
        timeline_file = Path(base + "_link_timeline.txt")

        if not ping_file.exists() or not timeline_file.exists():
            raise SystemExit(
                f"STOP: File tidak ditemukan: {ping_file} "
                f"atau {timeline_file}"
            )

        timestamps = re.findall(
            r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+[+-]\d{4}',
            timeline_file.read_text(errors="replace")
        )

        if len(timestamps) < 2:
            raise SystemExit(
                f"STOP: Timestamp link tidak lengkap pada {timeline_file}"
            )

        # Dua timestamp terakhir adalah link-down dan restoration.
        down = iso_epoch_ns(timestamps[-2])
        up = iso_epoch_ns(timestamps[-1])

        if up <= down:
            raise SystemExit(f"STOP: Urutan timestamp salah: {base}")

        replies = load_replies(ping_file)

        if len(replies) < 2:
            raise SystemExit(f"STOP: Sampel ping tidak cukup: {ping_file}")

        full = calculate_jitter(replies)
        outage = calculate_jitter(replies, down, up)

        if not full:
            raise SystemExit(f"STOP: Tidak ada pasangan RTT valid: {base}")

        # Outage jitter boleh N/A jika tidak ada balasan ICMP
        # yang membentuk pasangan RTT berurutan selama link-down.

        rows.append({
            "dataset": dataset,
            "run": run,
            "valid_ping_replies": len(replies),
            "full_pairs": len(full),
            "full_jitter_mean_ms": stats(full)[0],
            "full_jitter_sd_ms": stats(full)[1],
            "outage_pairs": len(outage),
            "outage_jitter_mean_ms": stats(outage)[0],
            "outage_jitter_sd_ms": stats(outage)[1],
            "link_down_duration_s": float(up - down),
        })

with CSV_OUTPUT.open("w", newline="") as f:
    writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
    writer.writeheader()
    writer.writerows(rows)

lines = []
lines.append("DISRUPTION - RTT JITTER ANALYSIS")
lines.append("Definition: mean absolute successive RTT variation")
lines.append("Only consecutive ICMP sequence numbers are paired.")
lines.append("Missing ICMP replies are not treated as RTT samples.")
lines.append("Outage period: link-down timestamp until restoration.")
lines.append("")

for dataset in DATASETS:
    subset = [r for r in rows if r["dataset"] == dataset]

    lines.append(f"===== {dataset.upper()} =====")

    for period, key in [
        ("Full 180-second test", "full_jitter_mean_ms"),
        ("During link outage", "outage_jitter_mean_ms"),
    ]:
        values = [r[key] for r in subset]
        mean, sd, minimum, maximum = stats(values)

        valid_runs = sum(v is not None for v in values)
        lines.append(period)
        lines.append(f"Valid runs: {valid_runs}/5")

        if mean is None:
            lines.append("Mean: N/A (tidak ada pasangan RTT valid)")
            lines.append("Sample SD: N/A")
            lines.append("Minimum: N/A")
            lines.append("Maximum: N/A")
        else:
            lines.append(f"Mean across valid runs: {mean:.6f} ms")
            lines.append(f"Sample SD: {sd:.6f} ms")
            lines.append(f"Minimum: {minimum:.6f} ms")
            lines.append(f"Maximum: {maximum:.6f} ms")

        lines.append("")

lines.append("PER-RUN RESULTS")
for r in rows:
    full_value = r["full_jitter_mean_ms"]
    outage_value = r["outage_jitter_mean_ms"]

    full_text = (
        f"{full_value:.6f} ms"
        if full_value is not None else "N/A"
    )
    outage_text = (
        f"{outage_value:.6f} ms"
        if outage_value is not None else "N/A"
    )

    lines.append(
        f'{r["dataset"]} Run{r["run"]:02d}: '
        f'full={full_text} ({r["full_pairs"]} pairs); '
        f'outage={outage_text} ({r["outage_pairs"]} pairs)'
    )

TXT_OUTPUT.write_text("\n".join(lines) + "\n")

print("\n".join(lines))
print(f"\nCSV saved: {CSV_OUTPUT}")
print(f"Summary saved: {TXT_OUTPUT}")
