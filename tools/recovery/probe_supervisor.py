"""P0-probe supervisor (plan 2026-10-05-adaptive-surrogate-rebuild §7, §11).

One decision state = (board, event, fire step, knob overrides). Each candidate runs in a NEW process from the
same initial conditions with the production engine (render_demo.jl via campaign.py, canonical lane,
`DEMO_FORCE_MACRO=<candidate>`): the steps before the event are re-run, not restored from a checkpoint.
Sequential, one worker. No service, no LLM call: DSPY_URL is removed from the inherited environment. A state can opt in
through its own env (`RECOVERY_V3_DEFER=llm` + `DSPY_URL`, built by `selfimprove_v3.online.states` behind the paid guard).

    .venv/bin/python tools/recovery/probe_supervisor.py run <run-dir> <config.json> --deadline <ISO time>
    .venv/bin/python tools/recovery/probe_supervisor.py status <run-dir>

Stops (does not start the next job) when: the source fingerprint differs from the run's manifest, or the
estimated upper bound of the next job does not fit before the deadline. A finished job is never re-run.
"""
import datetime, hashlib, json, os, re, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools", "monitor", "grid"))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "src", "decision", "core"))
import campaign  # noqa: E402
import objective  # noqa: E402
from selfimprove import harvest  # noqa: E402

