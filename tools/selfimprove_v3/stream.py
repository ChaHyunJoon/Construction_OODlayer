"""배포 흐름 — 버전이 새 시드 블록에 배포되고, 넘긴 결정은 하나의 큐에 계속 누적되며, 문턱이 차면 그 큐에서 다음 버전을 만든다.

    RECOVERY_V3_PAID=1 CB_ROOT=$PWD PYTHONPATH=tools .venv/bin/python -B -m selfimprove_v3.stream <run-dir> init|step|run|report

  init     <run-dir>/stream/{config.json,state.json} 을 쓴다(블록 시드·경험 문턱·비용 상한). 이미 있으면 거절한다
           보드는 고리 config(<run-dir>/loop/config.json)의 것을 쓴다 — 셔틀만의 흐름은 `loop <run-dir> init --boards shuttle` 로 만든 고리 위에서
  step     한 걸음만 하고 무엇을 했는지 찍는다
  run      끝까지 민다(tmux 에서). 기다릴 때는 120초마다 다시 본다
  report   블록별 표(method 별 완주, 판당 LLM 비용, 판당 넘김, 버전, 문턱)

블록 k 앞에서 한 번 개선한다:  경로 A = 기존 자동 운전(`auto.run` — 같은 해법의 경험이 차면 LLM 이 틀로 일반화)
                               경로 B = 라벨 재적합(`label` — 범위 밖 경험이 차면 무료 라벨 판으로 학습 행을 더한다)
그 뒤 블록 k 의 시드에 세 method 를 띄운다:  rule  rule-based(v0 파일·`RECOVERY_V3_MODE=rule`, 무료)
                                             surr  surrogate only(v0, 넘김 자리에서 아무것도 안 함, 무료)
                                             llm   surrogate–LLM(현재 버전, 넘김 = LLM 레인, 유료)
끝나면 llm 판을 큐로 수확하고 블록 요약을 쓴다. 새 버전이 기존 종류(fault·battery)에서 surrogate only 보다 못하면 직전 버전으로 되돌린다.
걸음은 전부 파일에서 다시 읽은 사실로 정한다 — 죽었다 다시 띄워도 이어 간다.
"""
import collections, json, os, sys, time
from . import auto, cycle, gate, label, online, panel, queue

CASES = ("fault", "battery", "zone", "all3"); KNOWN = ("fault", "battery")
ARMS = (("rule", "rule", "noop"), ("surr", "evaluator", "noop"), ("llm", "evaluator", "llm"))      # (이름, 고르는 자리, 넘김)
DEFAULT = dict(blocks=[list(range(a, a + 30)) for a in (231, 261, 501, 531)], m_label=8, cap_usd=500.0, first_block_estimate_usd=25.0,
               shards=dict(rule=8, surr=8, llm=12, label=16))
STOPS = ("done", "stop_budget", "stop_unpaid")
sdir = lambda R: os.path.join(R, "stream")
_load, _dump = cycle._load, cycle._dump
_open_label = lambda D: next((b for b in label.batches(D) if b["state"] in ("OPEN", "LABELLED", "VERSION_BUILT")), None)


# ---- 순수 판단 -------------------------------------------------------------------------------------------------
def next_step(f):
    lo = f["label_open"]
    if lo is not None:
        if lo["state"] == "OPEN":
            return "label_launch" if not f["label_launched"] else "label_rows" if f["label_finished"] else "wait"
        return {"LABELLED": "label_refit", "VERSION_BUILT": "label_gate"}[lo["state"]]
    if f["block_launched"]:
        return "block_summary" if f["block_finished"] else "wait"
    if f.get("stop_after") and f["lineage"] >= f["stop_after"]:      # 목표 계보 길이에 닿으면 다음 블록을 안 띄운다(셔틀: v0→v3 = 4)
        return "done"
    if f["block"] > f["n_blocks"]:
        return "done"
    if f["improve_pending"]:
        return "improve"
    if f["spent"] + f["block_estimate"] > f["cap"]:
        return "stop_budget"
    return "block_launch" if f["paid"] else "stop_unpaid"


def tally(recs):
    """판 기록 → "사건|보드" 별 {n, complete, llm_cost_usd, cost_unmeasured, n_deferred}."""
    out = {}
    for r in recs.values():
        t = out.setdefault(r["instance"].rsplit("|", 1)[0], dict(n=0, complete=0, llm_cost_usd=0.0, cost_unmeasured=0, n_deferred=0))
        t["n"] += 1; t["complete"] += bool(r["complete"]); t["n_deferred"] += r.get("n_deferred") or 0
        if r.get("llm_cost_usd") is None:
            t["cost_unmeasured"] += 1
        else:
            t["llm_cost_usd"] += r["llm_cost_usd"]
    return out


def short_arms(counts, planned):
    return {a: n for a, n in counts.items() if n != planned}


def known_regressions(surr, llm):
    return sorted(i for i, r in surr.items() if r["case"] in KNOWN and r["complete"] and i in llm and not llm[i]["complete"])


