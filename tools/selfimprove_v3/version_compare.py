"""Frozen v0–v3 comparison on one shared held-out seed set; no learning or queue writes.

    CB_ROOT=$PWD PYTHONPATH=tools .venv/bin/python -B -m selfimprove_v3.version_compare prepare <campaign> [--boards shuttle --source <loop>/versions]
    RECOVERY_V3_PAID=1 CB_ROOT=$PWD PYTHONPATH=tools .venv/bin/python -B -m selfimprove_v3.version_compare run <campaign>
    CB_ROOT=$PWD PYTHONPATH=tools .venv/bin/python -B -m selfimprove_v3.version_compare collect <campaign>

The run command waits for the planned trials (4 versions × 4 events × 30 seeds × boards; 960 for two boards), collects costs, and exports figures. It never
calls stream/auto/label/harvest or changes the active version. Completed trials, including
scored failures and timeouts, are preserved on restart. API services have separate ledgers.
"""
import argparse
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

from . import online, panel

ROOT = Path(online.ROOT).resolve()
SOURCE = ROOT / "results/recovery-v3/loop-llm-20261008T1900/loop/versions"
VERSIONS = ("v0", "v1", "v2", "v3")
CASES = ("fault", "battery", "zone", "all3")
TZ = ZoneInfo("America/Los_Angeles")
DEFAULT_BOARDS = ("tractor", "xwing")
BOARD_LABEL = {"tractor": "Tractor", "xwing": "X-wing mini", "shuttle": "Imperial shuttle mini"}


def now():
    return datetime.datetime.now(TZ).isoformat(timespec="seconds")


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=1, ensure_ascii=False) + "\n")
    temporary.replace(path)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def train_seeds(version):
    seeds = set()
    for entry in version["train"]["files"]:
        path = ROOT / entry["path"]
        if sha(path) != entry["sha256"]:
            raise RuntimeError(f"Training data changed: {path}")
        for line in path.read_text().splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            seed = row.get("meta", {}).get("seed")
            if isinstance(seed, int):
                seeds.add(seed)
            for value in (row.get("state", ""), row.get("obs_path", ""), row.get("plan_path") or ""):
                seeds.update(map(int, re.findall(r"(?:^|[_|])s(\d+)(?=[_/#|.]|$)", value)))
    return sorted(seeds)


def prepare(campaign, seed_start=701, workers=4, boards=DEFAULT_BOARDS, source=SOURCE):
    campaign = Path(campaign).resolve()
    if (campaign / "config.json").exists():
        raise RuntimeError("Campaign already prepared; use run to resume it")
    seeds = list(range(seed_start, seed_start + 30))
    from .stream import lineage
    chain = lineage(Path(source).parent)          # 관문에서 떨어진 버전은 번호만 쓴다 — 이름이 v3 라고 활성 계보의 넷째라는 보장이 없다
    if chain[:len(VERSIONS)] != list(VERSIONS):
        raise RuntimeError(f"Activated lineage {chain} does not start with {list(VERSIONS)}")
    versions = {}
    plans = []
    for number, name in enumerate(VERSIONS):
        source_file = Path(source) / name / "version.json"
        version = json.loads(source_file.read_text())
        assert version["name"] == name
        audit = train_seeds(version)
        overlap = sorted(set(seeds) & set(audit))
        if overlap:
            raise ValueError(f"Evaluation seeds appear in {name}'s training data: {overlap}")
        target = campaign / "versions" / name / "version.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source_file.read_bytes())
        entry = dict(source=str(source_file), path=str(target), sha256=sha(target), port=8180 + number,
                     train_rows=version["train"]["rows"], tools=[t["name"] for t in version["tools"]],
                     training_seeds=audit)
        versions[name] = entry
        env = dict(panel.policy_env(str(target)), RECOVERY_V3_DEFER="llm",
                   DSPY_URL=f"http://127.0.0.1:{entry['port']}")
        states = [s for case in CASES for s in panel.states(
            "vc" + name[1:], case, seeds, list(boards), {name: (env, "POLICY")})]
        states.sort(key=lambda s: (s["seed"], s["model"], s["case"]))
        plans.extend(states)
    keys = {(s["model"], s["case"], s["seed"], Path(s["env"]["RECOVERY_V3_FREEZE"]).parent.name) for s in plans}
    planned = len(VERSIONS) * len(CASES) * len(seeds) * len(boards)
    if len(plans) != planned or len(keys) != planned:
        raise RuntimeError(f"The comparison must contain exactly {planned} distinct trials")
    write(campaign / "plan.json", plans)
    write(campaign / "config.json", dict(schema="frozen-version-comparison/1", created=now(),
          seeds=seeds, cases=list(CASES), boards=list(boards), versions=versions,
          planned=planned, workers_per_version=workers, timeout_s=3600, deadline_hours=72,
          purpose="Shared held-out evaluation of frozen surrogate–LLM v0, v1, v2, v3",
          llm_model="gpt-5.6-sol", learning=False, queue_writes=False,
          seed_audit="No evaluation seed occurs in any of the four snapshots' training rows"))
    write(campaign / "status.json", dict(state="prepared", updated=now(), planned=planned, finished=0))
    print(f"Prepared {campaign}: {planned} trials, shared seeds {seeds[0]}–{seeds[-1]}", flush=True)


