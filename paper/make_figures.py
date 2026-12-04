"""Rebuild the paper's tables and result figures from the per-run CSVs.

    python paper/make_figures.py [--methods-csv CSV] [--versions-csv CSV]

Defaults are the CSVs in paper/data/ (the runs reported in the paper). Point the flags at the CSVs written by
experiments/comparison.py collect and selfimprove_v3.version_compare collect to plot your own re-run.
Writes Table I (table1_success_rate.*), Fig. 5 (fig5_four_method_boxplots*), Table II (table2_versions.*)
and Fig. 6 (fig6_version_success_cost.*) into paper/tables/ and paper/figures/.
"""
import argparse, json, math, pathlib

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.patches import Patch
from scipy.stats import binomtest

HERE = pathlib.Path(__file__).resolve().parent
ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("--methods-csv", default=HERE / "data" / "runs_methods_seeds201-230.csv")
ap.add_argument("--versions-csv", default=HERE / "data" / "runs_versions_seeds701-730.csv")
args = ap.parse_args()
OUT, TAB = HERE / "figures", HERE / "tables"
OUT.mkdir(exist_ok=True); TAB.mkdir(exist_ok=True)

METHODS = ["Rule-based", "Surrogate only", "Surrogate–LLM (v0)", "Surrogate–LLM (v1)"]
COLOR = dict(zip(METHODS, ["#2a78d6", "#eb6834", "#eda100", "#e87ba4"]))
EVENTS = {"fault": "Robot failure", "battery": "Battery", "zone": "Zone", "all3": "All three"}
BOARDS = {"tractor.mpd": "Tractor", "30051-1 - X-wing Fighter - Mini.mpd": "X-wing mini"}
BOARD_NAME = {"tractor": "Tractor", "xwing": "X-wing mini"}
METRICS = {"makespan": "Building time (sim. time)", "energy_kJ": "Energy (kJ)"}
VERSIONS = ["v0", "v1", "v2", "v3"]
VERSION_EVENTS = ["zone", "all3"]
EVENT_COLOR = dict(zip(EVENTS, ["#2a78d6", "#eb6834", "#1baf7a", "#eda100"]))
EVENT_MARKER = dict(zip(EVENTS, ["o", "s", "^", "D"]))

runs = pd.read_csv(args.methods_csv)
runs = runs[runs.method.isin(METHODS)]
assert not runs.duplicated(["method", "event", "board", "seed"]).any(), "duplicate (method, event, board, seed) run"
vruns = pd.read_csv(args.versions_csv).assign(board=lambda d: d.board.map(BOARD_NAME))
assert not vruns.duplicated(["version", "board", "event", "seed"]).any(), "duplicate (version, board, event, seed) run"
V_BOARDS = [b for b in BOARDS.values() if b in set(vruns.board)]


def display(x):
    print(x.to_string() if hasattr(x, "to_string") else x)

INK, MUTED, GRID = "#0b0b0b", "#898781", "#e6e5e1"
plt.rcParams.update({"font.size": 9, "axes.edgecolor": MUTED, "axes.labelcolor": INK, "xtick.color": INK, "ytick.color": MUTED,
                     "axes.spines.top": False, "axes.spines.right": False, "axes.linewidth": 0.8, "axes.axisbelow": True,
                     "figure.dpi": 110, "savefig.dpi": 300, "savefig.bbox": "tight", "pdf.fonttype": 42})


def wilson(k, n, z=1.96):
    p = k / n; d = 1 + z * z / n; c = (p + z * z / (2 * n)) / d; h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, min(p, c - h)), min(1.0, max(p, c + h))


def boot_ci(x, n=5000):
    """Bootstrap 95% interval of the mean."""
    x = np.asarray(x, float)
    return np.percentile(np.random.default_rng(0).choice(x, (n, len(x))).mean(1), [2.5, 97.5])





def success_table(methods=METHODS):
    g = runs.groupby(["method", "board", "event"]).complete.agg(["sum", "count"])
    t = g.apply(lambda r: "%d/%d (%.0f%%)" % (r["sum"], r["count"], 100 * r["sum"] / r["count"]), axis=1).unstack(["board", "event"])
    t = t.reindex(index=methods, columns=[(b, e) for b in BOARDS.values() for e in EVENTS]).fillna("n/a").rename(columns=EVENTS, level=1)
    t.index.name = None; t.columns.names = [None, None]
    return t


