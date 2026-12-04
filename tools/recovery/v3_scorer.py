"""recovery_v3 채점기 — 동결된 평가기로 (관측, 후보 계획들) -> 후보별 예측 · 선택 · 넘김 판정 (설계 2026-10-06 §5).

    v3_scorer.py decide       <freeze.json> <request.json> <response.json>     # 결정 한 번 (Julia 가 부른다)
    v3_scorer.py check-record <decision.json> [...]                            # 결정 기록이 §6.2 형식인가
    v3_scorer.py --selftest   <freeze.json>

동결된 것을 다시 고르지 않는다: `freeze.json` 이 적은 학습 풀·표현·변형·하이퍼파라미터로 **결정적으로 다시 맞추고**,
완주확률 보정(isotonic)과 범위 거리의 척도도 `eval_day4.py` 의 같은 함수로 같은 자료에서 만든다. 다시 맞춘 문턱이
`handoff_thresholds.json` 과 다르면 멈춘다. 평가기·선택 규칙·특징 파일은 import 만 한다(고치지 않는다).
어긋나면 **실행 오류**다(rc != 0): 동결한 파일의 해시, 학습 자료의 해시, 목적함수 해시, 특징 수, 문턱, 관측 계약,
모르는 틀. 옛 surrogate 나 NOOP 으로 조용히 바꾸지 않는다.

선택은 `selector.select(delta_p)` = 집행 가능한 후보 위 argmin [Jhat + 알려진 자원 비용]. 사건 이름을 읽지 않는다.
넘김 사유(이 순서로 첫째가 `defer`, 걸린 것 전부가 `defer_reasons`):
  coverage    관측에 이 형식이 모르는 칸이 있다 / 구역이 있는데 경로를 못 잰 목표가 남았다
  no_arm      집행 가능한 후보가 NOOP 뿐이고 보정된 p(NOOP) <= 문턱
  uncertain   고른 후보의 특징이 학습 범위 밖(가장 가까운 학습 행까지의 거리 > 문턱)
`stale×2` 는 실행 쪽 사유라 여기서 내지 않는다(Julia 가 붙인다). 넘김 자리에서 무엇을 집행할지는 호출자의 일이다.
"""
import hashlib, json, os, sys
import numpy as np

