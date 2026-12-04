"""회전 한 번: 묶음 발동 → 생성 → 형식 검증 → 재생 → 심사 패널 → 등록 → 다시 맞추기(새 버전) → 배포 관문 → 버전 교체.

    python -m selfimprove_v3.cycle <명령> <loop-dir> ...        (명령 목록은 맨 아래)

단계마다 `cycles/<c>/cycle.json` 의 상태가 한 칸 나아간다. 시뮬레이션은 이 모듈이 기다리지 않는다 — 설정을 쓰고(`*-config`),
판이 다 끝난 뒤 판정한다(`*-judge`). 판정은 계획한 판이 전부 있을 때만 하고, 모자라면 상태를 안 바꾼다.
심사 기준은 옛 루프의 C1~C8 을 그대로 쓴다(`selfimprove.panel.criteria`). 통과하면 자동 승인이다(사람 검토는 2026-10-04 에 없앴다).
"""
import datetime, json, os, sys

ROOT = os.environ.get("CB_ROOT") or os.getcwd()
for d in ("tools", os.path.join("tools", "recovery")):
    sys.path.insert(0, os.path.join(ROOT, d))
from selfimprove.versions import canonical, sha256_bytes, sha256_file     # noqa: E402
from . import gate, generalize, panel, queue, registry                     # noqa: E402

STATES = ("QUEUED", "GENERATED", "REPLAY_OK", "APPROVED", "REGISTERED", "VERSION_BUILT", "GATED", "ACTIVE")
STOPS = ("AWAITING_GENERATION", "CANNOT_WRITE", "REJECTED", "COVERED")
now = lambda: datetime.datetime.now().astimezone().isoformat()


def _load(p, default=None):
    return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else default


def _dump(p, obj):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    json.dump(obj, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1); os.replace(tmp, p)


cfg = lambda D: _load(os.path.join(D, "config.json"))
boards = lambda D: cfg(D).get("boards") or ["tractor", "xwing"]          # 이 고리의 보드(정책 판·관문 판·흐름 블록이 다 여기서 읽는다)
cdir = lambda D, c: os.path.join(D, "cycles", c)
cyc = lambda D, c: _load(os.path.join(cdir(D, c), "cycle.json"))


def cycles(D):
    d = os.path.join(D, "cycles")
    return [cyc(D, c) for c in sorted(os.listdir(d))] if os.path.isdir(d) else []


def advance(D, c, state, **note):
    cy = cyc(D, c)
    cy["state"] = state; cy.setdefault("history", []).append(dict(state=state, at=now(), **note))
    _dump(os.path.join(cdir(D, c), "cycle.json"), cy)
    return cy


def init(D, config):
    os.makedirs(D, exist_ok=True)
    bad = sorted({s for p in config["kind_pools"].values() for k in ("panel_seeds", "closed_loop_seeds") for s in p[k]} & panel.LOCKED)
    if bad:
        raise ValueError("locked evaluation seeds in the config: %s" % bad)
    _dump(os.path.join(D, "config.json"), config)


def used(D):
    """이미 회전에 쓰였거나, 현재 버전이 이미 푼다고 확인된(`covered`) 큐 행."""
    return {q for cy in cycles(D) for q in list(cy["members"]) + list(cy.get("covered") or [])}


def trigger(D):
    """발동할 묶음이 있으면 회전 하나를 연다. -> 회전 또는 None. `cluster_fresh` = 그 묶음의 아직 안 쓰인 행 전부(이미 푸는지 검사할 대상)."""
    c = cfg(D)
    rows = queue.read(D); u = used(D)
    due = queue.due(rows, u, c["kind_pools"], c["m"], c["eps"])
    if not due:
        return None
    d = due[0]; name = "c%d" % len(cycles(D))
    cy = dict(id=name, state="QUEUED", cluster=d["cluster"], signature=d["signature"], kind=d["kind"], cluster_size=d["cluster_size"],
              members=[r["q_id"] for r in d["members"]], members_have_observation=d["observation"], history=[dict(state="QUEUED", at=now())],
              cluster_fresh=[r["q_id"] for cl in queue.clusters(rows, c["eps"]) if cl["key"] == d["cluster"] for r in cl["members"] if r["q_id"] not in u])
    _dump(os.path.join(cdir(D, name), "cycle.json"), cy)
    return cy