success_table().to_csv(TAB / "table1_success_rate.csv")
success_table().to_latex(TAB / "table1_success_rate.tex", escape=True, multicolumn_format="c", column_format="l" + "c" * (len(BOARDS) * len(EVENTS)))
display(success_table())


from matplotlib.colors import to_rgba
from matplotlib.lines import Line2D

# data keys -> labels and colours used in Fig. 5
COMPARISON_METHODS = {
    "Rule-based": "Rule-based",
    "Surrogate only": "Surrogate",
    "Surrogate–LLM (v0)": "Surrogate–LLM",
    "Surrogate–LLM (v1)": "Surrogate–LLM with self-improvement loop",
}
COMPARISON_COLORS = dict(zip(COMPARISON_METHODS, ["#3b82f6", "#ff7849", "#10b981", "#9b6ade"]))
COMPARISON_TICKS = ["Rule-based", "Surrogate", "Surrogate–\nLLM", "Surrogate–LLM\n+ SI loop"]
COMPARISON_EVENTS = {
    "battery": "Battery depletion", "fault": "Robot fault",
    "zone": "Exclusion zone", "all3": "All three",
}


def fig_four_method_boxplots(name="fig5_four_method_boxplots", logy=False, boards=None):
    """Fig. 5: distribution over completed runs, with completed/total above each box."""
    boards = list(boards or BOARDS.values())
    metrics = list(METRICS.items())
    fig, axs = plt.subplots(len(boards) * len(metrics), len(COMPARISON_EVENTS),
                            figsize=(16, 6.3 * len(boards)), sharey=False, squeeze=False)
    # a seed gets the same horizontal jitter in every panel
    seeds = sorted(runs.seed.unique())
    jitter = dict(zip(seeds, np.random.default_rng(0).uniform(-0.17, 0.17, len(seeds))))
    summary = []

    for bi, board in enumerate(boards):
        for mi, (metric, label) in enumerate(metrics):
            row_index = bi * len(metrics) + mi
            for ei, (event, event_label) in enumerate(COMPARISON_EVENTS.items()):
                ax = axs[row_index, ei]
                ax.grid(axis="y", color=GRID, linewidth=0.8)
                ax.tick_params(length=0, labelsize=8)
                ax.set_title(event_label, fontsize=10, pad=25)
                if logy:
                    ax.set_yscale("log")

                for xi, (method, display_label) in enumerate(COMPARISON_METHODS.items()):
                    cell = runs[(runs.board == board) & (runs.event == event) & (runs.method == method)]
                    completed = cell[cell.complete].sort_values("seed")
                    plotted = completed[np.isfinite(completed[metric])]
                    values = plotted[metric].to_numpy(dtype=float)
                    color = COMPARISON_COLORS[method]
                    count_label = f"{len(completed)}/{len(cell)}" if len(cell) else "n/a"
                    ax.text(xi, 1.025, count_label, transform=ax.get_xaxis_transform(),
                            ha="center", va="bottom", fontsize=8, color=MUTED)

                    if len(values):
                        if logy and np.any(values <= 0):
                            raise ValueError(f"logy requires positive values: {board}, {event}, {method}, {metric}")
                        ax.boxplot(values, positions=[xi], widths=0.50, whis=(0, 100),
                                   patch_artist=True, showfliers=False, manage_ticks=False,
                                   boxprops=dict(facecolor=to_rgba(color, 0.16), edgecolor=color, linewidth=1.2),
                                   medianprops=dict(color=color, linewidth=1.4),
                                   whiskerprops=dict(color=color, linewidth=1.0),
                                   capprops=dict(color=color, linewidth=1.0))
                        ax.scatter([xi + jitter[s] for s in plotted.seed], values,
                                   s=14, color=color, alpha=0.65, edgecolors="white", linewidths=0.25, zorder=3)
                        mean = values.mean()
                        ax.scatter(xi, mean, marker="D", s=65, color="#ef4444",
                                   edgecolors="white", linewidths=1.2, zorder=5)
                        ax.annotate(f"{mean:.1f}", (xi, mean), xytext=(0, 10 if xi % 2 == 0 else -14),
                                    textcoords="offset points", ha="center", va="center", fontsize=7,
                                    color=INK, bbox=dict(facecolor="white", edgecolor="none", alpha=0.8, pad=0.4),
                                    zorder=6)
                    else:
                        ax.text(xi, 0.5, "No completed runs" if len(cell) else "n/a",
                                transform=ax.get_xaxis_transform(), rotation=90,
                                ha="center", va="center", fontsize=7, color=MUTED)

                    summary.append(dict(board=board, event=event, method=display_label, source_method=method,
                                        metric=metric, total=len(cell), completed=len(completed), plotted=len(values),
                                        mean=values.mean() if len(values) else np.nan,
                                        median=np.median(values) if len(values) else np.nan,
                                        q1=np.percentile(values, 25) if len(values) else np.nan,
                                        q3=np.percentile(values, 75) if len(values) else np.nan,
                                        minimum=values.min() if len(values) else np.nan,
                                        maximum=values.max() if len(values) else np.nan))

                ax.set_xticks(range(len(COMPARISON_METHODS)))
                ax.set_xticklabels(COMPARISON_TICKS, fontsize=8)
                ax.set_xlim(-0.55, len(COMPARISON_METHODS) - 0.45)
                ax.margins(y=0.18)
                if ei == 0:
                    ax.set_ylabel(f"{board}\n{label}", fontsize=10)

    handles = [Patch(facecolor=to_rgba(COMPARISON_COLORS[m], 0.16),
                     edgecolor=COMPARISON_COLORS[m], label=label)
               for m, label in COMPARISON_METHODS.items()]
    fig.legend(handles=handles, loc="lower center", bbox_to_anchor=(0.5, 0.025),
               ncol=4, frameon=False, fontsize=9)
    fig.legend(handles=[Line2D([], [], marker="o", linestyle="none", color=MUTED, markersize=4,
                               label="Completed run"),
                        Line2D([], [], marker="D", linestyle="none", color="#ef4444",
                               markeredgecolor="white", markersize=8, label="Mean (number beside diamond)")],
               loc="lower center", bbox_to_anchor=(0.5, 0.003), ncol=2, frameon=False, fontsize=8)
    scale_label = "log" if logy else "linear"
    seed_label = f"{seeds[0]}–{seeds[-1]}" if seeds else "n/a"
    if len(boards) > 1:
        fig.suptitle("Four-method comparison — building time and energy", x=0.055, ha="left", fontsize=15)
        fig.text(0.055, 0.945,
                 f"Evaluation seeds {seed_label} · completed runs only · counts = completed / total · {scale_label} y-axis per panel",
                 fontsize=10, color=MUTED)
    fig.tight_layout(rect=(0, 0.07 if len(boards) > 1 else 0.12, 1, 0.925 if len(boards) > 1 else 1), h_pad=2.2, w_pad=1.5)
    table = pd.DataFrame(summary)
    table.to_csv(TAB / f"{name}_summary.csv", index=False)
    for ext in ("pdf", "png"):
        fig.savefig(OUT / f"{name}.{ext}")
    plt.close(fig)
    return table


