import csv
import math
import statistics
import hashlib
from itertools import combinations
from pathlib import Path

ROOT = Path("results/V543_ADAPTIVE")
OUT = ROOT / "STATISTICAL_ANALYSIS_20261206"

SOURCES = {
    "Normal": ROOT / "Normal_Scenario_20261205/normal_comparison_derived_20261205.csv",
    "Congestion": ROOT / "Congestion_Scenario_20261205/congestion_comparison_derived_20261205.csv",
    "Disruption": ROOT / "Disruption_Scenario_20261205/disruption_comparison_derived_20261205.csv",
}

METRICS = [
    ("Normal", "tcp_retransmissions", "TCP retransmissions", "count"),
    ("Congestion", "tcp_retransmissions", "TCP retransmissions", "count"),
    ("Congestion", "udp_receiver_mbps", "UDP receiver throughput", "Mbps"),
    ("Congestion", "udp_loss_pct", "UDP packet loss", "%"),
    ("Congestion", "udp_jitter_ms", "UDP jitter", "ms"),
    ("Disruption", "tcp_retransmissions", "TCP retransmissions", "count"),
    ("Disruption", "ping_loss_pct", "ICMP packet loss", "%"),
    ("Disruption", "rtt_avg_ms", "Average RTT", "ms"),
    ("Disruption", "full_successive_rtt_variation_mean_ms",
     "Full-period successive RTT variation", "ms"),
]

def read_groups(path, scenario, field):
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    group_column = "dataset" if scenario == "Disruption" else "mode"
    groups = {"Baseline": [], "Adaptive": []}

    for row in rows:
        method = row[group_column]
        if method not in groups:
            raise ValueError(f"Unexpected group: {method}")
        value = row.get(field, "").strip()
        if value:
            groups[method].append(float(value))

    if len(groups["Baseline"]) != 5 or len(groups["Adaptive"]) != 5:
        raise ValueError(
            f"{scenario}/{field}: expected 5 values per group, "
            f"got {len(groups['Baseline'])} and {len(groups['Adaptive'])}"
        )

    return groups["Baseline"], groups["Adaptive"]

# Regularized incomplete beta function: used for Student's t distribution.
def beta_cf(a, b, x):
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    tiny = 1e-300

    if abs(d) < tiny:
        d = tiny

    d = 1.0 / d
    h = d

    for m in range(1, 10001):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))

        d = 1.0 + aa * d
        if abs(d) < tiny:
            d = tiny

        c = 1.0 + aa / c
        if abs(c) < tiny:
            c = tiny

        d = 1.0 / d
        h *= d * c

        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < tiny:
            d = tiny

        c = 1.0 + aa / c
        if abs(c) < tiny:
            c = tiny

        d = 1.0 / d
        delta = d * c
        h *= delta

        if abs(delta - 1.0) < 3e-14:
            break

    return h

def regularized_beta(a, b, x):
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0

    bt = math.exp(
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
        + a * math.log(x) + b * math.log1p(-x)
    )

    if x < (a + 1.0) / (a + b + 2.0):
        return bt * beta_cf(a, b, x) / a

    return 1.0 - bt * beta_cf(b, a, 1.0 - x) / b

def t_cdf(t, df):
    x = df / (df + t*t)
    ib = regularized_beta(df / 2.0, 0.5, x)
    return 1.0 - 0.5 * ib if t >= 0 else 0.5 * ib

def t_quantile(probability, df):
    low, high = -1000.0, 1000.0

    for _ in range(180):
        mid = (low + high) / 2.0
        if t_cdf(mid, df) < probability:
            low = mid
        else:
            high = mid

    return (low + high) / 2.0