sys.path.insert(0, os.path.join(os.environ.get("CB_ROOT") or os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")), "src", "decision", "recovery"))
import handoff, state_v3      # noqa: E402

ROOT = os.environ.get("CB_ROOT") or os.getcwd()
VERSION = "recovery-v3-scorer/1"
DEFER_REASONS = ("coverage", "no_arm", "uncertain", "stale×2", "llm_only")     # llm_only: 엔진의 RECOVERY_V3_MODE=llm_only 가 붙인다
# recovery-observation/1 의 칸 + /2 가 더한 칸. 이 밖의 칸이 관측에 있으면 이 형식이 모르는 것이다.
KNOWN_OBS = {"schema", "tasks", "edges", "resources", "sites", "nav_relations", "zones", "global", "clock", "focus",
             "coverage", "metadata", "assignment_edges", "focus_set", "pending_recovery", "recent_results"}
sha = lambda p: hashlib.sha256(open(p, "rb").read()).hexdigest()
rel = lambda p: p if os.path.isabs(p) else os.path.join(ROOT, p)


class Frozen:
    """동결된 평가기 한 벌. 만들 때 전부 대조하고, 하나라도 다르면 던진다."""

    def __init__(self, freeze_path):
        fr = self.fr = json.load(open(freeze_path))
        self.freeze_sha = sha(freeze_path)
        if fr.get("schema") == "recovery-v3-version/1":       # 표현 P1 의 버전 파일(v3_version.py). 대조는 그 모듈이 한다
            return self._open_version(freeze_path)
        for f, h in fr["code_sha256"].items():            # import 하기 **전에** 본다
            if sha(rel(f)) != h:
                raise RuntimeError("동결 뒤에 바뀐 파일: " + f)
        if sha(rel(fr["train"]["path"])) != fr["train"]["sha256"]:
            raise RuntimeError("학습 자료가 동결한 것과 다르다: " + fr["train"]["path"])
        for d in ("src/decision/recovery", "tools/recovery"):
            sys.path.insert(0, rel(d))
        import eval_day4 as d4, objective_resource as orr, contracts
        self.d4, self.contracts = d4, contracts
        ob, rc = fr["objective"], orr.load()
        if d4.evaluator.objective.objective_hash() != ob["objective_hash"] or orr.variant_hash() != ob["resource_variant_hash"]:
            raise RuntimeError("목적함수 해시가 동결한 것과 다르다")
        if (rc["c_battery_swap"], rc["c_robot_replace"]) != (ob["c_swap_judgement"], ob["c_robot_replace"]):
            raise RuntimeError("자원 비용이 동결한 것과 다르다")
        self.c_swap, self.c_replace = float(rc["c_battery_swap"]), float(rc["c_robot_replace"])
        ev = fr["evaluator"]
        if d4.evaluator.HP != ev["hyperparameters"] or d4.selector.VERSION != fr["selection"]["rule"]:
            raise RuntimeError("하이퍼파라미터 또는 선택 규칙 이름이 동결한 것과 다르다")
        self.rep, self.variant = ev["combo"].split("|")
        self.delta_p = float(fr["selection"]["delta_p"])
        train = d4.pool(d4.load(rel(fr["train"]["path"])), False)
        self.names = d4.features.encode(train[0], train[0]["plan"], self.rep)[0]
        if len(train) != fr["train"]["rows"] or len(self.names) != ev["n_features"]:
            raise RuntimeError("학습 행 수 또는 특징 수가 동결한 것과 다르다")
        o = d4.oof_p(train, self.rep)                      # 보정은 학습 풀의 교차검증 p 로 맞춘다(eval_day4.evaluate 와 같다)
        self.iso = d4.iso_of(train, o)
        self.model = d4.fit(train, self.rep, self.variant)
        thr, self.sc, self.Z = d4.handoff_fit(train, self.rep, self.iso, o)
        want = json.load(open(os.path.join(os.path.dirname(os.path.abspath(freeze_path)), "handoff_thresholds.json")))
        if want != fr["handoff_thresholds"]:
            raise RuntimeError("handoff_thresholds.json 이 freeze.json 안의 문턱과 다르다")
        self.t_p = want["noop_sufficient"]["threshold"]; self.t_d = want["out_of_range"]["threshold"]
        if abs(thr["noop_sufficient"]["threshold"] - self.t_p) > 1e-12 or abs(thr["out_of_range"]["threshold"] - self.t_d) > 1e-9:
            raise RuntimeError("동결한 문턱이 재계산과 다르다")
        self.cfg = d4.evaluator.objective.load(); self.w = d4.evaluator.w_E(self.cfg)
        self.version = dict(scorer=VERSION, freeze_sha256=self.freeze_sha, combo=ev["combo"],
                            feature_names_sha256=hashlib.sha256("\n".join(self.names).encode()).hexdigest(),
                            train_sha256=fr["train"]["sha256"], objective_hash=ob["objective_hash"],
                            resource_variant_hash=ob["resource_variant_hash"], selection_rule=fr["selection"]["rule"],
                            delta_p=self.delta_p, noop_sufficient_threshold=self.t_p, out_of_range_threshold=self.t_d,
                            c_swap=self.c_swap, c_replace=self.c_replace)

    def _open_version(self, path):
        for d in ("src/decision/recovery", "tools/recovery"):
            sys.path.insert(0, rel(d))
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import v3_version, contracts
        v, F = v3_version.open_version(path)
        self.F, self.d4, self.contracts, self.rep = F, F.d4, contracts, v["evaluator"]["representation"]
        self.model, self.iso, self.sc, self.Z, self.names = F.model, F.iso, F.sc, F.Z, F.names
        self.delta_p = float(v["selection"]["delta_p"])
        self.t_p = v["handoff_thresholds"]["noop_sufficient"]["threshold"]; self.t_d = v["handoff_thresholds"]["out_of_range"]["threshold"]
        self.c_swap, self.c_replace = v["objective"]["c_swap_judgement"], v["objective"]["c_robot_replace"]
        self.cfg = F.d4.evaluator.objective.load(); self.w = F.d4.evaluator.w_E(self.cfg)
        self.version = dict(scorer=VERSION, name=v["name"], freeze_sha256=self.freeze_sha, combo=self.rep + "|abs",
                            feature_names_sha256=v["evaluator"]["feature_names_sha256"], train_rows=v["train"]["rows"],
                            train_files_sha256=v["train"]["observation_and_plan_files_sha256"], tools=[t["artifact"] for t in v["tools"]],
                            objective_hash=v["objective"]["objective_hash"], resource_variant_hash=v["objective"]["resource_variant_hash"],
                            selection_rule=v["selection"]["rule"], delta_p=self.delta_p, noop_sufficient_threshold=self.t_p,
                            out_of_range_threshold=self.t_d, c_swap=self.c_swap, c_replace=self.c_replace)

    def cost(self, c):
        u = c.get("resource_use") or {}
        return self.c_swap * u.get("battery_swaps", 0) + self.c_replace * u.get("robot_replacements", 0)

    def decide(self, req):
        d4 = self.d4
        # 관측·계획 파일의 경로는 판의 산출물 폴더(`out_dir`) 기준이다. 없으면 레포 뿌리 기준.
        here = lambda p: os.path.join(req.get("out_dir") or ROOT, p)
        obs = json.load(open(here(req["observation"]["path"])))
        bad = self.contracts.problems(obs)
        if bad:
            raise RuntimeError("관측이 계약을 어긴다: %s" % bad)
        cands = req["candidates"]
        if sum(c["tool"] == "noop" for c in cands) != 1:
            raise RuntimeError("후보에 NOOP 이 정확히 하나 있어야 한다")
        scored = [i for i, c in enumerate(cands) if c.get("filled", c["applicable"])]       # 채워진 것만 잴 수 있다
        for i in scored:
            if ("macro" not in cands[i] and self.rep != "P1") or "resource_use" not in cands[i]:
                raise RuntimeError("채워진 후보에 macro·resource_use 가 없다: %r" % cands[i].get("tool"))
        rec = dict(ood=req["ood"], obs=obs)
        if self.rep == "P1":       # 계획 자료에서 직접 읽는다(틀 이름·매크로 번호를 안 쓴다). 후보 이름은 틀 이름이다
            plan = lambda c: self.F.fv.NOOP_PLAN if c["tool"] == "noop" else json.load(open(here(c["plan_path"])))
            X = [self.F.fv.encode(rec, plan(cands[i]))[1] for i in scored]
        else:
            X = [d4.features.encode(rec, cands[i]["macro"], self.rep)[1] for i in scored]      # 모르는 macro 는 KeyError
        raw = self.model.predict(X)
        p = self.iso.predict(raw["p"])
        dist = d4.nearest(d4.embed(np.array(X, float), self.sc), self.Z)
        nm = [cands[i]["tool" if self.rep == "P1" else "macro"] for i in scored]            # 평가 때와 같은 이름(동점은 이름순). 한 틀의 계획이 여럿이면 지문을 붙인다
        nm = [n if nm.count(n) == 1 else "%s#%s" % (n, cands[i].get("plan_hash")) for n, i in zip(nm, scored)]
        if len(set(nm)) != len(nm):
            raise RuntimeError("후보 이름이 겹친다: %r" % nm)
        sel = d4.selector.select(
            [dict(name=n, feasible=bool(cands[i]["applicable"]), cost=self.cost(cands[i]),
                  p=float(p[k]), **{h: float(raw[h][k]) for h in ("Ts", "Es", "Uf", "Tf")})
             for k, (n, i) in enumerate(zip(nm, scored))], self.cfg, self.w, delta_p=self.delta_p)
        out = []
        for i, c in enumerate(cands):
            c = dict(c)
            if i in scored:
                k = scored.index(i); n = nm[k]
                c.update(pred=dict(p=float(p[k]), p_raw=float(raw["p"][k]), **{h: float(raw[h][k]) for h in ("Ts", "Es", "Uf", "Tf")}),
                         cost=self.cost(c), Jhat=sel["raw_jhat"][n], Jdb=sel.get("jdb", {}).get(n),
                         nearest_train_distance=float(dist[k]))
            out.append(c)
        idx = lambda n: None if n is None else scored[nm.index(n)]
        chosen = idx(sel["chosen"])
        if chosen is None:
            raise RuntimeError("집행 가능한 후보가 없다(NOOP 조차) — 호출자 오류")
        noop = next(i for i, c in enumerate(cands) if c["tool"] == "noop")
        reasons = []
        unknown = sorted(set(obs) - KNOWN_OBS)
        unmeasured = obs["global"].get("unmeasured_goals")
        if unknown or unmeasured:
            reasons.append(dict(reason="coverage", unknown_observation_sections=unknown, unmeasured_goals=unmeasured))
        applicable = [i for i, c in enumerate(cands) if c["applicable"]]
        if applicable == [noop] and not out[noop]["pred"]["p"] > self.t_p:
            reasons.append(dict(reason="no_arm", p_noop=out[noop]["pred"]["p"], threshold=self.t_p))
        if out[chosen]["nearest_train_distance"] > self.t_d:
            reasons.append(dict(reason="uncertain", distance=out[chosen]["nearest_train_distance"], threshold=self.t_d))
        o = req["observation"]
        did = hashlib.sha256(json.dumps([o.get("sha256") or sha(here(o["path"])), req.get("run_id"), req["decision_index"],
                                         req.get("attempt", 1)]).encode()).hexdigest()[:24]
        return dict(
            decision_id=did, decision_index=req["decision_index"], at_step=req.get("at_step"), attempt=req.get("attempt", 1),
            observation=dict(path=o["path"], sha256=o.get("sha256") or sha(here(o["path"])), schema=obs["schema"]),
            candidates=out,
            selection=dict(rule=sel["version"], delta_p=self.delta_p, selected=chosen, raw_argmin=idx(sel["raw_argmin"]),
                           differs_from_raw_argmin=bool(sel["differs_from_raw_argmin"]),
                           differs_by_feasibility=bool(sel["differs_by_feasibility"]),
                           differs_by_deadband=bool(sel["differs_by_deadband"]),
                           defer=reasons[0]["reason"] if reasons else None, defer_reasons=reasons),
            # 넘김 자리에서 무료 실험은 명시적 NOOP 을 집행한다(설계 §5.2). LLM 을 부르지 않는다.
            enact=noop if reasons else chosen, defer_mode="noop_control" if reasons else None,
            execution=None, llm=None, followups=[], version=self.version,
            # 넘긴 결정을 받는 LLM 에게 줄 안내(사유 + state 18칸). 엔진이 관찰 글 뒤에 붙인다(`recovery_v3_handoff`).
            handoff_note=handoff.note(reasons, state_v3.state(dict(ood=req["ood"], obs=obs))) if reasons else None)


# ---- 결정 기록 형식 (설계 §6.2) ---------------------------------------------------------------------
def record_problems(r):
    P = []
    need = ("decision_id", "decision_index", "at_step", "observation", "candidates", "selection", "execution", "llm", "version")
    P += ["missing: " + k for k in need if k not in r]
    if P:
        return P
    did = r["decision_id"]
    (isinstance(did, str) and len(did) == 24 and all(c in "0123456789abcdef" for c in did)) or P.append("decision_id is not 24 hex")
    for k in ("path", "sha256", "schema"):
        r["observation"].get(k) or P.append("observation." + k)
    cs = r["candidates"]
    sum(c.get("tool") == "noop" for c in cs) == 1 or P.append("exactly one noop candidate")
    for i, c in enumerate(cs):
        at = "candidate %d (%s)" % (i, c.get("tool"))
        isinstance(c.get("applicable"), bool) or P.append(at + ": applicable must be a bool")
        if c.get("applicable"):
            c.get("plan_hash") or P.append(at + ": applicable without plan_hash")
            (set(c.get("pred") or ()) >= {"p", "Ts", "Es", "Uf", "Tf"} and c.get("Jhat") is not None) or P.append(at + ": applicable without pred/Jhat")
            c["tool"] == "noop" or c.get("plan_path") or P.append(at + ": applicable without plan_path")
        elif not c.get("reasons"):
            P.append(at + ": not applicable without reasons")
    s = r["selection"]
    for k in ("rule", "delta_p", "selected", "raw_argmin", "defer"):
        k in s or P.append("selection." + k)
    n = len(cs)
    ok = lambda i: isinstance(i, int) and 0 <= i < n
    (ok(s.get("selected")) and cs[s["selected"]].get("applicable")) or P.append("selection.selected is not an applicable candidate")
    ok(s.get("raw_argmin")) or P.append("selection.raw_argmin is not a candidate")
    s.get("defer") in (None,) + DEFER_REASONS or P.append("selection.defer not in vocabulary: %r" % s.get("defer"))
    if s.get("defer") is not None:
        r.get("defer_mode") == "noop_control" or r.get("llm") or P.append("deferred without defer_mode=noop_control or an llm record")
        r.get("defer_mode") != "noop_control" or cs[r["enact"]]["tool"] == "noop" or P.append("noop_control must enact the noop candidate")
    ex = r["execution"]
    if not isinstance(ex, dict):
        P.append("execution is missing (the record was not closed after enactment)")
    else:
        ex.get("status") in ("applied", "stale", "rejected", "error", "noop") or P.append("execution.status %r" % ex.get("status"))
        for k in ("world_diff", "errand_ids", "interpreter", "wall_s"):
            k in ex or P.append("execution." + k)
    for f in r.get("followups", []):
        P += ["followup missing " + k for k in ("errand_id", "outcome", "why", "ended_step") if k not in f]
    (isinstance(r["version"], dict) and r["version"].get("freeze_sha256")) or P.append("version.freeze_sha256")
    return P


def selftest(freeze_path):
    import shutil, tempfile
    F = Frozen(freeze_path)
    tr = [json.loads(l) for l in open(rel(F.fr["train"]["path"]))]
    row = next(r for r in tr if r["plan"] == "SwapBattery")
    noop = dict(tool="noop", macro="NOOP", applicable=True, plan_hash="0" * 16, resource_use={})
    swap = dict(tool="swap_battery_reference", macro="SwapBattery", applicable=True, plan_hash="1" * 16, plan_path="plans/x.json",
                resource_use=dict(battery_swaps=1, robot_replacements=0))
    req = lambda cands, **k: dict(dict(decision_index=1, at_step=7, ood=row["ood"], observation=dict(path=row["obs_path"]), candidates=cands), **k)
    # 고장 아닌 대상에는 로봇 교체가 미리보기에서 거절돼 온다 -> 점수는 받지만 고를 수 없고, 사유가 기록에 남는다
    rep = dict(tool="replace_robot_reference", macro="Replace", applicable=False, filled=True, plan_hash="2" * 16, plan_path="plans/y.json",
               resource_use=dict(battery_swaps=0, robot_replacements=1), reasons=["requirement_false: faulted(target)"])
    # 못 채운 틀은 점수 없이 사유와 함께 남는다
    unfilled = dict(tool="replace_robot_reference", macro="Replace", applicable=False, reasons=["no_grounding:courier"])
    r = F.decide(req([noop, swap, rep]))
    assert r["candidates"][2]["applicable"] is False and "pred" in r["candidates"][2] and r["selection"]["selected"] in (0, 1), r["selection"]
    r2 = F.decide(req([noop, swap, unfilled]))
    assert "pred" not in r2["candidates"][2] and r2["candidates"][2]["reasons"] == ["no_grounding:courier"]
    assert r2["selection"]["selected"] == r["selection"]["selected"] and r2["candidates"][1]["pred"] == r["candidates"][1]["pred"]
    # 후보 순서를 바꿔도 같은 후보를 고른다
    r3 = F.decide(req([swap, unfilled, noop]))
    assert r3["candidates"][r3["selection"]["selected"]]["tool"] == r["candidates"][r["selection"]["selected"]]["tool"]
    # 기록 형식: 실행 칸이 닫히기 전에는 통과하지 않고, 닫히면 통과한다
    assert any("execution" in p for p in record_problems(r2))
    done = dict(r2, execution=dict(status="applied", world_diff=["errands"], errand_ids=[1], interpreter="1", wall_s=0.1))
    assert record_problems(done) == [], record_problems(done)
    assert record_problems(dict(done, selection=dict(done["selection"], defer="because"))) != []
    assert record_problems(dict(done, candidates=[dict(c, reasons=[]) for c in done["candidates"]])) != []
    # NOOP 뿐이고 p(NOOP) 가 문턱 이하이면 no_arm, 그리고 집행은 NOOP(noop_control)
    low = next(x for x in tr if x["plan"] == "NOOP" and not x["complete"])
    r4 = F.decide(dict(req([noop, unfilled]), ood=low["ood"], observation=dict(path=low["obs_path"])))
    if r4["candidates"][0]["pred"]["p"] <= F.t_p:
        assert r4["selection"]["defer"] == "no_arm" and r4["defer_mode"] == "noop_control" and r4["enact"] == 0, r4["selection"]
        assert record_problems(dict(r4, execution=dict(status="noop", world_diff=[], errand_ids=[], interpreter="1", wall_s=0.0))) == []
    # 모르는 관측 칸 -> coverage. 계약을 어긴 관측 -> 오류
    tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
    try:
        obs = json.load(open(rel(row["obs_path"])))
        p1 = os.path.join(tmp, "o1.json"); json.dump(dict(obs, heat_map=[1]), open(p1, "w"))
        assert F.decide(req([noop, swap], observation=dict(path=p1)))["selection"]["defer"] == "coverage"
        p2 = os.path.join(tmp, "o2.json"); json.dump({k: v for k, v in obs.items() if k != "tasks"}, open(p2, "w"))
        for bad in (req([noop, swap], observation=dict(path=p2)), req([swap]), req([noop, dict(swap, macro="Teleport")])):
            try:
                F.decide(bad); raise SystemExit("must fail: %r" % bad["candidates"])
            except (RuntimeError, KeyError):
                pass
        # 해시가 어긋나면 오류로 끝난다: 동결 파일 하나의 해시 / 학습 자료 해시 / 문턱 파일
        for edit in (lambda f: f["code_sha256"].__setitem__("src/decision/recovery/selector.py", "0" * 64),
                     lambda f: f["train"].__setitem__("sha256", "0" * 64),
                     lambda f: f["objective"].__setitem__("objective_hash", "0" * 16),
                     lambda f: f["evaluator"].__setitem__("n_features", 23),
                     lambda f: f["handoff_thresholds"]["noop_sufficient"].__setitem__("threshold", 0.4)):
            f = json.load(open(freeze_path)); edit(f)
            p = os.path.join(tmp, "freeze.json"); json.dump(f, open(p, "w"))
            shutil.copy(os.path.join(os.path.dirname(os.path.abspath(freeze_path)), "handoff_thresholds.json"), tmp)
            try:
                Frozen(p); raise SystemExit("a mismatching freeze must fail")
            except RuntimeError as e:
                print("  refused:", str(e)[:70])
    finally:
        shutil.rmtree(tmp)
    print("v3_scorer selftest ok")


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["decide"]:
        res = Frozen(a[1]).decide(json.load(open(a[2])))
        tmp = a[3] + ".tmp"
        json.dump(res, open(tmp, "w"), ensure_ascii=False, indent=1); os.replace(tmp, a[3])
    elif a[:1] == ["check-record"]:
        bad = 0
        for p in a[1:]:
            ps = record_problems(json.load(open(p))); bad += bool(ps); print(p, "ok" if not ps else ps)
        sys.exit(1 if bad else 0)
    elif a[:1] == ["--selftest"]:
        selftest(a[1])
    else:
        raise SystemExit(__doc__)