four_method_summary = fig_four_method_boxplots()



def mcnemar_p(ok0, ok1):
    b, c = int((ok0 & ~ok1).sum()), int((~ok0 & ok1).sum())
    return binomtest(min(b, c), b + c, 0.5).pvalue if b + c else 1.0


def version_table():
    out = []
    for (b, e), d in vruns.groupby(["board", "event"]):
        ok = d.pivot(index="seed", columns="version", values="complete")
        common = ok.index[ok.all(axis=1)]  # seeds all four versions completed
        for v in VERSIONS:
            x = d[d.version == v].set_index("seed").sort_index(); k, n = int(x.complete.sum()), len(x)
            cost = x.cost_usd.dropna().values; lo, hi = wilson(k, n); clo, chi = boot_ci(cost)
            r = dict(board=b, event=e, version=v, runs=n, completed=k, success=k / n, ci_lo=lo, ci_hi=hi,
                     p_vs_v0=mcnemar_p(ok["v0"], ok[v]),
                     cost_runs=len(cost), cost_mean=cost.mean(), cost_lo=clo, cost_hi=chi, cost_total=cost.sum(),
                     cost_per_success=cost.sum() / k if k else np.nan,
                     decisions=int(x.n_decisions.sum()), deferred=int(x.n_deferred.sum()),
                     handoff_rate=x.n_deferred.sum() / x.n_decisions.sum(),
                     elapsed_min=x.elapsed_s.mean() / 60, n_common=len(common))
            for m in ("makespan", "energy_kJ"):
                y = x.loc[common, m].values
                r[m], (r[m + "_lo"], r[m + "_hi"]) = (y.mean(), boot_ci(y)) if len(y) else (np.nan, (np.nan, np.nan))
                r[m + "_med"], r[m + "_med_lo"], r[m + "_med_hi"] = np.percentile(y, [50, 25, 75]) if len(y) else (np.nan,) * 3
                r[m + "_all"] = x.loc[x.complete, m].mean()  # all completed runs (unpaired, reference)
            out.append(r)
    t = pd.DataFrame(out).set_index(["board", "event", "version"])
    return t.reindex([(b, e, v) for b in V_BOARDS for e in EVENTS for v in VERSIONS])