def latest_jobs(directory):
    result = {}
    for job in online._jsonl(str(Path(directory) / "jobs.jsonl")):
        if job.get("status") in ("done", "error"):
            result[job["job"]] = job
    return result


def compact_ledger(path):
    """Keep attribution and costs, releasing large observations/code after each ledger line."""
    if not path.exists():
        return []
    rows = []
    with path.open() as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            rows.append(dict(record_id=row.get("record_id"), parent_record_id=row.get("parent_record_id"),
                             raw_lm={k: [dict(cost=c.get("cost"), model=c.get("model")) for c in calls or []]
                                     for k, calls in (row.get("raw_lm") or {}).items()}))
    return rows


def outcome_kind(job):
    if job.get("status") == "done":
        return "complete" if (job.get("result") or {}).get("complete") else "incomplete"
    if job.get("grid"):
        records = online._jsonl(str(ROOT / job["grid"] / "runs.jsonl"))
        if records and (records[-1].get("timeout") or records[-1].get("status") == "timeout"):
            return "timeout"
    return "infrastructure_error"


def collect(campaign):
    import numpy as np
    import pandas as pd
    campaign = Path(campaign).resolve()
    config = json.loads((campaign / "config.json").read_text())
    rows = []
    for version, entry in config["versions"].items():
        ledger = compact_ledger(campaign / "ledgers" / f"{version}.jsonl")
        jobs = {}
        for directory in sorted((campaign / "runs").glob("vc" + version[1:] + "-*")):
            for key, job in latest_jobs(directory).items():
                if key in jobs:
                    raise RuntimeError(f"Duplicate trial across shards: {key}")
                jobs[key] = job
        for job in jobs.values():
            state = job["state"]
            result = job.get("result") or {}
            if state["env"]["RECOVERY_V3_FREEZE_SHA"] != entry["sha256"]:
                raise RuntimeError("A job used a different version snapshot")
            decisions = panel.decisions_of(job) if job.get("grid") else []
            deferred = [d for d in decisions if d["selection"]["defer"] is not None]
            costs = [online.decision_cost(ledger, (d.get("llm") or {}).get("record_id"))[0] for d in deferred]
            cost = np.nan if any(c is None for c in costs) else sum(costs)
            complete = bool(result.get("complete"))
            # An unscored timeout has no observed decision count/cost; do not silently call it free.
            if job.get("status") == "error":
                cost = np.nan
            energy = result.get("energy_J")
            rows.append(dict(version=version, method=f"Surrogate–LLM ({version})", board=
                             next(b for b, (model, _) in panel.BOARDS.items() if model == state["model"]),
                             event=state["case"], seed=state["seed"], complete=complete, status=job["status"],
                             outcome_kind=outcome_kind(job),
                             makespan=result.get("makespan", np.nan) if complete else np.nan,
                             energy_kJ=energy / 1000 if complete and energy is not None else np.nan,
                             raw_makespan=result.get("makespan"), raw_energy_J=result.get("energy_J"),
                             elapsed_s=job.get("elapsed_s"), cost_usd=cost,
                             n_decisions=len(decisions), n_deferred=len(deferred),
                             freeze_sha256=entry["sha256"], grid=job.get("grid"), detail=job.get("detail"),
                             prefire_sha256=(result.get("prefire") or {}).get("sha256")))
    frame = pd.DataFrame(rows)
    if frame.empty:
        return frame
    if frame.duplicated(["version", "board", "event", "seed"]).any():
        raise RuntimeError("Duplicate comparison conditions")
    frame = frame.sort_values(["version", "board", "event", "seed"])
    frame.to_csv(campaign / "runs.csv", index=False)
    summary = frame.groupby(["version", "board", "event"]).agg(
        runs=("seed", "size"), completed=("complete", "sum"),
        mean_makespan=("makespan", "mean"), mean_energy_kJ=("energy_kJ", "mean"),
        mean_cost_usd=("cost_usd", "mean"), measured_cost_runs=("cost_usd", "count"),
        mean_deferred=("n_deferred", "mean"),
        timeouts=("outcome_kind", lambda x: int((x == "timeout").sum())),
        infrastructure_errors=("outcome_kind", lambda x: int((x == "infrastructure_error").sum())))
    summary["success_rate"] = summary.completed / summary.runs
    summary.to_csv(campaign / "summary.csv")
    return frame


