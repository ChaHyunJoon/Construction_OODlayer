"""자동 운전: 열린 회전을 한 단계씩 끝까지 민다. 열린 회전이 없으면 발동을 본다.

    python -m selfimprove_v3.loop <run-dir> auto [--once]

  한 걸음(`tick`) = 사실을 읽고(`facts`) → 다음 행동을 정하고(`next_action`, 순수 함수) → 그 행동 하나를 한다(`act`).
  시뮬레이션은 기다리지 않는다: 띄운 판은 `runs/<이름>-*` 폴더로, 끝남은 감독 기록의 `[stop]` 으로 본다.
  유료 행동(틀 생성, 배포 관문의 판)은 `RECOVERY_V3_PAID=1` 일 때만 한다. 아니면 그 자리에서 멈추고 그렇게 말한다.

  이미 푸는 경험 거르기(발동 직후): 묶음의 출처 상태를 **현재 버전 정책으로 무료 판**에 돌린다(넘김 = 아무것도 안 함).
  넘기지 않고 완주한 행은 "현재 버전이 이미 푼다" — 회전의 `covered` 에 적히고 다시 발동하지 않는다. 남은 행이 m 건 미만이면 회전은 `COVERED` 로 끝난다.
  갱신 심사: 후보의 서명이 현재 버전의 틀과 같으면 심사 패널에 기존 틀 팔이 더해지고(`cycle.panel_states`), `update_better` 를 통과해야 승인된다.
  서비스는 버전마다 하나다: 포트 = PORT_BASE + 버전 번호, 원장 = `ledgers/<버전>.jsonl`.
"""
import datetime, glob, json, os, statistics, sys, time
from . import cycle, gate, online, panel, queue

PORT_BASE = 8120
SHARDS = dict(cover=6, replay=6, panel=8, gate=7)
GATE_CASES = {"zone": list(range(301, 311)), "battery": [301, 302], "fault": [301, 302]}     # 평가 규약의 개발 풀(반복해서 봐도 된다)
port_of = lambda v: PORT_BASE + int(v[1:])


# ---- 순수 판단 -------------------------------------------------------------------------------------------------
def next_action(cy, f):
    """회전의 상태와 사실 → 다음 행동 이름 | "wait" | "stop_unpaid" | None(끝난 회전)."""
    c, s = cy["id"], cy["state"]
    step = lambda name, launch, judge: launch if name not in f["launched"] else judge if name in f["finished"] else "wait"
    if s == "QUEUED" and f["needs_cover"] and not any(h.get("coverage") for h in cy.get("history", [])):
        return step("cover_" + c, "launch_cover", "judge_cover")
    if s in ("QUEUED", "AWAITING_GENERATION"):
        return "generate" if f["paid"] else "stop_unpaid"
    if s == "GENERATED":
        return step("replay_" + c, "launch_replay", "judge_replay")
    if s == "REPLAY_OK":
        return step("panel_" + c, "launch_panel", "judge_panel")
    if s == "APPROVED":
        return "register"
    if s == "REGISTERED":
        return "refit"
    if s == "VERSION_BUILT":
        names = {"gp_" + c, "gn_" + c}
        if not names <= f["launched"]:
            return "launch_gate" if f["paid"] else "stop_unpaid"
        return "gate" if names <= f["finished"] else "wait"
    return None


def cover_verdict(fresh, outcome, m):
    """fresh: 묶음의 안 쓰인 행들. outcome[q] = {deferred, complete} (현재 버전 무료 판). -> 이미 푸는 행, 남은 행, 회전이 계속 가는가."""
    covered = [q for q in fresh if q in outcome and not outcome[q]["deferred"] and outcome[q]["complete"]]
    left = [q for q in fresh if q not in covered]
    return dict(covered=covered, left=left, proceed=len(left) >= m)


def update_better(new, inc):
    """갱신 심사(설계 §6.1): 새 틀이 기존 틀보다 완주가 많거나, 같으면서 둘 다 완주한 판의 J 중앙값이 낮다."""
    ks = sorted(set(new) & set(inc))
    cn, ci = sum(bool(new[k]["complete"]) for k in ks), sum(bool(inc[k]["complete"]) for k in ks)
    both = [k for k in ks if new[k]["complete"] and inc[k]["complete"]]
    jn, ji = (statistics.median(x[k]["J"] for k in both) for x in (new, inc)) if both else (None, None)
    ok = cn > ci or (cn == ci and jn is not None and jn < ji)
    return {"n": len(ks), "complete_new": cn, "complete_incumbent": ci, "median_J_new": jn, "median_J_incumbent": ji, "pass": bool(ok),
            "rule": "more completions, or equal completions and a lower median J on runs both completed"}


# ---- 사실 읽기와 행동 ------------------------------------------------------------------------------------------
def _dirs(R, name):
    return sorted(d for d in glob.glob(os.path.join(R, "runs", name + "-*")) if os.path.isdir(d))


def _finished(R, name):
    ds = _dirs(R, name)
    return bool(ds) and all(os.path.exists(os.path.join(d, "supervisor.log")) and
                            any(l.startswith("[stop]") for l in open(os.path.join(d, "supervisor.log"))) for d in ds)