CAMPAIGN = os.path.join(ROOT, "tools", "monitor", "grid", "campaign.py")
THREADS = {"JULIA_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}
LANE = "canonical"
FIRST_JOB_BOUND_S = 600        # used until a job of this run has been timed
REPORT_RESERVE_S = 1500        # kept free before the deadline for analysis and the two reports


def now():
    return datetime.datetime.now().astimezone()


def write_atomic(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, ensure_ascii=False, sort_keys=True)
    os.replace(tmp, path)


def jsonl(path):
    return [json.loads(l) for l in open(path, encoding="utf-8") if l.strip()] if os.path.exists(path) else []


def fingerprint():
    return {"code_rev": campaign.head_rev(ROOT), "code_dirty_digest": campaign.tree_digest(ROOT)}


def job_id(state, arm):
    return "%s/%s" % (state["id"], arm)


def plan(cfg):
    return [(s, a) for s in cfg["states"] for a in s.get("candidates", cfg.get("candidates"))]


def prefire_digest(stream, fire_step):
    """Hash of every stream frame recorded before the event step (robots, closed count, sim time).
    Frames are 50 steps apart, so this is a coarse trace check, not a full world digest."""
    h, n = hashlib.sha256(), 0
    for line in open(stream, encoding="utf-8"):
        f = json.loads(line)
        if f["t"] >= fire_step:
            break
        h.update(json.dumps([f["t"], f["n_closed"], f["sim_t"], f["robots"], f["assemblies"]],
                            sort_keys=True).encode())
        n += 1
    return {"frames": n, "sha256": h.hexdigest()[:16]}


def facts(grid, state):
    """Terminal result and decision-time record of one finished run. None if the run printed no score."""
    key = campaign.run_key(LANE, state["case"], state["seed"])
    r = harvest.collect_run(grid, key)
    if r is None:
        return None
    txt = open(os.path.join(grid, "log", key + ".log"), encoding="utf-8", errors="replace").read()
    fired = re.search(r"\[ood\] (\w+) fired at step≈(\d+) closed=(\d+)", txt)
    dec = (r.get("decisions_raw") or [None])[0] or {}
    rt = (dec.get("input") or {}).get("router") or {}
    job = next(j for j in jsonl(os.path.join(grid, "jobs.jsonl")) if j["run_key"] == key)
    out = {
        "complete": bool(r["complete"]), "closed": r["closed"], "n_total": r["n_total"],
        "makespan": r.get("sim_seconds"), "energy_J": r.get("total_energy_J"), "fail_mode": r.get("fail_mode"),
        "rc": r.get("rc"), "inv": r.get("inv"),
        "libarm": [{k: x.get(k) for k in ("impl", "verdict", "n_applied", "partial", "steps", "world_diff",
                                          "closed_at", "sim_t")} for x in r.get("libarm") or []],
        "fired": None if not fired else {"kind": fired.group(1), "step": int(fired.group(2)),
                                         "closed": int(fired.group(3))},
        "n_decisions": len(r.get("decisions_raw") or []),
        "decision": {"chosen": dec.get("chosen"), "verdict": dec.get("verdict"), "target": (dec.get("input") or {}).get("target"),
                     "valid_menu": rt.get("valid_menu"), "ood_features": rt.get("ood_features"),
                     "descriptors": rt.get("descriptors"), "energy_so_far_J": rt.get("energy_so_far_J")},
        "stream": os.path.relpath(job["stream"], ROOT),
    }
    if None not in (out["makespan"], out["energy_J"], out["n_total"]):
        out["J"] = objective.J(complete=out["complete"], closed=out["closed"], total=out["n_total"],
                               makespan=out["makespan"], energy_J=out["energy_J"])
    if fired and os.path.exists(job["stream"]):
        out["prefire"] = prefire_digest(job["stream"], int(fired.group(2)))
    return out


def run_job(run_dir, state, arm, timeout_s):
    grid = os.path.join(run_dir, "branches", state["id"], arm)
    env = dict(os.environ, **THREADS)
    env.pop("DSPY_URL", None)
    for k in [k for k in env if k.startswith(("DEMO_", "DS_", "SELFIMPROVE_"))]:
        env.pop(k)                                   # nothing inherited from the shell decides a branch
    env.update({k: str(v) for k, v in state.get("env", {}).items()})
    env.update(RUN_TIMEOUT=str(timeout_s))
    if arm != "POLICY":                          # POLICY = 행동을 강제하지 않는다(상태의 env 가 켠 정책이 고른다)
        env.update(DEMO_FORCE_MACRO=arm)
    cid = "rv3-%s-%s-%s" % (os.path.basename(run_dir.rstrip("/")), state["id"], arm)
    a = subprocess.run([sys.executable, CAMPAIGN, "init", grid, "--model", state["model"], "--lanes", LANE,
                        "--cases", state["case"], "--seeds", str(state["seed"]), "--campaign-id", cid],
                       env=env, cwd=ROOT, capture_output=True, text=True)
    if a.returncode != 0:
        return {"status": "error", "detail": "init rc=%s %s" % (a.returncode, (a.stderr or a.stdout)[-400:])}
    st = time.time()
    b = subprocess.run([sys.executable, CAMPAIGN, "run-one", grid, LANE, state["case"], str(state["seed"])],
                       env=env, cwd=ROOT, capture_output=True, text=True)
    rec = {"elapsed_s": round(time.time() - st, 1), "run_one_rc": b.returncode, "grid": os.path.relpath(grid, ROOT)}
    f = facts(grid, state)
    if f is None:
        # no score line: an infrastructure error, not a simulator failure — it gets no label
        return dict(rec, status="error", detail="no [score] line (run-one rc=%s) %s" % (b.returncode, b.stdout[-300:]))
    return dict(rec, status="done", result=f)


def cmd_run(run_dir, cfg_path, deadline):
    run_dir = os.path.abspath(run_dir)
    cfg = json.load(open(cfg_path, encoding="utf-8"))
    deadline = datetime.datetime.fromisoformat(deadline)
    mpath, jpath = os.path.join(run_dir, "manifest.json"), os.path.join(run_dir, "jobs.jsonl")
    man = json.load(open(mpath, encoding="utf-8"))
    man.setdefault("fingerprint", fingerprint())
    man.setdefault("threads", THREADS)
    man.setdefault("objective_hash", objective.objective_hash())
    man.setdefault("configs", [])
    cfg_sha = hashlib.sha256(open(cfg_path, "rb").read()).hexdigest()[:16]
    if not any(c["sha256"] == cfg_sha for c in man["configs"]):
        man["configs"].append({"path": os.path.relpath(os.path.abspath(cfg_path), ROOT), "sha256": cfg_sha,
                               "name": cfg.get("name")})
    write_atomic(mpath, man)
    done = {j["job"] for j in jsonl(jpath) if j["status"] == "done"}
    todo = [(s, a) for s, a in plan(cfg) if job_id(s, a) not in done]
    stop = "config_finished"
    for i, (state, arm) in enumerate(todo):
        el = [j["elapsed_s"] for j in jsonl(jpath) if j.get("elapsed_s")]
        bound = max(FIRST_JOB_BOUND_S, 1.3 * max(el)) if el else FIRST_JOB_BOUND_S
        left = (deadline - now()).total_seconds() - REPORT_RESERVE_S
        prog = {"stage": "P0-probe", "config": cfg.get("name"), "updated": now().isoformat(),
                "deadline": deadline.isoformat(), "seconds_left_for_jobs": round(left),
                "next_job_bound_s": round(bound), "jobs_done": len(jsonl(jpath)),
                "jobs_left_in_config": len(todo) - i, "next_job": job_id(state, arm), "state": "running"}
        if fingerprint() != man["fingerprint"]:
            stop = "source_drift"
            break
        if bound > left:
            stop = "budget_exhausted"
            break
        write_atomic(os.path.join(run_dir, "progress.json"), prog)
        rec = {"job": job_id(state, arm), "state": state, "arm": arm, "config": cfg.get("name"),
               "started": now().isoformat()}
        rec.update(run_job(run_dir, state, arm, int(cfg.get("run_timeout_s", 1500))))
        rec["finished"] = now().isoformat()
        campaign._append(jpath, rec)
        r = rec.get("result") or {}
        print("[job] %s %s %ss complete=%s closed=%s J=%s" % (rec["job"], rec["status"], rec.get("elapsed_s"),
                                                            r.get("complete"), r.get("closed"), r.get("J")), flush=True)
    prog = {"stage": "P0-probe", "config": cfg.get("name"), "updated": now().isoformat(),
            "deadline": deadline.isoformat(), "jobs_done": len(jsonl(jpath)), "state": "stopped", "stop_reason": stop,
            "fingerprint_now": fingerprint()}
    write_atomic(os.path.join(run_dir, "progress.json"), prog)
    print("[stop] %s" % stop, flush=True)
    return {"config_finished": 0, "budget_exhausted": 4, "source_drift": 5}[stop]


def cmd_status(run_dir):
    print(open(os.path.join(run_dir, "progress.json"), encoding="utf-8").read())
    for j in jsonl(os.path.join(run_dir, "jobs.jsonl")):
        r = j.get("result") or {}
        print(j["job"], j["status"], j.get("elapsed_s"), r.get("complete"), r.get("closed"), r.get("J"))
    return 0


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["run"] and len(a) == 5 and a[3] == "--deadline":
        sys.exit(cmd_run(a[1], a[2], a[4]))
    if a[:1] == ["status"] and len(a) == 2:
        sys.exit(cmd_status(a[1]))
    print(__doc__)
    sys.exit(2)