def figures(campaign, frame, boards=DEFAULT_BOARDS):
    import numpy as np
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import to_rgba
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch
    colors = dict(zip(VERSIONS, ["#3b82f6", "#ff7849", "#10b981", "#9b6ade"]))
    events = {"battery": "Battery depletion", "fault": "Robot fault", "zone": "Exclusion zone", "all3": "All three"}
    boards = {b: BOARD_LABEL[b] for b in boards}
    metrics = {"makespan": "Makespan (sim. time)", "energy_kJ": "Energy (kJ)"}
    output = Path(campaign) / "figures"
    output.mkdir(exist_ok=True)
    plt.rcParams.update({"font.size": 9, "axes.spines.top": False, "axes.spines.right": False,
                         "axes.axisbelow": True, "pdf.fonttype": 42, "savefig.dpi": 300})
    fig, axes = plt.subplots(2 * len(boards), 4, figsize=(16, 6.3 * len(boards)), sharey=False, squeeze=False)
    for bi, (board, board_label) in enumerate(boards.items()):
        for mi, (metric, metric_label) in enumerate(metrics.items()):
            for ei, (event, event_label) in enumerate(events.items()):
                ax = axes[2 * bi + mi, ei]
                ax.grid(axis="y", color="#e6e5e1", linewidth=0.8)
                ax.set_title(event_label, pad=25)
                for xi, version in enumerate(VERSIONS):
                    cell = frame[(frame.version == version) & (frame.board == board) & (frame.event == event)]
                    values = cell[cell.complete].sort_values("seed")[metric].dropna()
                    ax.text(xi, 1.02, f"{int(cell.complete.sum())}/{len(cell)}", ha="center", va="bottom",
                            fontsize=8, color="#898781", transform=ax.get_xaxis_transform())
                    if len(values):
                        color = colors[version]
                        ax.boxplot(values, positions=[xi], widths=0.5, whis=(0, 100), manage_ticks=False,
                                   patch_artist=True, showfliers=False,
                                   boxprops=dict(facecolor=to_rgba(color, 0.16), edgecolor=color),
                                   medianprops=dict(color=color), whiskerprops=dict(color=color), capprops=dict(color=color))
                        jitter = np.array([np.random.default_rng(int(frame.loc[i, "seed"])).uniform(-0.17, 0.17)
                                           for i in values.index])
                        ax.scatter(xi + jitter, values, s=14, alpha=0.65, color=color, zorder=3)
                        mean = values.mean()
                        ax.scatter(xi, mean, marker="D", s=65, color="#ef4444", edgecolor="white", zorder=5)
                        ax.annotate(f"{mean:.1f}", (xi, mean), xytext=(0, 10 if xi % 2 == 0 else -14),
                                    textcoords="offset points", ha="center", fontsize=7,
                                    bbox=dict(facecolor="white", edgecolor="none", alpha=0.8, pad=0.4))
                    else:
                        ax.text(xi, 0.5, "No completed runs", ha="center", rotation=90,
                                transform=ax.get_xaxis_transform(), fontsize=7, color="#898781")
                ax.set_xticks(range(4), VERSIONS)
                ax.set_xlim(-0.55, 3.55)
                ax.margins(y=0.18)
                if ei == 0:
                    ax.set_ylabel(f"{board_label}\n{metric_label}")
    handles = [Patch(facecolor=to_rgba(colors[v], 0.16), edgecolor=colors[v], label=f"Surrogate–LLM {v}") for v in VERSIONS]
    handles += [Line2D([], [], marker="D", linestyle="none", color="#ef4444", label="Mean")]
    fig.legend(handles=handles, loc="lower center", ncol=5, frameon=False)
    seeds = sorted(frame.seed.unique())
    fig.suptitle("Frozen surrogate–LLM version comparison: v0–v3", x=0.055, ha="left", fontsize=15)
    fig.text(0.055, 0.945, f"Shared held-out seeds {seeds[0]}–{seeds[-1]} · completed runs only · counts = completed / total · linear y-axis per panel")
    fig.tight_layout(rect=(0, 0.05, 1, 0.925), h_pad=2.2)
    for ext in ("png", "pdf"):
        fig.savefig(output / f"version_makespan_energy.{ext}", bbox_inches="tight")
    plt.close(fig)
    for metric, label, filename in [("complete", "Completion rate", "version_success_rate"),
                                    ("cost_usd", "Mean LLM API cost per run (USD)", "version_api_cost"),
                                    ("n_deferred", "Mean deferred decisions per run", "version_deferred")]:
        fig, axes = plt.subplots(1, len(boards), figsize=(6 * len(boards), 4), squeeze=False)
        for ax, (board, board_label) in zip(axes[0], boards.items()):
            for vi, version in enumerate(VERSIONS):
                for ei, event in enumerate(events):
                    values = frame[(frame.board == board) & (frame.event == event) & (frame.version == version)][metric].dropna()
                    x = ei + (vi - 1.5) * 0.2
                    if len(values):
                        ax.bar(x, values.mean(), width=0.18, color=colors[version])
                        if metric == "complete":
                            ax.text(x, values.mean() + 0.025, f"{int(values.sum())}/{len(values)}", ha="center", fontsize=6, rotation=90)
                        elif metric == "cost_usd":
                            total = len(frame[(frame.board == board) & (frame.event == event) & (frame.version == version)])
                            ax.annotate(f"n={len(values)}/{total}", (x, values.mean()), xytext=(0, 3), textcoords="offset points",
                                        ha="center", fontsize=6, rotation=90)
            ax.set_title(board_label)
            ax.set_xticks(range(4), list(events.values()))
            ax.grid(axis="y", color="#e6e5e1")
            if metric == "complete":
                ax.set_ylim(0, 1.22)
            ax.set_ylabel(label)
        fig.legend(handles=handles[:4], loc="lower center", ncol=4, frameon=False)
        fig.tight_layout(rect=(0, 0.1, 1, 1))
        for ext in ("png", "pdf"):
            fig.savefig(output / f"{filename}.{ext}", bbox_inches="tight")
        plt.close(fig)