def _deadline(hours=20):
    return (datetime.datetime.now().astimezone() + datetime.timedelta(hours=hours)).isoformat()


def _rows(D, qs):
    by = {r["q_id"]: r for r in queue.read(D)}
    return [by[q] for q in qs]


def facts(R, cy):
    D = os.path.join(R, "loop"); c = cy["id"]; cur = cycle.current(D)
    names = ["%s_%s" % (k, c) for k in ("cover", "replay", "panel", "gp", "gn")]
    fresh = _rows(D, cy.get("cluster_fresh") or cy["members"])
    # 출처 버전이 전부 현재 버전이면 검사할 것이 없다(그 버전이 넘긴 경험이다). 틀이 하나도 없는 버전도 마찬가지다.
    needs = bool(cycle.active_artifacts(D)) and any((r.get("origin") or {}).get("version") != cur for r in fresh)
    return dict(launched={n for n in names if _dirs(R, n)}, finished={n for n in names if _finished(R, n)},
                paid=os.environ.get(gate.PAID_ENV) == "1", needs_cover=needs)


def service_for(R, v):
    """그 버전의 서비스(없거나 죽었으면 띄운다). -> 포트."""
    import urllib.request
    D = os.path.join(R, "loop"); sp = os.path.join(R, "services.json")
    reg = json.load(open(sp)) if os.path.exists(sp) else {}
    port = port_of(v) - PORT_BASE + cycle.cfg(D).get("port_base", PORT_BASE)       # 고리마다 포트대를 따로 — 같은 포트면 다른 고리의 서비스·원장을 그대로 쓴다
    try:
        urllib.request.urlopen("http://127.0.0.1:%d/health" % port, timeout=5).read()
    except Exception:
        reg[v] = online.service_start(D, v, port); json.dump(reg, open(sp, "w"), indent=1)
    return port


def stop_services(R):
    sp = os.path.join(R, "services.json")
    for v, s in (json.load(open(sp)) if os.path.exists(sp) else {}).items():
        online.service_stop(s["pid"])
    os.path.exists(sp) and os.remove(sp)


def policy_states(prefix, version_path, port, triples, defer):
    """triples: [(board, case, seed)] → 그 버전의 정책 판 상태(중복 없이)."""
    by = {}
    for b, case, seed in triples:
        # 큐의 경험을 다시 돌리는 판이다: 그 경험이 잠금 시드에서 나왔어도 연다(이미 열린 판의 재생이지 새 평가가 아니다)
        for s in online.states(prefix, version_path, port, {case: [seed]}, [b], defer, allow_locked=True):
            by[s["id"]] = s
    return list(by.values())


def _origin(r):
    o = r["origin"]
    return panel.BOARD_OF[o["model"]], o["case"], o["seed"]


def cover_outcome(R, name, rows):
    """현재 버전 무료 판의 결과를 큐 행에 잇는다: 그 판의 결정 중 하나라도 넘겼으면 deferred."""
    js = {(j["state"]["model"], j["state"]["case"], j["state"]["seed"]): j for j in panel.jobs(_dirs(R, name)).values()}
    out = {}
    for r in rows:
        b, case, seed = _origin(r); j = js.get((panel.BOARDS[b][0], case, seed))
        if j is not None:
            out[r["q_id"]] = dict(deferred=any(d["selection"]["defer"] is not None for d in panel.decisions_of(j)),
                                  complete=bool(j["result"]["complete"]), J=j["result"].get("J"))
    return out


