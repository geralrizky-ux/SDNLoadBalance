import csv
import html
import math
import re
import sys
from pathlib import Path

source = Path(sys.argv[1])
outdir = Path(sys.argv[2])

required = {
    "scenario", "metric", "unit",
    "baseline_n", "baseline_mean", "baseline_sd",
    "adaptive_n", "adaptive_mean", "adaptive_sd",
    "adaptive_vs_baseline_change_pct", "interpretation"
}

with source.open(newline="", encoding="utf-8-sig") as f:
    reader = csv.DictReader(f)
    if not required.issubset(set(reader.fieldnames or [])):
        raise SystemExit("STOP: kolom CSV tidak sesuai.")
    rows = list(reader)

if len(rows) != 14:
    raise SystemExit(f"STOP: diharapkan 14 metrik, ditemukan {len(rows)}.")

seen = set()
for row in rows:
    key = (row["scenario"], row["metric"])
    if key in seen:
        raise SystemExit(f"STOP: duplikasi metrik: {key}")
    seen.add(key)

    for field in ("baseline_n", "adaptive_n"):
        row[field] = int(row[field])

    for field in ("baseline_mean", "baseline_sd",
                  "adaptive_mean", "adaptive_sd"):
        row[field] = float(row[field]) if row[field].strip() else None

    change = row["adaptive_vs_baseline_change_pct"].strip()
    row["change"] = float(change) if change else None

    if row["baseline_n"] not in (0, 5) or row["adaptive_n"] != 5:
        raise SystemExit(f"STOP: ukuran sampel tidak sesuai: {key}")

    if row["baseline_n"] == 0 and row["baseline_mean"] is not None:
        raise SystemExit(f"STOP: Baseline seharusnya N/A: {key}")

def slug(s):
    s = s.lower().replace("%", "percent")
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")

def fmt_value(value, unit):
    if unit == "Mbps":
        return f"{value:,.2f}"
    if unit == "count":
        return f"{value:,.1f}"
    if unit == "%":
        return f"{value:.4f}"
    if unit == "ms":
        return f"{value:.3f}"
    if unit == "seconds":
        return f"{value:.3f}"
    return f"{value:.3f}"

def fmt_tick(value, unit):
    if unit == "count":
        return f"{value:,.0f}"
    if unit == "%":
        return f"{value:.2f}"
    if unit == "Mbps":
        return f"{value:.1f}"
    if unit in ("ms", "seconds"):
        return f"{value:.2f}"
    return f"{value:.2f}"

