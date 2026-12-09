import csv
import hashlib
import statistics
from pathlib import Path

D = Path(__file__).resolve().parent.parent
OUT = Path(__file__).resolve().parent
PID = "12828"

files = {
    "Idle": D / "controller_resources_idle_60s.log",
    "Active": D / "controller_resources_active_60s.log",
}

def describe(v):
    return {
        "n": len(v),
        "mean": statistics.mean(v),
        "sd": statistics.stdev(v) if len(v) > 1 else 0,
        "min": min(v),
        "max": max(v),
    }

def parse(path):
    result = {
        "Controller CPU": [],
        "Controller MEM": [],
        "Controller RES": [],
        "Controller VIRT": [],
        "Host CPU busy": [],
        "Host RAM used": [],
        "Host RAM used pct": [],
    }
    errors = 0

    for line in path.read_text(errors="replace").splitlines():
        s = line.strip()
        p = s.split()

        if len(p) >= 11 and p[0] == PID and p[1] == "vboxuser":
            try:
                result["Controller VIRT"].append(float(p[4]) / 1024)
                result["Controller RES"].append(float(p[5]) / 1024)
                result["Controller CPU"].append(float(p[8]))
                result["Controller MEM"].append(float(p[9]))
            except (ValueError, IndexError):
                errors += 1

        if s.startswith("%Cpu(s):"):
            import re
            m = re.search(r"([0-9.]+)\s+id\b", s)
            if m:
                result["Host CPU busy"].append(100-float(m.group(1)))

        if s.startswith("MiB Mem"):
            import re
            m = re.search(
                r"MiB Mem\s*:\s*([0-9.]+)\s+total,\s*"
                r"([0-9.]+)\s+free,\s*([0-9.]+)\s+used", s)
            if m:
                total, free, used = map(float, m.groups())
                result["Host RAM used"].append(used)
                result["Host RAM used pct"].append(used/total*100)

    if errors:
        raise ValueError(f"{path.name}: {errors} parse errors")

    if any(len(v) != 61 for v in result.values()):
        raise ValueError(f"{path.name}: sample count tidak sesuai 61")

    return result

parsed = {name: parse(path) for name, path in files.items()}

units = {
    "Controller CPU": "%",
    "Controller MEM": "%",
    "Controller RES": "MiB",
    "Controller VIRT": "MiB",
    "Host CPU busy": "%",
    "Host RAM used": "MiB",
    "Host RAM used pct": "%",
}

rows = []
for condition, metrics in parsed.items():
    for metric, values in metrics.items():
        s = describe(values)
        rows.append({
            "condition": condition,
            "scope_metric": metric,
            "unit": units[metric],
            **s
        })

csv_path = OUT / "resource_usage_comparison_20261206.csv"
with csv_path.open("w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=rows[0].keys())
    w.writeheader()
    w.writerows(rows)

lines = [
    "RESOURCE USAGE ANALYSIS — RYU SDN V5.4.3",
    "Follow-up validation, 6 December 2026",
    "Source: 60-second Idle and Active top logs",
    "Active workload: TCP H1 to H2, target 20 Mbps",
    "Process PID in source logs: 12828",
    "Each condition: 61 time snapshots, not 61 independent runs",
    "",
    "MEAN +/- SAMPLE SD; MINIMUM; MAXIMUM",
]

for metric, unit in units.items():
    a = describe(parsed["Idle"][metric])
    b = describe(parsed["Active"][metric])
    delta = b["mean"] - a["mean"]
    lines += [
        "",
        f"{metric} ({unit})",
        f"  Idle:   {a['mean']:.6f} +/- {a['sd']:.6f}; "
        f"min {a['min']:.6f}; max {a['max']:.6f}",
        f"  Active: {b['mean']:.6f} +/- {b['sd']:.6f}; "
        f"min {b['min']:.6f}; max {b['max']:.6f}",
        f"  Active - Idle: {delta:+.6f} {unit}",
    ]

lines += [
    "",
    "INTERPRETATION AND LIMITATIONS",
    "- Controller CPU and memory refer to the Ryu process identified by PID 12828.",
    "- Host CPU and RAM are system-wide measurements, not Ryu-only usage.",
    "- RES is resident memory; VIRT is virtual address space.",
    "- top CPU readings have limited resolution and are time-sampled.",
    "- The 61 snapshots per condition are temporal observations from one session.",
    "- This is one 60-second Idle observation and one 60-second Active observation.",
    "- Do not present these values as five-run averages or independent-run statistics.",
    "- Follow-up resource measurements are separate from the 30 main experiments.",
    "- CPU/memory usage does not measure OpenFlow message-count overhead.",
]
txt_path = OUT / "resource_usage_comparison_20261206.txt"
txt_path.write_text("\n".join(lines) + "\n")

inputs = [
    files["Idle"],
    files["Active"],
    D / "followup_metrics_summary.txt",
]
with (OUT / "INPUT_SHA256SUMS_RESOURCE_20261206.txt").open("w") as f:
    for p in inputs:
        f.write(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p}\n")

print("Created:", csv_path)
print("Created:", txt_path)
print("Rows:", len(rows))
print("Samples per condition:", 61)