def welch_statistics(baseline, adaptive):
    n1, n2 = len(baseline), len(adaptive)
    mean1, mean2 = statistics.mean(baseline), statistics.mean(adaptive)
    sd1, sd2 = statistics.stdev(baseline), statistics.stdev(adaptive)

    diff = mean2 - mean1
    v1, v2 = sd1**2, sd2**2

    se2 = v1/n1 + v2/n2
    if se2 <= 0:
        raise ValueError("Welch standard error is zero.")

    se = math.sqrt(se2)
    df = se2**2 / (
        (v1/n1)**2/(n1-1) + (v2/n2)**2/(n2-1)
    )

    t_value = diff / se
    p_value = 2.0 * (1.0 - t_cdf(abs(t_value), df))
    critical = t_quantile(0.975, df)

    return {
        "baseline_mean": mean1,
        "baseline_sd": sd1,
        "adaptive_mean": mean2,
        "adaptive_sd": sd2,
        "difference": diff,
        "welch_df": df,
        "welch_t": t_value,
        "welch_p": p_value,
        "ci_low": diff - critical*se,
        "ci_high": diff + critical*se,
    }

def exact_permutation_p(baseline, adaptive):
    # Enumerate all 252 allocations of 10 observations into groups of 5.
    pooled = list(baseline) + list(adaptive)
    n = len(baseline)
    observed = statistics.mean(adaptive) - statistics.mean(baseline)

    extreme = 0
    total = 0

    for selected in combinations(range(len(pooled)), n):
        selected_set = set(selected)
        group1 = [pooled[i] for i in selected]
        group2 = [pooled[i] for i in range(len(pooled)) if i not in selected_set]

        permuted_diff = statistics.mean(group2) - statistics.mean(group1)

        if abs(permuted_diff) >= abs(observed) - 1e-12:
            extreme += 1
        total += 1

    return extreme / total

def cliffs_delta(baseline, adaptive):
    comparisons = [
        1 if a > b else -1 if a < b else 0
        for b in baseline
        for a in adaptive
    ]
    return sum(comparisons) / len(comparisons)

def holm_adjust(p_values):
    count = len(p_values)
    order = sorted(range(count), key=lambda i: p_values[i])
    adjusted = [0.0] * count
    running = 0.0

    for rank, index in enumerate(order):
        value = min(1.0, (count-rank) * p_values[index])
        running = max(running, value)
        adjusted[index] = running

    return adjusted

results = []
source_hashes = []

for scenario, path in SOURCES.items():
    if not path.is_file():
        raise SystemExit(f"Missing source CSV: {path}")

    source_hashes.append(
        (hashlib.sha256(path.read_bytes()).hexdigest(), path.as_posix())
    )

for scenario, field, label, unit in METRICS:
    baseline, adaptive = read_groups(
        SOURCES[scenario], scenario, field
    )

    result = {
        "scenario": scenario,
        "metric": label,
        "unit": unit,
        "baseline_n": 5,
        "adaptive_n": 5,
        **welch_statistics(baseline, adaptive),
        "exact_permutation_p": exact_permutation_p(baseline, adaptive),
        "cliffs_delta": cliffs_delta(baseline, adaptive),
    }
    results.append(result)

adjusted = holm_adjust([r["exact_permutation_p"] for r in results])

for row, q in zip(results, adjusted):
    row["holm_adjusted_exact_p"] = q

csv_path = OUT / "statistical_comparison_20261206.csv"
fields = list(results[0].keys())

with csv_path.open("w", newline="", encoding="utf-8") as f:
    writer = csv.DictWriter(f, fieldnames=fields)
    writer.writeheader()
    writer.writerows(results)

report = [
    "STATISTICAL ANALYSIS — SDN ADAPTIVE LOAD BALANCING V5.4.3",
    "Date: 6 December 2026",
    "Data: 30 main experimental observations across three scenarios.",
    "Groups: Baseline n=5 and Adaptive n=5 per scenario.",
    "",
    "METHODS",
    "1. Descriptive statistics: arithmetic mean and sample SD.",
    "2. Mean difference: Adaptive minus Baseline.",
    "3. Confidence interval: approximate 95% Welch two-sample t interval.",
    "4. Permutation test: exact two-sided permutation of the mean difference.",
    "5. Effect size: Cliff's delta.",
    "6. Multiplicity: Holm adjustment across the nine inferential comparisons.",
    "",
    "RESULTS",
    "Metric | Baseline mean ± SD | Adaptive mean ± SD",
    "Difference [95% Welch CI] | Cliff delta | Exact p | Holm p",
    "-" * 110,
]