def act(R, cy, action):
    D = os.path.join(R, "loop"); c = cy["id"]; runs = os.path.join(R, "runs"); cur = cycle.current(D)
    L = lambda name, sts, n: panel.launch(runs, name, sts, min(n, len(sts)), _deadline())
    if action == "launch_cover":
        fresh = _rows(D, cy.get("cluster_fresh") or cy["members"])
        return L("cover_" + c, policy_states("cover_" + c, cycle.vpath(D, cur), None, [_origin(r) for r in fresh], "noop"), SHARDS["cover"])
    if action == "judge_cover":
        fresh = cy.get("cluster_fresh") or cy["members"]
        v = cover_verdict(fresh, cover_outcome(R, "cover_" + c, _rows(D, fresh)), cycle.cfg(D)["m"])
        cy2 = cycle.cyc(D, c); cy2["covered"] = v["covered"]
        if v["proceed"]:
            cy2["members"] = v["left"][:cycle.cfg(D)["m"]]
        cycle._dump(os.path.join(cycle.cdir(D, c), "cycle.json"), cy2)
        return cycle.advance(D, c, "QUEUED" if v["proceed"] else "COVERED", coverage="needs_tool" if v["proceed"] else "covered",
                             version=cur, n_covered=len(v["covered"]), n_left=len(v["left"]))
    if action == "generate":
        from . import llm_caller
        voc = json.load(open(os.path.join(R, "vocabulary.json")))
        swap = json.load(open(os.path.join(cycle.ROOT, "src", "decision", "recovery", "tools", "swap_battery_reference.json")))
        return cycle.generate(D, c, voc, swap, caller=llm_caller.caller(save_dir=os.path.join(cycle.cdir(D, c), "llm")))
    if action == "launch_replay":
        return L("replay_" + c, cycle.replay_states(D, c), SHARDS["replay"])
    if action == "judge_replay":
        return cycle.replay_judge(D, c, _dirs(R, "replay_" + c))
    if action == "launch_panel":
        return L("panel_" + c, cycle.panel_states(D, c), SHARDS["panel"])
    if action == "judge_panel":
        return cycle.panel_judge(D, c, _dirs(R, "panel_" + c))
    if action == "register":
        return cycle.register(D, c, _dirs(R, "panel_" + c))
    if action == "refit":
        return cycle.refit(D, c)
    new = next((h["version"] for h in reversed(cy["history"]) if h["state"] == "VERSION_BUILT"), None)
    if action == "launch_gate":
        cases = cycle.cfg(D).get("gate_cases") or GATE_CASES
        out = []
        for name, v in (("gp_" + c, cur), ("gn_" + c, new)):
            sts = online.states(name, cycle.vpath(D, v), service_for(R, v), cases, cycle.boards(D), "llm")
            out.append(online.launch(runs, name, sts, SHARDS["gate"], _deadline()))
        return out
    if action == "gate":
        P = online.harvest(D, _dirs(R, "gp_" + c), online.ledger_path(D, cur))["runs"]
        N = online.harvest(D, _dirs(R, "gn_" + c), online.ledger_path(D, new))["runs"]
        g = cycle.gate_judge(D, c, P, N)
        if g["pass"]:
            cycle.activate(D, new); cycle.advance(D, c, "ACTIVE", version=new)
        return {k: g.get(k) for k in ("verdict", "pass")}
    raise ValueError(action)


# ---- LLM 이 못 푼 경험: 현재 버전으로 다시 돌려 본다(무료) ---------------------------------------------------
def unsolved_rows(rows):
    """LLM 에 넘겼지만 집행된 코드가 남지 않은 결정(LLM 이 못 풀었거나 아무것도 안 했다). 묶음에 못 들어가므로 따로 본다."""
    return [r for r in rows if r.get("defer_reason") and not r.get("code_sha256") and not r.get("observation_missing")]


def unsolved_launch(R):
    D = os.path.join(R, "loop"); cur = cycle.current(D); name = "unsolved_" + cur
    rows = unsolved_rows(queue.read(D))
    if not rows or _dirs(R, name):
        return dict(name=name, rows=len(rows), launched=False)
    sts = policy_states(name, cycle.vpath(D, cur), None, [_origin(r) for r in rows], "noop")
    return dict(name=name, rows=len(rows), launched=panel.launch(os.path.join(R, "runs"), name, sts, min(SHARDS["cover"], len(sts)), _deadline()))


def unsolved_judge(R):
    """-> <run-dir>/unsolved.json: 행마다 그때(LLM)와 지금(현재 버전)의 결과. resolved = 지금은 넘기지 않고 완주한다."""
    D = os.path.join(R, "loop"); cur = cycle.current(D); name = "unsolved_" + cur
    rows = unsolved_rows(queue.read(D))
    if not _finished(R, name):
        return dict(judged=False, why="runs not finished")
    out = cover_outcome(R, name, rows)
    v = cover_verdict([r["q_id"] for r in rows], out, 1)
    rep = dict(version=cur, n=len(rows), resolved=v["covered"], unsolved=v["left"],
               rows=[dict(q_id=r["q_id"], origin=r["origin"], llm_run_complete=r["outcome"]["run_complete"], now=out.get(r["q_id"])) for r in rows])
    json.dump(rep, open(os.path.join(R, "unsolved.json"), "w"), ensure_ascii=False, indent=1)
    return dict(judged=True, version=cur, n=len(rows), resolved=len(v["covered"]), unsolved=len(v["left"]))


def tick(R):
    """한 걸음. -> {cycle, action, ...} | {idle: True}."""
    D = os.path.join(R, "loop")
    for cy in cycle.cycles(D):
        a = next_action(cy, facts(R, cy))
        if a is None:
            continue
        if a in ("wait", "stop_unpaid"):
            return dict(cycle=cy["id"], state=cy["state"], action=a)
        r = act(R, cy, a)
        return dict(cycle=cy["id"], state=cycle.cyc(D, cy["id"])["state"], action=a, result=r)
    cy = cycle.trigger(D)
    return dict(cycle=cy["id"], state=cy["state"], action="trigger") if cy else dict(idle=True)


def run(R, once=False, poll_s=60, log=print):
    while True:
        t = tick(R)
        log(json.dumps(dict(t, at=datetime.datetime.now().astimezone().isoformat(timespec="seconds")), ensure_ascii=False, default=str)[:1500])
        sys.stdout.flush()
        if once or t.get("idle") or t.get("action") == "stop_unpaid":
            return t
        t.get("action") == "wait" and time.sleep(poll_s)