def lineage(D):
    """활성화된 버전의 계보. 되돌린 버전은 빠진다 — 관문에서 떨어진 버전은 번호만 쓰고 여기 안 들어온다."""
    chain = []
    for e in map(json.loads, open(os.path.join(D, "versions", "index.jsonl"))):
        if e["event"] == "activate":
            chain.append(e["version"])
        elif e["event"] == "rollback":
            chain.pop(); assert chain[-1] == e["version"], e
    return chain


# ---- 사실 읽기와 행동 ------------------------------------------------------------------------------------------
def facts(R):
    D = os.path.join(R, "loop"); S = sdir(R); c = _load(os.path.join(S, "config.json")); st = _load(os.path.join(S, "state.json")); k = st["block"]
    lo = _open_label(D); names = ["b%d_%s" % (k, a) for a, _, _ in ARMS]
    costs = [_load(os.path.join(S, "block_%d.json" % i))["llm_cost_usd"] for i in range(1, k)]
    return dict(label_open=lo, label_launched=bool(lo and auto._dirs(R, "lab%d" % lo["n"])), label_finished=bool(lo and auto._finished(R, "lab%d" % lo["n"])),
                block=k, n_blocks=len(c["blocks"]), block_launched=all(auto._dirs(R, n) for n in names),
                block_finished=all(auto._finished(R, n) for n in names), improve_pending=st["improved"] < k,
                lineage=len(lineage(D)), stop_after=c.get("stop_after_versions"), spent=sum(costs), block_estimate=max(costs) if costs else c["first_block_estimate_usd"], cap=c["cap_usd"],
                paid=os.environ.get(gate.PAID_ENV) == "1")


def act(R, step):
    D = os.path.join(R, "loop"); S = sdir(R); c = _load(os.path.join(S, "config.json")); sp = os.path.join(S, "state.json"); st = _load(sp)
    k = st["block"]; runs = os.path.join(R, "runs"); lo = _open_label(D)
    if step == "improve":
        a = auto.run(R)                                            # 경로 A: 열린 회전을 끝까지(없으면 발동을 본다)
        if a.get("action") == "stop_unpaid":                       # 유료 걸음 앞에 선 회전을 두고 경로 B 가 버전을 만들면 계보가 갈린다
            raise SystemExit("path A stopped at a paid step without %s=1 — nothing else was done" % gate.PAID_ENV)
        b = label.open_batch(D, c["m_label"])                      # 경로 B: 범위 밖 경험이 찼으면 라벨 묶음을 연다
        st["improved"] = k; _dump(sp, st)
        return dict(auto=a, label_batch=b and b["id"], eligible_left=len(label.eligible(queue.read(D), label.used(D))))
    if step == "label_launch":
        sts = label.states(D, "lab%d" % lo["n"], label.members(D, lo))
        return dict(runs=len(sts), shards=len(panel.launch(runs, "lab%d" % lo["n"], sts, min(c["shards"]["label"], len(sts)), auto._deadline(), timeout_s=1800)))
    if step in ("label_rows", "label_refit", "label_gate"):
        b = (label.finish(D, lo["n"], auto._dirs(R, "lab%d" % lo["n"]), c["m_label"]) if step == "label_rows" else
             label.refit(D, lo["n"]) if step == "label_refit" else label.gate(D, lo["n"]))
        return {x: b.get(x) for x in ("id", "state", "n_states", "n_rows", "skipped", "states_whose_arms_disagree", "version", "thresholds", "verdict")}
    seeds = c["blocks"][k - 1]; boards = cycle.boards(D); planned = len(seeds) * len(CASES) * len(boards)
    if step == "block_launch":
        cur = st.setdefault("versions", {}).setdefault(str(k), cycle.current(D)); _dump(sp, st); out = {}     # 띄우기 전에 적는다(도중에 죽어도 요약이 버전을 안다)
        for a, mode, defer in ARMS:
            name = "b%d_%s" % (k, a)
            if auto._dirs(R, name):                                # 죽었다 다시 온 경우: 이미 뜬 method 는 건너뛴다
                continue
            v = cur if a == "llm" else "v0"
            sts = online.states("b%d%s" % (k, a), cycle.vpath(D, v), auto.service_for(R, v) if defer == "llm" else None,
                                {x: seeds for x in CASES}, boards, defer)
            if mode != "evaluator":
                for s in sts:
                    s["env"]["RECOVERY_V3_MODE"] = mode
            sts.sort(key=lambda s: (s["seed"], s["model"], s["case"]))          # 묶음마다 사건·보드가 섞이게
            out[a] = len(online.launch(runs, name, sts, c["shards"][a], auto._deadline(), timeout_s=1800))
        return dict(block=k, version=cur, shards=out)
    if step == "block_summary":
        v = st["versions"][str(k)]; dirs = {a: auto._dirs(R, "b%d_%s" % (k, a)) for a, _, _ in ARMS}
        short = short_arms({a: len(online.all_jobs(d)) for a, d in dirs.items()}, planned)
        if short:
            raise SystemExit("block %d is partial (planned %d runs per method, got %s) — see runs/b%d_*/supervisor.log; nothing was summarized or harvested"
                             % (k, planned, short, k))
        recs = {a: {panel.instance(j["state"]): panel.gate_record(j) for j in online.all_jobs(dirs[a]).values()} for a in ("rule", "surr")}
        recs["llm"] = online.harvest(D, dirs["llm"], online.ledger_path(D, v))["runs"]       # 넘긴 결정이 큐에 들어간다
        os.makedirs(os.path.join(R, "online"), exist_ok=True); _dump(os.path.join(R, "online", "b%d_llm.json" % k), recs["llm"])
        reg = known_regressions(recs["surr"], recs["llm"]); prev = st["versions"].get(str(k - 1)); rolled = None
        if reg and prev != v and cycle.current(D) == v:            # 이 블록에서 처음 배포된 버전이 기존 종류를 망쳤다 → 되돌린다
            rolled = cycle.rollback(D)
        vj = _load(cycle.vpath(D, v))
        b = dict(block=k, seeds=seeds, version=v, train_rows=vj["train"]["rows"], tools=[t["name"] for t in vj["tools"]],
                 thresholds={x: t["threshold"] for x, t in vj["handoff_thresholds"].items()},
                 methods={a: tally(r) for a, r in recs.items()},
                 llm_cost_usd=sum(r["llm_cost_usd"] or 0.0 for r in recs["llm"].values()),
                 llm_cost_unmeasured=sum(r["llm_cost_usd"] is None for r in recs["llm"].values()),
                 deferred=dict(collections.Counter(q["defer_reason"] for q in queue.read(D) if q["source"].startswith("b%d_llm-" % k))),
                 known_kind_regressions=reg, rolled_back_to=rolled, at=cycle.now())
        _dump(os.path.join(S, "block_%d.json" % k), b); st["block"] = k + 1; _dump(sp, st)
        return {x: b[x] for x in ("block", "version", "llm_cost_usd", "deferred", "known_kind_regressions", "rolled_back_to")}
    raise ValueError(step)