for r in results:
    report.append(
        f'{r["scenario"]} — {r["metric"]} ({r["unit"]})'
    )
    report.append(
        f'  Baseline: {r["baseline_mean"]:.6f} ± {r["baseline_sd"]:.6f}; '
        f'Adaptive: {r["adaptive_mean"]:.6f} ± {r["adaptive_sd"]:.6f}'
    )
    report.append(
        f'  Difference: {r["difference"]:.6f}; '
        f'95% CI [{r["ci_low"]:.6f}, {r["ci_high"]:.6f}]'
    )
    report.append(
        f'  Cliff delta: {r["cliffs_delta"]:.4f}; '
        f'exact permutation p={r["exact_permutation_p"]:.8f}; '
        f'Holm-adjusted p={r["holm_adjusted_exact_p"]:.8f}'
    )

report += [
    "",
    "INTERPRETATION",
    "- Negative mean differences mean the Adaptive mean is lower.",
    "- Positive mean differences mean the Adaptive mean is higher.",
    "- Cliff delta below zero means Adaptive values tend to be lower;",
    "  above zero means Adaptive values tend to be higher.",
    "- Cliff delta of -1 or +1 indicates complete separation of the",
    "  observed Adaptive and Baseline values.",
    "- No metric has Holm-adjusted exact p below 0.05 across these",
    "  nine comparisons.",
    "",
    "EXCLUDED FROM INFERENTIAL COMPARISON",
    "- TCP throughput: all five runs in each group are fixed at 20 Mbps",
    "  for the three scenarios; no within-group variation.",
    "- Transfer volume is constant within each scenario and method.",
    "- Link-down injection duration is a procedure marker, not a network",
    "  performance outcome.",
    "- Outage successive RTT variation lacks Baseline observations.",
    "",
    "LIMITATIONS",
    "1. Each group has only five observations.",
    "2. Groups are treated as independent because a matched-pair design",
    "   is not established in the available experiment records.",
    "3. The exact permutation test relies on exchangeability of the",
    "   observations under the null hypothesis.",
    "4. Welch confidence intervals are approximate and sensitive to",
    "   distributional assumptions with n=5.",
    "5. Holm correction controls family-wise error across the nine",
    "   tested metrics.",
    "6. These post-hoc analyses are exploratory, not a pre-registered",
    "   confirmatory statistical analysis.",
    "7. Statistical results do not replace the per-run controller and",
    "   MBB evidence.",
    "",
    "RECOMMENDED REPORTING",
    "Report the observed effect sizes and confidence intervals, show",
    "the Holm-adjusted p-values, and avoid claims of statistical",
    "significance at family-wise alpha=0.05.",
]

txt_path = OUT / "statistical_comparison_summary_20261206.txt"
txt_path.write_text("\n".join(report) + "\n", encoding="utf-8")

with (OUT / "INPUT_SHA256SUMS.txt").open("w", encoding="utf-8") as f:
    for digest, path in sorted(source_hashes):
        f.write(f"{digest}  {path}\n")

print("STATISTICAL ANALYSIS COMPLETE")
print("Metrics analyzed:", len(results))
print("CSV:", csv_path)
print("Summary:", txt_path)
print("\nHOLM-ADJUSTED RESULTS")
for r in results:
    print(
        f'{r["scenario"]:10} | {r["metric"]:42} | '
        f'diff={r["difference"]:+.6f} | '
        f'Cliff={r["cliffs_delta"]:+.2f} | '
        f'p={r["exact_permutation_p"]:.6f} | '
        f'Holm={r["holm_adjusted_exact_p"]:.6f}'
    )