def generate(D, c, vocabulary, example, fixture=None, caller=None, check=None, env=None):
    cy = cyc(D, c)
    assert cy["state"] in ("QUEUED", "AWAITING_GENERATION"), cy["state"]
    by = {r["q_id"]: r for r in queue.read(D)}
    g = generalize.run(cdir(D, c), [by[q] for q in cy["members"]], vocabulary, example, fixture, caller, check, env)
    if g["state"] == "generated":
        inc = [r for r in registry.read(D) if r["signature"] == g["signature"] and r["artifact"] in active_artifacts(D)]
        _dump(os.path.join(cdir(D, c), "candidate.json"), dict(tool=g["tool"], artifact=g["artifact"], signature=g["signature"],
                                                               generation=g["generation"], track="update" if inc else "add",
                                                               replaces=inc[-1]["artifact"] if inc else None))      # 갱신 = 같은 해법의 틀이 현재 버전에 있다
        return advance(D, c, "GENERATED", artifact=g["artifact"], mode=g["generation"]["mode"])
    if g["state"] == "awaiting_generation":
        return advance(D, c, "AWAITING_GENERATION", why=g["why"])
    if g["state"] == "cannot_write":
        _dump(os.path.join(D, "vocabulary_requests", "%s.json" % c), dict(cycle=c, reason=g["reason"], vocabulary_request=g["vocabulary_request"],
                                                                         members=cy["members"], kind=cy["kind"]))
        return advance(D, c, "CANNOT_WRITE", reason=g["reason"])
    return advance(D, c, "REJECTED", stage="generation", why=g["why"], last_problems=g.get("last_problems"))


def _pool(D, c):
    return cfg(D)["kind_pools"][cyc(D, c)["kind"]]