def create_svg(row, index):
    W, H = 1600, 1000
    left, right = 250, 1500
    top, bottom = 190, 700
    plot_h = bottom - top
    plot_w = right - left

    unit = row["unit"]
    available = []
    if row["baseline_mean"] is not None:
        available.append(row["baseline_mean"] + row["baseline_sd"])
    available.append(row["adaptive_mean"] + row["adaptive_sd"])

    ymax = max(available) * 1.25
    if ymax <= 0:
        ymax = 1.0

    title = f'{row["scenario"]} | {row["metric"]}'
    subtitle = f'Mean ± sample SD | Adaptive and Baseline | n = 5 per method'

    if row["change"] is not None:
        change_text = f'Adaptive vs Baseline change: {row["change"]:+.2f}%'
        if "Descriptive only" in row["interpretation"]:
            change_text += " (descriptive only)"
    else:
        change_text = "Adaptive vs Baseline change: N/A"

    notes = []
    if row["baseline_n"] == 0:
        notes.append("Baseline: N/A — no valid RTT pairs during outage.")
        notes.append("Only the Adaptive measurement is plotted; no between-method comparison is possible.")
    if "Link-down injection duration" in row["metric"]:
        notes.append("Descriptive measure of injected link-down duration; not a convergence-time or performance-improvement measure.")
    if "RTT variation" in row["metric"]:
        notes.append("RTT variation is distinct from packet loss and average RTT.")
    if not notes:
        notes.append("Error bars show sample standard deviation (SD), not confidence intervals.")

    def ymap(v):
        return bottom - (v / ymax) * plot_h

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
        f'<title>{html.escape(title)}</title>',
        f'<desc>Baseline and Adaptive bar chart showing mean and sample standard deviation, generated from the REV2 scenario comparison CSV.</desc>',
        '<style>',
        'text{font-family:Arial,Helvetica,sans-serif;fill:#202938}',
        '.title{font-size:38px;font-weight:700}',
        '.subtitle{font-size:23px;fill:#455468}',
        '.tick{font-size:21px;fill:#4b5563}',
        '.category{font-size:27px;font-weight:600}',
        '.value{font-size:21px;font-weight:600}',
        '.note{font-size:19px;fill:#455468}',
        '.axis{stroke:#303846;stroke-width:2}',
        '.grid{stroke:#dce2e9;stroke-width:1.5}',
        '</style>',
        f'<text x="{W/2}" y="70" text-anchor="middle" class="title">{html.escape(title)}</text>',
        f'<text x="{W/2}" y="112" text-anchor="middle" class="subtitle">{html.escape(subtitle)}</text>',
        f'<text x="{W/2}" y="150" text-anchor="middle" class="subtitle">{html.escape(change_text)}</text>',
    ]

    # Grid, y-axis ticks, and axes.
    for i in range(6):
        value = ymax * i / 5
        y = ymap(value)
        parts.append(f'<line x1="{left}" y1="{y:.2f}" x2="{right}" y2="{y:.2f}" class="grid"/>')
        parts.append(
            f'<text x="{left-22}" y="{y+7:.2f}" text-anchor="end" class="tick">'
            f'{fmt_tick(value, unit)}</text>'
        )

    parts.extend([
        f'<line x1="{left}" y1="{top}" x2="{left}" y2="{bottom}" class="axis"/>',
        f'<line x1="{left}" y1="{bottom}" x2="{right}" y2="{bottom}" class="axis"/>',
        f'<text x="75" y="{(top+bottom)/2}" text-anchor="middle" class="category" transform="rotate(-90 75 {(top+bottom)/2})">{html.escape(unit)}</text>'
    ])

    centers = [570, 1180]
    bar_width = 260
    colors = ["#386A9B", "#D97835"]
    labels = ["Baseline", "Adaptive"]

    series = [
        (row["baseline_mean"], row["baseline_sd"], row["baseline_n"]),
        (row["adaptive_mean"], row["adaptive_sd"], row["adaptive_n"])
    ]

    for center, color, label, (mean, sd, n) in zip(centers, colors, labels, series):
        if mean is None:
            parts.append(
                f'<text x="{center}" y="{(top+bottom)/2}" text-anchor="middle" '
                f'font-size="34" font-weight="700" fill="#6b7280">N/A</text>'
            )
            parts.append(
                f'<text x="{center}" y="{(top+bottom)/2+38}" text-anchor="middle" '
                f'font-size="19" fill="#6b7280">n = {n}</text>'
            )
        else:
            y_mean = ymap(mean)
            y_hi = ymap(mean + sd)
            y_lo = ymap(max(0.0, mean - sd))
            bar_h = max(1.5, bottom - y_mean)
            x = center - bar_width / 2

            parts.append(
                f'<rect x="{x}" y="{y_mean:.2f}" width="{bar_width}" '
                f'height="{bar_h:.2f}" fill="{color}" rx="5"/>'
            )

            # Mean ± SD error bar and caps.
            parts.append(
                f'<line x1="{center}" y1="{y_hi:.2f}" x2="{center}" '
                f'y2="{y_lo:.2f}" stroke="#202938" stroke-width="4"/>'
            )
            parts.append(
                f'<line x1="{center-24}" y1="{y_hi:.2f}" '
                f'x2="{center+24}" y2="{y_hi:.2f}" stroke="#202938" stroke-width="4"/>'
            )
            parts.append(
                f'<line x1="{center-24}" y1="{y_lo:.2f}" '
                f'x2="{center+24}" y2="{y_lo:.2f}" stroke="#202938" stroke-width="4"/>'
            )

            value_label = (
                f'{fmt_value(mean, unit)} ± {fmt_value(sd, unit)}'
            )
            label_y = max(top + 28, y_hi - 18)
            parts.append(
                f'<text x="{center}" y="{label_y:.2f}" text-anchor="middle" '
                f'class="value">{html.escape(value_label)}</text>'
            )

        parts.append(
            f'<text x="{center}" y="750" text-anchor="middle" class="category">{label}</text>'
        )
        parts.append(
            f'<text x="{center}" y="785" text-anchor="middle" class="tick">n = {n}</text>'
        )

    parts.append(
        f'<text x="{W/2}" y="835" text-anchor="middle" class="note">'
        f'Figure {index:02d} | Source: SCENARIO_COMPARISON_V543_REV2_20261205.csv'
        f'</text>'
    )

    for j, note in enumerate(notes):
        parts.append(
            f'<text x="{W/2}" y="{880 + j*30}" text-anchor="middle" class="note">'
            f'{html.escape(note)}</text>'
        )

    parts.append("</svg>")

    filename = (
        f'{index:02d}_{slug(row["scenario"])}_{slug(row["metric"])}.svg'
    )
    (outdir / filename).write_text("\n".join(parts), encoding="utf-8")
    return filename

generated = []
for i, row in enumerate(rows, start=1):
    generated.append(create_svg(row, i))

readme = """FIGURES — SDN ADAPTIVE LOAD BALANCING V5.4.3
Scenario Comparison REV2 | 5 December 2026

CONTENTS
- One SVG figure per metric (14 figures).
- The figures use data directly from SCENARIO_COMPARISON_V543_REV2_20261205.csv.
- Bars show arithmetic mean.
- Error bars show sample standard deviation (SD), not confidence intervals.
- Baseline and Adaptive are plotted separately.
- Each metric is kept in its own chart and original unit.
- Sample size is shown for each method.

SPECIAL CASES
- Outage successive RTT variation: Baseline is N/A because baseline_n=0;
  only the Adaptive value is plotted. No zero value is imputed.
- Link-down injection duration is descriptive and is not presented as a
  network convergence time or performance improvement.
- RTT variation is not packet loss and is not average RTT.

INTERPRETATION
- These are descriptive plots, not tests of statistical significance.
- Error bars do not establish significance or non-significance.
- Values and sample sizes are taken from the REV2 CSV; no additional
  measurements or imputation were introduced.

SOURCE
SCENARIO_COMPARISON_V543_REV2_20261205.csv
"""

(outdir / "README_FIGURES_REV2.txt").write_text(readme, encoding="utf-8")

print(f"Generated figures: {len(generated)}")
for name in generated:
    print(name)
print("README_FIGURES_REV2.txt")