def stop_tree(pid):
    """Stop campaign.py and Julia too: their independent process groups outlive a supervisor."""
    import psutil
    try:
        root = psutil.Process(pid)
        root.suspend()
        processes = root.children(recursive=True)
        for process in reversed(processes):
            try:
                process.terminate()
            except psutil.NoSuchProcess:
                pass
        root.terminate()
        root.resume()
        _, alive = psutil.wait_procs(processes + [root], timeout=5)
        for process in alive:
            try:
                process.kill()
            except psutil.NoSuchProcess:
                pass
    except psutil.NoSuchProcess:
        pass


def run(campaign):
    campaign = Path(campaign).resolve()
    config = json.loads((campaign / "config.json").read_text())
    lock = (campaign / "run.lock").open("w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    children = []
    services = {}
    def interrupt(signum, _frame):
        raise KeyboardInterrupt(f"Signal {signum}")
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGINT, interrupt)
    try:
        online.gate.paid_guard(config["planned"])
        # Validate all snapshots and all plans before any paid service or worker is started.
        plans = json.loads((campaign / "plan.json").read_text())
        for version, entry in config["versions"].items():
            if sha(entry["path"]) != entry["sha256"]:
                raise RuntimeError(f"Frozen manifest changed: {version}")
            current = online.states("vc" + version[1:], entry["path"], entry["port"],
                                    {e: config["seeds"] for e in config["cases"]}, config["boards"], defer="llm")
            if sorted(current, key=lambda s: s["id"]) != sorted(
                    [s for s in plans if s["family"] == "vc" + version[1:]], key=lambda s: s["id"]):
                raise RuntimeError(f"Saved plan differs from validated snapshot: {version}")
            print(f"Validated {version}: {len(current)} trials, snapshot {entry['sha256'][:12]}", flush=True)
        for version, entry in config["versions"].items():
            probe = socket.socket()
            try:
                probe.bind(("127.0.0.1", entry["port"]))
            finally:
                probe.close()
            services[version] = online.service_start(str(campaign), version, entry["port"], model=config["llm_model"])
            write(campaign / "services.json", services)
        deadline = (datetime.datetime.now(TZ) + datetime.timedelta(hours=config["deadline_hours"])).isoformat()
        for version in VERSIONS:
            states = [s for s in plans if s["family"] == "vc" + version[1:]]
            for shard in range(config["workers_per_version"]):
                directory = campaign / "runs" / f"vc{version[1:]}-{shard}"
                directory.mkdir(parents=True, exist_ok=True)
                completed = latest_jobs(directory)
                remaining = [s for s in states[shard::config["workers_per_version"]] if f"{s['id']}/POLICY" not in completed]
                if not remaining:
                    continue
                cfg = dict(name=directory.name, candidates=["POLICY"], run_timeout_s=config["timeout_s"], states=remaining)
                cp = directory / "config.json"
                write(cp, cfg)
                if not (directory / "manifest.json").exists():
                    write(directory / "manifest.json", dict(created=now(), purpose="frozen version comparison"))
                log = (directory / "supervisor.log").open("a")
                p = subprocess.Popen([sys.executable, panel.SUPERVISOR, "run", str(directory), str(cp), "--deadline", deadline],
                                     cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
                log.close()
                children.append((directory, p))
                write(campaign / "workers.json", [dict(directory=str(d), pid=p.pid) for d, p in children])
        print(f"Launched {len(children)} workers for the frozen {config['planned']}-trial comparison; no supplementary blocks", flush=True)
        last_collection = 0
        while True:
            counts = {v: sum(len(latest_jobs(d)) for d in (campaign / "runs").glob("vc" + v[1:] + "-*")) for v in VERSIONS}
            status = dict(state="running", updated=now(), planned=config["planned"], finished=sum(counts.values()), by_version=counts,
                          active_workers=sum(p.poll() is None for _, p in children), deadline=deadline)
            write(campaign / "status.json", status)
            print(json.dumps(status, ensure_ascii=False), flush=True)
            if time.monotonic() - last_collection > 600:
                collect(campaign)
                last_collection = time.monotonic()
            failed = [(str(d), p.returncode) for d, p in children if p.poll() not in (None, 0)]
            if failed:
                raise RuntimeError(f"Workers stopped before completing their configs: {failed}")
            if all(p.poll() is not None for _, p in children):
                break
            time.sleep(120)
        frame = collect(campaign)
        if len(frame) != config["planned"] or not (frame.groupby(["version", "board", "event"]).size() == 30).all():
            raise RuntimeError(f"Incomplete evaluation; figure export requires all {config['planned']} trial outcomes")
        missing_metrics = frame.complete & (frame.makespan.isna() | frame.energy_kJ.isna())
        if missing_metrics.any():
            raise RuntimeError("Completed trials have missing metrics")
        infrastructure_errors = int((frame.outcome_kind == "infrastructure_error").sum())
        if infrastructure_errors:
            raise RuntimeError(f"{infrastructure_errors} infrastructure failures require repair before performance figure export")
        figures(campaign, frame, config["boards"])
        write(campaign / "status.json", dict(state="complete", updated=now(), planned=config["planned"], finished=len(frame),
              by_version=frame.groupby("version").size().to_dict(),
              timeouts=int((frame.outcome_kind == "timeout").sum()), infrastructure_errors=infrastructure_errors))
        print(f"Complete: {len(frame)} outcomes, runs.csv, summary.csv and PNG/PDF figures exported", flush=True)
    except BaseException as error:
        write(campaign / "status.json", dict(state="stopped", updated=now(), reason=str(error)))
        raise
    finally:
        for _, process in children:
            if process.poll() is None:
                stop_tree(process.pid)
        for service in services.values():
            online.service_stop(service["pid"])
        lock.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "run", "collect"))
    parser.add_argument("campaign")
    parser.add_argument("--seed-start", type=int, default=701)
    parser.add_argument("--workers-per-version", type=int, default=4)
    parser.add_argument("--boards", default=",".join(DEFAULT_BOARDS), help="comma-separated panel.BOARDS keys")
    parser.add_argument("--source", default=str(SOURCE), help="versions/ directory holding v0..v3 (default: the tractor/X-wing loop)")
    args = parser.parse_args()
    if args.workers_per_version < 1:
        parser.error("workers-per-version must be positive")
    if args.command == "prepare":
        boards = args.boards.split(",")
        if unknown := sorted(set(boards) - set(panel.BOARDS)):
            parser.error(f"unknown boards: {unknown}")
        prepare(args.campaign, args.seed_start, args.workers_per_version, boards, args.source)
    elif args.command == "run":
        run(args.campaign)
    else:
        frame = collect(args.campaign)
        print(f"Collected {len(frame)} trial outcomes")


if __name__ == "__main__":
    main()