def tick(R):
    s = next_step(facts(R))
    return dict(step=s) if s == "wait" or s in STOPS else dict(step=s, result=act(R, s))


def run(R, once=False, poll_s=120):
    while True:
        t = tick(R)
        print(json.dumps(dict(t, at=cycle.now()), ensure_ascii=False, default=str)[:3000]); sys.stdout.flush()
        if once or t["step"] in STOPS:
            return t
        if t["step"] == "wait":
            time.sleep(poll_s)


def init(R):
    D = os.path.join(R, "loop"); S = sdir(R)
    if os.path.exists(os.path.join(S, "state.json")):
        raise SystemExit("stream already initialized at %s" % S)
    bad = sorted({s for b in DEFAULT["blocks"] for s in b} & panel.LOCKED)
    if bad:
        raise SystemExit("locked evaluation seeds in the blocks: %s" % bad)
    os.makedirs(S, exist_ok=True)
    _dump(os.path.join(S, "config.json"), DEFAULT)
    _dump(os.path.join(S, "state.json"), dict(block=1, improved=0, versions={"0": cycle.current(D)}))
    print("initialized", S, "current =", cycle.current(D), "blocks =", [(b[0], b[-1]) for b in DEFAULT["blocks"]], "boards =", cycle.boards(D))


def report(R):
    S = sdir(R); k = 1
    tot = lambda m, pred=lambda g: True: "%d/%d" % tuple(sum(t[x] for g, t in m.items() if pred(g)) for x in ("complete", "n"))
    all3 = lambda g: g.startswith("all3|")
    print("| block | seeds | version | train rows | range threshold | rule-based | surrogate only | surrogate–LLM | all3: rule / surr / LLM | LLM $/run | deferred/run | deferred by reason |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|")
    while os.path.exists(os.path.join(S, "block_%d.json" % k)):
        b = _load(os.path.join(S, "block_%d.json" % k)); m = b["methods"]; n = sum(t["n"] for t in m["llm"].values())
        print("| %d | %d–%d | %s%s | %d | %.2f | %s | %s | %s | %s / %s / %s | %.3f | %.2f | %s |" % (
            k, b["seeds"][0], b["seeds"][-1], b["version"], " (rolled back → %s)" % b["rolled_back_to"] if b["rolled_back_to"] else "",
            b["train_rows"], b["thresholds"]["out_of_range"], tot(m["rule"]), tot(m["surr"]), tot(m["llm"]),
            tot(m["rule"], all3), tot(m["surr"], all3), tot(m["llm"], all3), b["llm_cost_usd"] / n,
            sum(t["n_deferred"] for t in m["llm"].values()) / n, b["deferred"]))
        k += 1
    for lb in label.batches(os.path.join(R, "loop")):
        print("label", lb["id"], lb["state"], {x: lb.get(x) for x in ("n_states", "n_rows", "skipped", "version", "parent", "thresholds", "verdict")})


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[2] not in ("init", "step", "run", "report"):
        raise SystemExit(__doc__)
    R = os.path.abspath(sys.argv[1])
    {"init": init, "report": report, "step": lambda R: run(R, once=True), "run": run}[sys.argv[2]](R)