vtab = version_table()
cell = lambda b, e, _s=vtab.sort_index(): _s.loc[(b, e)].reindex(VERSIONS)  # (board, event) -> four version rows
vtab.round(4).to_csv(TAB / "table2_versions.csv")

tex = vtab.loc[[(b, e, v) for b in V_BOARDS for e in VERSION_EVENTS for v in VERSIONS]]
tex = pd.concat({"Success": tex.apply(lambda r: "%d/%d" % (r.completed, r.runs), axis=1).unstack("version"),
                 "API cost / run (USD)": tex.cost_mean.map("%.2f".__mod__).unstack("version")}, axis=1)
tex = tex.rename(index=EVENTS, level=1); tex.index.names = [None, None]; tex.columns.names = [None, None]
tex.to_latex(TAB / "table2_versions.tex", escape=True, multicolumn_format="c", column_format="ll" + "c" * 8)
display(tex)
display(vtab[["completed", "runs", "p_vs_v0", "cost_mean", "cost_total", "cost_per_success", "handoff_rate", "n_common", "makespan", "energy_kJ", "elapsed_min"]].round(3))


def save(fig, name):
    fig.tight_layout()
    for ext in ("pdf", "png"):
        fig.savefig(OUT / f"{name}.{ext}")
    plt.close(fig)


def version_axes(ax):
    ax.tick_params(length=0); ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_xticks(range(len(VERSIONS))); ax.set_xticklabels(VERSIONS); ax.set_xlim(-0.4, len(VERSIONS) - 0.6)


def plot_series(ax, x, mid, lo, hi, e, labels=None):
    c = EVENT_COLOR[e]
    ax.errorbar(x, mid, yerr=[mid - lo, hi - mid], fmt="none", ecolor=c, elinewidth=1, capsize=3, zorder=2)
    ax.plot(x, mid, color=c, lw=2, marker=EVENT_MARKER[e], ms=8, mec="white", mew=1.5, zorder=3, label=EVENTS[e])
    for xi, yi, s in zip(x, hi, labels or []):
        ax.annotate(s, (xi, yi), xytext=(0, 3), textcoords="offset points", ha="center", va="bottom", fontsize=7, color=INK)


def fig_version_success_cost(name="fig6_version_success_cost"):
    cells = [(b, e) for b in V_BOARDS for e in VERSION_EVENTS]
    fig, axs = plt.subplots(2, len(cells), figsize=(11, 5.2), sharey="row", squeeze=False)
    x = np.arange(len(VERSIONS))
    for j, (b, e) in enumerate(cells):
        t = cell(b, e)
        axs[0, j].set_title(f"{b} · {EVENTS[e]}", loc="left", fontsize=10, color=INK)
        plot_series(axs[0, j], x, 100 * t.success, 100 * t.ci_lo, 100 * t.ci_hi, e, [f"{k}/{n}" for k, n in zip(t.completed, t.runs)])
        plot_series(axs[1, j], x, t.cost_mean, t.cost_lo, t.cost_hi, e, [f"${v:.2f}" for v in t.cost_mean])
        axs[1, j].set_xlabel("Version")
    for ax in axs.flat:
        version_axes(ax)
    axs[0, 0].set_ylim(0, 112); axs[0, 0].set_ylabel("Success rate (%)")
    axs[1, 0].set_ylim(0, vtab.cost_hi.max() * 1.2); axs[1, 0].set_ylabel("LLM API cost per run (USD)")
    save(fig, name)


fig_version_success_cost()

# Table II as printed in the paper: zone + all-three events, both boards summed
meta = {v: json.loads((HERE / "versions" / v / "version.json").read_text())["train"]["rows"] for v in VERSIONS}
d = vruns[vruns.event.isin(VERSION_EVENTS)].groupby("version")
t2 = pd.DataFrame({"train_rows": pd.Series(meta), "completed": d.complete.sum().astype(int).astype(str) + "/" + d.size().astype(str),
                   "handoffs": d.n_deferred.sum().astype(int).astype(str) + "/" + d.n_decisions.sum().astype(int).astype(str),
                   "api_cost_usd": d.cost_usd.sum().round(2)})
t2.to_csv(TAB / "table2_versions_summary.csv")
display(t2)
