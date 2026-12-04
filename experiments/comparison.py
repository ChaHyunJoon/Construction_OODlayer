"""Comparison experiment (Table I, Fig. 5): four recovery methods on the comparison seeds 201–230.

    python experiments/comparison.py run     [--methods rule,surr,v0,v1] [--boards tractor,xwing]
                                             [--events fault,battery,zone,all3] [--seeds 201-230] [--shards 4] [--out runs/comparison]
    python experiments/comparison.py collect [--out runs/comparison] [--csv runs/comparison/runs_methods.csv]

Methods
  rule  rule-based: fault -> REPLACE, battery -> SWAPBATTERY, zone -> nothing          (no LLM)
  surr  surrogate v0 alone; a handoff executes NO OPERATION                            (no LLM)
  v0    surrogate-LLM v0: handoffs go to the three LLM agents                          (paid)
  v1    surrogate-LLM v1, first output of self-improvement                             (paid)
`v0`/`v1` need OPENAI_API_KEY and RECOVERY_V3_PAID=1. Each run is a fresh simulator process; `run` waits until every
run has finished. `collect` writes one CSV row per run in the format of paper/data/runs_methods_seeds201-230.csv.
"""
import argparse
import datetime
import glob
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("CB_ROOT", ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))
from selfimprove_v3 import online, panel  # noqa: E402

VERSION = os.path.join(ROOT, "results/recovery-v3/loop-llm-20261008T1900/loop/versions/%s/version.json")
LABEL = {"rule": "Rule-based", "surr": "Surrogate only", "v0": "Surrogate–LLM (v0)", "v1": "Surrogate–LLM (v1)"}
FREE_MODE = {"rule": "rule", "surr": "evaluator"}
PORT = {"v0": 8140, "v1": 8141}
BOARD_LABEL = {"tractor.mpd": "Tractor", "30051-1 - X-wing Fighter - Mini.mpd": "X-wing mini"}


def seeds(spec):
    a, _, b = spec.partition("-")
    return list(range(int(a), int(b or a) + 1))


def run(a):
    cases = {e: seeds(a.seeds) for e in a.events.split(",")}
    boards = a.boards.split(",")
    paid = [m for m in a.methods.split(",") if m not in FREE_MODE]
    if paid and not (os.environ.get("OPENAI_API_KEY") and os.environ.get("RECOVERY_V3_PAID") == "1"):
        sys.exit("methods %s call the LLM: set OPENAI_API_KEY and RECOVERY_V3_PAID=1" % ",".join(paid))
    deadline = (datetime.datetime.now().astimezone() + datetime.timedelta(hours=a.hours)).isoformat()
    os.makedirs(a.out, exist_ok=True)
    services = []
    try:
        for m in a.methods.split(","):
            if m in FREE_MODE:
                sts = online.states(m, VERSION % "v0", 0, cases, boards, defer="noop", allow_locked=True)
                for s in sts:
                    s["env"]["RECOVERY_V3_MODE"] = FREE_MODE[m]
            else:
                services.append(online.service_start(a.out, m, PORT[m]))
                sts = online.states(m, VERSION % m, PORT[m], cases, boards, defer="llm", allow_locked=True)
            sts.sort(key=lambda s: (s["seed"], s["model"], s["case"]))
            shards = online.launch(os.path.join(a.out, "runs"), m, sts, min(a.shards, len(sts)), deadline, timeout_s=a.timeout)
            print(m, len(sts), "runs in", len(shards), "shards", flush=True)
            for d, pid in shards:
                if os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) != 0:
                    sys.exit("supervisor failed, see %s" % os.path.join(d, "supervisor.log"))
    finally:
        for s in services:
            online.service_stop(s["pid"])


def collect(a):
    import csv
    rows = []
    for m, label in LABEL.items():
        dirs = sorted(glob.glob(os.path.join(a.out, "runs", m + "-*")))
        if not dirs:
            continue
        ledger = online._jsonl(online.ledger_path(a.out, m))
        for _, job in sorted(online.all_jobs(dirs).items()):
            s, r = job["state"], job["result"]
            cost = ""
            if m not in FREE_MODE:
                total, unknown = 0.0, False
                for rec in panel.decisions_of(job):
                    if rec["selection"]["defer"] is not None:
                        c = online.decision_cost(ledger, (rec.get("llm") or {}).get("record_id"))[0]
                        unknown, total = unknown or c is None, total + (c or 0.0)
                cost = "" if unknown else total
            ok = bool(r.get("complete"))
            rows.append(dict(method=label, event=s["case"], board=BOARD_LABEL[s["model"]], seed=s["seed"], complete=ok, cost_usd=cost,
                             source=m, makespan=r.get("makespan") if ok else "",
                             energy_kJ=r["energy_J"] / 1e3 if ok and r.get("energy_J") is not None else ""))
    with open(a.csv, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["method", "event", "board", "seed", "complete", "cost_usd", "source", "makespan", "energy_kJ"],
                           lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    print(len(rows), "runs ->", a.csv)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cmd", choices=["run", "collect"])
    p.add_argument("--methods", default="rule,surr,v0,v1")
    p.add_argument("--boards", default="tractor,xwing")
    p.add_argument("--events", default="fault,battery,zone,all3")
    p.add_argument("--seeds", default="201-230")
    p.add_argument("--shards", type=int, default=4, help="parallel simulator processes per method (~3-5 GB RAM each)")
    p.add_argument("--timeout", type=int, default=3600, help="wall-clock limit per run in seconds; a run over it counts as incomplete")
    p.add_argument("--hours", type=float, default=48, help="stop launching new runs after this many hours")
    p.add_argument("--out", default=os.path.join(ROOT, "runs", "comparison"))
    p.add_argument("--csv")
    a = p.parse_args()
    a.out = os.path.abspath(a.out)
    a.csv = a.csv or os.path.join(a.out, "runs_methods.csv")
    run(a) if a.cmd == "run" else collect(a)


if __name__ == "__main__":
    main()