def tool_file(D, c):
    """후보 틀을 판이 읽을 파일로 놓는다(등록 전이므로 회전 폴더 안)."""
    cand = _load(os.path.join(cdir(D, c), "candidate.json"))
    p = os.path.join(cdir(D, c), "tool_%s.json" % cand["artifact"])
    if not os.path.exists(p):
        json.dump(cand["tool"], open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return p


def replay_states(D, c):
    """재생: 경험의 출처 상태마다 틀을 강제로 두 번. (관측 파일이 없는 경험은 같은 시드·같은 사건의 판을 관측을 켜고 다시 돌린다.)"""
    by = {r["q_id"]: r for r in queue.read(D)}; conf = cfg(D); out = []
    for q in cyc(D, c)["members"]:
        o = by[q]["origin"]
        for rep in ("r1", "r2"):
            out += panel.states("replay", o["case"], [o["seed"]], [panel.BOARD_OF[o["model"]]],
                                {rep: (panel.forced_env(conf["forced_arm"], tool_file(D, c)), "NOOP")}, allow_locked=True)      # 경험의 재생(잠금 시드에서 나온 경험 포함)
    return out


def _fill_lines(job):
    import re
    g = os.path.join(ROOT, job["grid"]); out = []
    for f in os.listdir(os.path.join(g, "log")):
        for m in re.finditer(r"^\[recovery-fill\] (\{.*\})$", open(os.path.join(g, "log", f), errors="replace").read(), re.M):
            out.append(json.loads(m.group(1)))
    return out


def replay_judge(D, c, dirs):
    sts = replay_states(D, c); js = panel.jobs(dirs)
    miss = [s["id"] for s in sts if s["id"] not in js]
    if miss:
        return dict(judged=False, missing=miss)
    rows = []
    for a, b in zip(sts[0::2], sts[1::2]):
        ja, jb = js[a["id"]], js[b["id"]]
        fa = _fill_lines(ja)
        filled = [x for x in fa if x.get("status") == "filled"]
        same = all(ja["result"].get(k) == jb["result"].get(k) for k in ("complete", "closed", "J", "makespan"))
        rows.append(dict(origin=a["id"][:-4], n_plans=max((x["n_plans"] for x in fa), default=0), filled=bool(filled),
                         fill_reasons=[x.get("reasons") for x in fa if x.get("status") != "filled"], same_twice=same,
                         J=[ja["result"].get("J"), jb["result"].get("J")], complete=[ja["result"]["complete"], jb["result"]["complete"]],
                         libarm=ja["result"]["libarm"]))
    ok = all(r["filled"] and r["same_twice"] for r in rows)
    _dump(os.path.join(cdir(D, c), "replay.json"), dict(ok=ok, fingerprint=_fp(dirs), rows=rows))
    advance(D, c, "REPLAY_OK" if ok else "REJECTED", **({} if ok else dict(stage="replay")))
    return dict(judged=True, ok=ok, rows=rows)


def _fp(dirs):
    fps = {canonical(_load(os.path.join(d, "manifest.json")).get("fingerprint")) for d in dirs}
    if len(fps) != 1:
        raise RuntimeError("the run sets were made by different code: %s" % sorted(fps))
    return sha256_bytes(fps.pop().encode())[:16]


def active_artifacts(D):
    """현재 버전에 등록된 틀의 지문들."""
    v = current(D)
    return {t["artifact"] for t in (_load(vpath(D, v)) or {}).get("tools", [])} if v else set()


def incumbent_path(D, c):
    """갱신 회전이면 기존 틀의 파일(같은 코드에서 같은 시드로 나란히 돌린다), 아니면 None."""
    rp = (_load(os.path.join(cdir(D, c), "candidate.json")) or {}).get("replaces")
    return os.path.join(ROOT, next(r["tool_path"] for r in registry.read(D) if r["artifact"] == rp)) if rp else None


def panel_states(D, c):
    p = _pool(D, c); conf = cfg(D)
    arms = dict(noop=(dict(panel.OBS), "NOOP"), tool=(panel.forced_env(conf["forced_arm"], tool_file(D, c)), "NOOP"),
                null=(panel.forced_env(conf["forced_arm"], conf["blank_tool"]), "NOOP"))
    if incumbent_path(D, c):
        arms["inc"] = (panel.forced_env(conf["forced_arm"], incumbent_path(D, c)), "NOOP")
    return panel.states("panel", p["case"], p["panel_seeds"], p["boards"], arms)


def panel_judge(D, c, dirs):
    """계획한 판이 전부 끝났을 때만 요약을 쓰고 판정한다(부분 결과는 요약이 없다). 요약은 코드 지문과 틀 지문으로 구분된다."""
    from selfimprove import panel as old
    assert cyc(D, c)["state"] == "REPLAY_OK", cyc(D, c)["state"]
    sts = panel_states(D, c); js = panel.jobs(dirs); fp = _fp(dirs)
    art = _load(os.path.join(cdir(D, c), "candidate.json"))["artifact"]
    runs = {s["id"]: js[s["id"]] for s in sts if s["id"] in js}
    w = gate.write_summary(os.path.join(cdir(D, c), "panel", "%s-%s.json" % (fp, art)), fp, [s["id"] for s in sts], runs)
    if not w["written"]:
        return dict(judged=False, missing=w["missing"])
    role = {r: {panel.instance(s): panel.run_of(runs[s["id"]]) for s in sts if s["id"].endswith("__" + r)} for r in ("noop", "tool", "null")}
    miss = old.unmeasured(role["noop"], role["tool"]) + old.unmeasured(role["noop"], role["null"]) + old.unmeasured(role["noop"], role["noop"])
    if miss:
        _dump(os.path.join(cdir(D, c), "review.json"), dict(approved=False, unmeasured=sorted(set(miss))))
        advance(D, c, "REJECTED", stage="panel", why="unmeasured", n=len(set(miss)))
        return dict(judged=True, approved=False, unmeasured=sorted(set(miss)))
    crit = old.criteria(role["noop"], role["tool"], role["null"], None, cfg(D)["tau"])
    comp = {r: sum(x["complete"] for x in v.values()) for r, v in role.items()}
    rev = dict(approved=bool(crit["all_pass"]), criteria=crit, n_states=len(role["noop"]), complete=comp, fingerprint=fp, artifact=art,
               reviewer="automatic (C1–C8; human review removed 2026-10-04)", at=now())
    if incumbent_path(D, c):                                             # 갱신 심사: 기준 통과에 더해 기존 틀보다 나아야 한다
        from . import auto
        res = lambda suf: {panel.instance(s): runs[s["id"]]["result"] for s in sts if s["id"].endswith("__" + suf)}
        rev["update"] = auto.update_better(res("tool"), res("inc")); rev["approved"] = rev["approved"] and rev["update"]["pass"]
    _dump(os.path.join(cdir(D, c), "review.json"), rev)
    advance(D, c, "APPROVED" if rev["approved"] else "REJECTED", **({} if rev["approved"] else dict(stage="panel")))
    return dict(judged=True, **rev)


def register(D, c, dirs):
    """등록부에 틀을 올리고, 심사 판(그냥 두기 + 틀)을 그대로 학습 행으로 적는다."""
    import v3_rows
    assert cyc(D, c)["state"] == "APPROVED", cyc(D, c)["state"]
    cand = _load(os.path.join(cdir(D, c), "candidate.json"))
    row = registry.approve(D, c, cand["tool"], cand["artifact"], cyc(D, c)["kind"], cand["generation"],
                           sha256_file(os.path.join(cdir(D, c), "review.json")))
    rows, skipped = v3_rows.rows_of(dirs, "panel", {"__noop": "NOOP", "__tool": cand["tool"]["name"]})
    p = os.path.join(cdir(D, c), "train_rows.jsonl")
    with open(p, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    advance(D, c, "REGISTERED", artifact=row["artifact"], library_hash=row["hash"], track=row["track"], train_rows=len(rows), rows_skipped=len(skipped))
    return dict(row=row, train_rows=p, n_rows=len(rows), skipped=skipped)


def current(D):
    p = os.path.join(D, "current_version")
    return open(p).read().strip() if os.path.exists(p) else None


def vpath(D, v):
    return os.path.join(D, "versions", v, "version.json")


def next_version(D):
    """아직 안 쓴 다음 버전 이름. 되돌렸거나 관문에서 떨어진 버전의 파일을 덮어쓰지 않는다(틀 등록과 라벨 재적합이 같이 쓴다)."""
    return "v%d" % (max(int(x[1:]) for x in os.listdir(os.path.join(D, "versions")) if x[1:].isdigit()) + 1)


def refit(D, c):
    """부모 버전의 학습 행 + 이 회전의 심사 판 행으로 같은 평가기를 다시 맞춘다. 특징 이름 목록이 부모와 다르면 오류다."""
    import v3_version
    assert cyc(D, c)["state"] == "REGISTERED", cyc(D, c)["state"]
    parent = current(D); pv = _load(vpath(D, parent))
    name = next_version(D)
    rel = lambda p: os.path.relpath(os.path.abspath(p), ROOT)
    train = [t["path"] for t in pv["train"]["files"]] + [rel(os.path.join(cdir(D, c), "train_rows.jsonl"))]
    gone = (_load(os.path.join(cdir(D, c), "candidate.json")) or {}).get("replaces")       # 갱신이면 기존 틀은 새 버전에서 빠진다
    tools = [os.path.join(ROOT, t["path"]) for t in pv["tools"] if t["artifact"] != gone] + \
            [os.path.join(ROOT, r["tool_path"]) for r in registry.read(D) if r["cycle"] == c]
    out = vpath(D, name); os.makedirs(os.path.dirname(out), exist_ok=True)
    v = v3_version.build(out, name, train, vpath(D, parent), tools)
    v2, F = v3_version.open_version(out)                                 # 다시 열어 결정적으로 같은 모델인지 본다
    advance(D, c, "VERSION_BUILT", version=name, version_sha256=sha256_file(out),
            thresholds={k: x["threshold"] for k, x in v["handoff_thresholds"].items()}, parent_thresholds=v["parent"]["handoff_thresholds"])
    return dict(version=name, path=out, rows=v["train"]["rows"], thresholds=v["handoff_thresholds"], parent=v["parent"])


def gate_judge(D, c, parent_runs, new_runs, known_cases=("fault", "battery"), practice=False):
    cy = cyc(D, c); assert cy["state"] in ("VERSION_BUILT", "GATED"), cy["state"]
    g = gate.judge(parent_runs, new_runs, known_cases)
    g["practice"] = practice
    v = [h for h in cy["history"] if h["state"] == "VERSION_BUILT"][-1]["version"]
    _dump(os.path.join(D, "gate", v, "gate.json"), g)
    advance(D, c, "GATED", version=v, verdict=g["verdict"], practice=practice)
    return g


def activate(D, v):
    """버전 포인터를 원자적으로 바꾼다. 그 버전의 배포 관문이 통과했을 때만(연습 판정은 통과가 아니다)."""
    g = _load(os.path.join(D, "gate", v, "gate.json"))
    if v != "v0" and not (g and g["pass"] and not g.get("practice")):
        raise RuntimeError("version %s has no passed deployment gate (%s)" % (v, (g or {}).get("verdict", "no gate result")))
    if not os.path.exists(vpath(D, v)):
        raise RuntimeError("no such version: %s" % v)
    prev = current(D); tmp = os.path.join(D, "current_version.tmp")
    open(tmp, "w").write(v + "\n"); os.replace(tmp, os.path.join(D, "current_version"))
    with open(os.path.join(D, "versions", "index.jsonl"), "a") as f:
        f.write(canonical(dict(event="activate", version=v, previous=prev, at=now(), version_sha256=sha256_file(vpath(D, v)))) + "\n")
    return v


def rollback(D):
    """직전 버전으로 포인터를 되돌린다(그 버전은 이미 한 번 활성이었다). 목록에 `rollback` 사건으로 남는다."""
    cur = current(D)
    ev = [json.loads(l) for l in open(os.path.join(D, "versions", "index.jsonl"))]
    prev = next((e.get("previous") for e in reversed(ev) if e.get("event") == "activate" and e["version"] == cur), None)
    if not prev:
        raise RuntimeError("version %s has no previous version to roll back to" % cur)
    tmp = os.path.join(D, "current_version.tmp")
    open(tmp, "w").write(prev + "\n"); os.replace(tmp, os.path.join(D, "current_version"))
    with open(os.path.join(D, "versions", "index.jsonl"), "a") as f:
        f.write(canonical(dict(event="rollback", version=prev, at=now(), **{"from": cur})) + "\n")
    return prev


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["status"]:
        print("current:", current(a[1])); [print(cy["id"], cy["state"], cy.get("kind"), cy["members"]) for cy in cycles(a[1])]
    elif a[:1] == ["trigger"]:
        print(json.dumps(trigger(a[1]), ensure_ascii=False, indent=1))
    else:
        raise SystemExit(__doc__)
