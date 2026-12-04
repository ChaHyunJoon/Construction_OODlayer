"""day4: 학습 풀에서 고르고 -> validation 으로 한 번 확인하고 -> 넘김 문턱을 재고 -> (동결 뒤) holdout 을 한 번 평가한다.

    eval_day4.py select  <dataset.jsonl> <out-dir>      학습 풀 99상태의 상태 단위 교차검증만 본다 (validation 안 읽음)
    eval_day4.py confirm <dataset.jsonl> <out-dir>      <out-dir>/selection.json 의 조합을 validation 에 한 번 적용 + 넘김 문턱
    eval_day4.py holdout <train.jsonl> <holdout.jsonl> <freeze.json> <out.json>   동결한 것을 holdout 에 한 번 적용

조합 = 표현(F0·F1·F2) × 변형. 변형: "abs"(지금 평가기, Ts 절대오차) · "abs+diff"(그 위에 차이 학습) ·
"sq"(Ts 제곱오차 — 비교용으로 표에만 싣고 고르는 대상이 아니다).
선택은 언제나 selector.select(delta_p=0) = feasible 집합 위 argmin [Jhat + 알려진 자원 비용]. p 는 isotonic 보정.
고르는 기준(미리 정함): c_swap=1.0 의 배터리 상태 평균 regret 최소. 최소와의 차이의 상태 단위 bootstrap 95% 구간이
0 을 포함하는 조합 가운데 가장 단순한 것(차이 학습 없음 > 있음, 그 안에서 F0 > F1 > F2)을 고른다.
넘김 문턱 둘은 재기만 한다 — 주 비교(성적표)에서는 넘김을 끈다.
"""
import hashlib, json, os, sys, warnings
import numpy as np
from sklearn.isotonic import IsotonicRegression

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("CB_ROOT") or os.getcwd()
for d in (os.path.join(ROOT, "src", "decision", "recovery"), os.path.join(ROOT, "tools", "recovery"), HERE):
    sys.path.insert(0, d)
import features, evaluator, selector, diff_evaluator   # noqa: E402
import eval_validation as ev                            # noqa: E402

assert evaluator.LOSS["Ts"] == "absolute_error", "day4 는 Ts 절대오차 평가기를 전제로 한다"
K = 5
JUDGE = "1.0"
VARIANTS = ("abs", "abs+diff", "sq")
ORDER = [(v, rep) for v in ("abs", "abs+diff") for rep in features.REPRESENTATIONS]     # 단순한 것부터
NAN_W = 3.0            # 범위 거리: "못 잰 값" 여부가 다르면 표준편차 3 만큼 떨어진 것으로 센다
HELD = ("val|", "holdout|")
# 표 묶기·기준선용 사건 계열 이름: eval_validation.event 가 "holdout|" 머리말을 모르므로 여기서 같은 뜻으로 넓힌다
ev.event = lambda r: (lambda f: f.split("|", 1)[1] if f.startswith(HELD + ("train|",)) else f)(r["meta"]["family"])
FROZEN_CODE = ("src/decision/recovery/evaluator.py", "src/decision/recovery/selector.py", "src/decision/recovery/features.py",
               "src/decision/recovery/diff_evaluator.py", "src/decision/recovery/objective_resource.json",
               "src/decision/core/objective.json", "tools/recovery/eval_validation.py", "tools/recovery/eval_day4.py")
key = lambda v, rep: "%s|%s" % (rep, v)
sha = lambda p: hashlib.sha256(open(p, "rb").read()).hexdigest()


def load(path):
    rows = [json.loads(l) for l in open(path)]
    for r in rows:
        r["obs"] = json.load(open(os.path.join(ROOT, r["obs_path"]))) if r.get("obs_path") else None
    return rows


def pool(rows, held):
    rows = [r for r in rows if r["meta"]["family"].startswith(HELD) == held and r.get("obs") is not None]
    return [r for v in ev.group(rows).values() for r in v]


X = lambda rows, rep: [features.encode(r, r["plan"], rep)[1] for r in rows]


def fit(tr, rep, variant):
    evaluator.LOSS["Ts"] = "squared_error" if variant == "sq" else "absolute_error"
    try:
        m = diff_evaluator.DiffEvaluator() if variant.endswith("+diff") else evaluator.MultiHead()
        return m.fit(X(tr, rep), tr)
    finally:
        evaluator.LOSS["Ts"] = "absolute_error"


def predict(m, te, rep):
    o = m.predict(X(te, rep), te) if isinstance(m, diff_evaluator.DiffEvaluator) else m.predict(X(te, rep))
    return {id(r): {k: float(o[k][i]) for k in ev.HEADS} for i, r in enumerate(te)}, sorted(m.cold)


def folds(rows):
    st = sorted(ev.group(rows)); np.random.default_rng(0).shuffle(st)
    return [set(st[i::K]) for i in range(K)]


def oof_p(train, rep):
    """교차검증 예측(보정 전). p head 는 변형과 무관하다(같은 분류기)."""
    pred = {}
    for test in folds(train):
        tr = [r for r in train if r["state"] not in test]; te = [r for r in train if r["state"] in test]
        pred.update(predict(fit(tr, rep, "abs"), te, rep)[0])
    return pred


def iso_of(rows, o):
    return IsotonicRegression(y_min=0.0, y_max=1.0, out_of_bounds="clip").fit(
        [o[id(r)]["p"] for r in rows], [float(r["complete"]) for r in rows])


calibrate = lambda iso, pred: {k: dict(v, p=float(iso.predict([v["p"]])[0])) for k, v in pred.items()}
brier = lambda rows, pred: float(np.mean([(pred[id(r)]["p"] - float(r["complete"])) ** 2 for r in rows]))
is_bat = lambda v: ev.event(v[0]).startswith("battery")


def choose(states, pred, cfg, w, c):
    out = {}
    for s, v in states.items():
        rc = selector.select([dict(name=r["plan"], feasible=r["premise"], cost=ev.cost(r["plan"], c),
                                   **{k: pred[id(r)][k] for k in ev.HEADS}) for r in v], cfg, w, delta_p=0.0)
        out[s] = rc["chosen"]
    return out


def family_policy(states, c):
    """사건 계열별 최선 고정 행동을 이 상태들에서 고른다(사건 이름을 쓰는 기준선)."""
    per = {}
    for f in sorted({ev.event(v[0]) for v in states.values()}):
        ss = [v for v in states.values() if ev.event(v[0]) == f]
        per[f] = min(("NOOP", "SwapBattery", "Replace"), key=lambda n: np.mean(
            [ev.label({r["plan"]: r for r in v if r["feasible"]}.get(n, next(r for r in v if r["plan"] == "NOOP")), c) for v in ss]))
    return per


def fixed_rows(states, per):
    out = {}
    for s, v in states.items():
        byp = {r["plan"]: r for r in v if r["feasible"]}
        out[s] = byp.get(per.get(ev.event(v[0]), "NOOP"), byp["NOOP"])
    return out


def regret_of(states, picked, c):
    return {s: ev.label(picked[s], c) - min(ev.label(r, c) for r in v if r["feasible"]) for s, v in states.items()}


def boot(d, q, n=4000, seed=0):
    d = np.asarray(d, float); rng = np.random.default_rng(seed)
    return [float(x) for x in np.quantile(d[rng.integers(0, len(d), (n, len(d)))].mean(1), q)]


def report(states, pred, cfg, w, fixed_per_c):
    """한 조합의 성적: 목적함수별 regret·선택·승자 일치, 고정 정책과의 paired 차이, 두 후보 차이 진단."""
    bat = sorted(s for s, v in states.items() if is_bat(v)); allk = sorted(states)
    out = dict(objectives={}, chosen={})
    for c in ev.C_SWAP:
        reg, info = ev.score(states, pred, cfg, w, c, 0.0)
        ch = choose(states, pred, cfg, w, c)
        fx = regret_of(states, fixed_rows(states, fixed_per_c[c]), c)
        o = dict(regret=ev.by_event(states, reg), **info,
                 battery_winner_agreement=sum(e["correct"] for e in info["battery_by_soc"].values()),
                 noop_picked_below_5pct=info["battery_by_soc"]["<5%"]["n"] - info["battery_by_soc"]["<5%"]["picked_swap"],
                 fault_replace_picked="%d/%d" % (info["picks"].get("fault", {}).get("Replace", 0),
                                                 sum(info["picks"].get("fault", {}).values())),
                 all_vs_fixed=ev.paired_ci(reg, fx, allk))
        if bat:
            o["battery_vs_fixed"] = ev.paired_ci(reg, fx, bat)
        out["objectives"][ev.oname(c)] = o; out["chosen"][ev.oname(c)] = ch; out.setdefault("_reg", {})[c] = reg
    d = ev.diagnose(states, pred, cfg, w)
    bc = [x for x in d["per_state"] if x["both_complete"] and x["event"].startswith("battery")]
    out["diff_diagnosis_both_complete"] = dict(
        d["both_candidates_complete"],
        rank_corr=float(np.corrcoef(*[np.argsort(np.argsort([x[k] for x in bc])) for k in ("cost_term", "true_diff")])[0, 1]) if len(bc) > 2 else None)
    return out


# ---- select: 학습 풀 교차검증 ---------------------------------------------------------------------
def select(rows, outdir):
    train = pool(rows, False); states = ev.group(train)
    cfg = evaluator.objective.load(); w = evaluator.w_E(cfg)
    fixed = {c: family_policy(states, c) for c in ev.C_SWAP}       # 학습 풀 전체에서 고른 고정 정책(표의 참고 줄)
    bat = sorted(s for s, v in states.items() if is_bat(v))
    res, brier_tab = {}, {}
    for rep in features.REPRESENTATIONS:
        pred = {v: {} for v in VARIANTS}; raw = {}
        for test in folds(train):
            tr = [r for r in train if r["state"] not in test]; te = [r for r in train if r["state"] in test]
            iso = iso_of(tr, oof_p(tr, rep))                       # 보정도 바깥 fold 의 학습 쪽에서만 맞춘다
            for v in VARIANTS:
                p, _ = predict(fit(tr, rep, v), te, rep)
                if v == "abs":
                    raw.update(p)
                pred[v].update(calibrate(iso, p))
        brier_tab[rep] = dict(raw=brier(train, raw), isotonic_nested=brier(train, pred["abs"]))
        for v in VARIANTS:
            res[key(v, rep)] = report(states, pred[v], cfg, w, fixed)
        print("select", rep, {v: round(res[key(v, rep)]["objectives"][ev.oname(JUDGE)]["regret"]["battery"]["mean"], 4) for v in VARIANTS}, flush=True)
    mean = {k: float(np.mean([r["_reg"][JUDGE][s] for s in bat])) for k, r in res.items()}
    cands = [key(v, rep) for v, rep in ORDER]
    best = min(cands, key=lambda k: (mean[k], cands.index(k)))
    vs_best = {k: ev.paired_ci(res[k]["_reg"][JUDGE], res[best]["_reg"][JUDGE], bat) for k in cands}
    chosen = next(k for k in cands if k == best or vs_best[k]["ci95"][0] <= 0 <= vs_best[k]["ci95"][1])
    fx = regret_of(states, fixed_rows(states, fixed[JUDGE]), JUDGE)
    out = dict(stage="select (training pool only, state-level %d-fold CV, isotonic nested, delta_p=0)" % K,
               n_train_states=len(states), n_train_rows=len(train), n_battery_states=len(bat),
               rule="min battery mean regret at c_swap=%s; simplest combo whose paired bootstrap 95%% CI vs the minimum contains 0" % JUDGE,
               simplicity_order=cands, battery_mean_regret_judge=mean, best_by_mean=best, vs_best=vs_best, chosen=chosen,
               fixed_policy_train=dict({ev.oname(c): fixed[c] for c in ev.C_SWAP},
                                       battery_mean_regret_judge=float(np.mean([fx[s] for s in bat]))),
               p_brier_train_cv=brier_tab,
               combos={k: {a: b for a, b in r.items() if a != "_reg"} for k, r in res.items()})
    json.dump(out, open(os.path.join(outdir, "selection.json"), "w"), ensure_ascii=False, indent=1)
    print("best by mean:", best, " chosen:", chosen)
    return out


# ---- 넘김 문턱 ------------------------------------------------------------------------------------
def scaler(Xtr):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        mu, sd = np.nanmean(Xtr, 0), np.nanstd(Xtr, 0)
    return np.where(np.isnan(mu), 0.0, mu), np.where(sd > 0, sd, 1.0), np.nanmin(Xtr, 0), np.nanmax(Xtr, 0)


def embed(Xm, sc):
    Z = (np.asarray(Xm, float) - sc[0]) / sc[1]; nan = np.isnan(Z)
    return np.hstack([np.where(nan, 0.0, Z), NAN_W * nan])


def nearest(Z, ref, mask=None):
    D = np.sqrt(((Z[:, None, :] - ref[None, :, :]) ** 2).sum(-1))
    if mask is not None:
        D = np.where(mask, D, np.inf)
    return D.min(1)


def handoff_fit(train, rep, iso, o):
    """문턱 둘을 학습 풀에서만 정한다. o = 학습 풀의 교차검증 p(보정 전), iso = 그것으로 맞춘 보정."""
    noop = [r for r in train if r["plan"] == "NOOP"]
    pn = {id(r): float(iso.predict([o[id(r)]["p"]])[0]) for r in noop}
    bad = [pn[id(r)] for r in noop if not r["complete"]]
    t_p = max(bad) if bad else 0.0                 # 통과 = p(NOOP) > t_p : 미완주한 학습 NOOP 을 하나도 안 통과시키는 최저
    Xt = np.array(X(train, rep), float); sc = scaler(Xt); Z = embed(Xt, sc)
    st = np.array([r["state"] for r in train])
    loo = nearest(Z, Z, st[:, None] != st[None, :])
    return dict(noop_sufficient=dict(threshold=t_p, rule="pass iff calibrated p(NOOP) > threshold; threshold = max calibrated CV p(NOOP) over training states whose NOOP did not complete",
                                     train_2x2=two_by_two([(pn[id(r)] > t_p, r["complete"]) for r in noop]),
                                     train_levels=sorted({round(x, 6) for x in pn.values()})),
                out_of_range=dict(threshold=float(loo.max()), nan_weight=NAN_W,
                                  rule="row is out of range iff distance to nearest training row > threshold; z-scored features (training mean/sd, constant features sd=1), unmeasured -> 0 plus an indicator column weighted nan_weight; threshold = max leave-one-state-out nearest distance in the training pool",
                                  train_loo_quantiles=[float(x) for x in np.quantile(loo, (.5, .9, .99, 1.0))])), sc, Z


def two_by_two(pairs):
    t = {"pass&complete": 0, "pass&incomplete": 0, "fail&complete": 0, "fail&incomplete": 0}
    for p, c in pairs:
        t["%s&%s" % ("pass" if p else "fail", "complete" if c else "incomplete")] += 1
    return t


def handoff_apply(thr, sc, Z, rep, rows, pred_cal, chosen):
    """rows 의 상태마다: NOOP 충분 판정 × 실제 NOOP 완주, 그리고 고른 후보·모든 후보의 범위 밖 여부."""
    states = ev.group(rows) if len({r["state"] for r in rows}) < len(rows) else {r["state"]: [r] for r in rows}
    t_p, t_d = thr["noop_sufficient"]["threshold"], thr["out_of_range"]["threshold"]
    Xr = np.array(X(rows, rep), float); dist = dict(zip(map(id, rows), nearest(embed(Xr, sc), Z)))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        outside = dict(zip(map(id, rows), ((Xr < sc[2]) | (Xr > sc[3])).sum(1)))
    pairs, far_c, far_any, rng_c, per = [], 0, 0, 0, {}
    for s, v in states.items():
        n = next(r for r in v if r["plan"] == "NOOP"); c = next((r for r in v if r["plan"] == chosen.get(s)), n)
        pairs.append((pred_cal[id(n)]["p"] > t_p, n["complete"]))
        far_c += dist[id(c)] > t_d; far_any += any(dist[id(r)] > t_d for r in v); rng_c += outside[id(c)] > 0
        per[s] = dict(p_noop=pred_cal[id(n)]["p"], noop_sufficient=bool(pred_cal[id(n)]["p"] > t_p), noop_complete=bool(n["complete"]),
                      dist_chosen=float(dist[id(c)]), out_of_range=bool(dist[id(c)] > t_d), n_features_outside_train_range=int(outside[id(c)]))
    return dict(n_states=len(states), noop_sufficient_2x2=two_by_two(pairs),
                out_of_range_chosen=int(far_c), out_of_range_any_candidate=int(far_any),
                chosen_with_a_feature_outside_train_range=int(rng_c), per_state=per)


# ---- confirm / holdout 공통 ------------------------------------------------------------------------
def evaluate(train, test, combos, primary, thr=None):
    cfg = evaluator.objective.load(); w = evaluator.w_E(cfg)
    tr_states, te_states = ev.group(train), ev.group(test)
    assert not set(tr_states) & set(te_states) and not {r["meta"]["seed"] for r in train} & {r["meta"]["seed"] for r in test}
    fixed = {c: family_policy(tr_states, c) for c in ev.C_SWAP}
    out = dict(n_train_states=len(tr_states), n_train_rows=len(train), n_test_states=len(te_states), n_test_rows=len(test),
               fixed_policy_chosen_on_train={ev.oname(c): fixed[c] for c in ev.C_SWAP}, baselines={}, combos={}, p_brier_test={})
    for c in ev.C_SWAP:
        b = {"fixed per event family (chosen on train)": regret_of(te_states, fixed_rows(te_states, fixed[c]), c)}
        for n in ("NOOP", "SwapBattery", "Replace"):
            b["always " + n] = regret_of(te_states, fixed_rows(te_states, {f: n for f in fixed[c]}), c)
        out["baselines"][ev.oname(c)] = {k: ev.by_event(te_states, v) for k, v in b.items()}
    cache = {}
    for v, rep in combos:
        if rep not in cache:
            o = oof_p(train, rep); cache[rep] = (o, iso_of(train, o))
        o, iso = cache[rep]
        m = fit(train, rep, v); raw, cold = predict(m, test, rep); cal = calibrate(iso, raw)
        r = report(te_states, cal, cfg, w, fixed); reg = r.pop("_reg")
        r["cold"] = cold; r["n_diff_pairs"] = getattr(m, "n_pairs", None)
        out["combos"][key(v, rep)] = r
        out["p_brier_test"][rep] = dict(raw=brier(test, raw), isotonic=brier(test, cal))
        if (v, rep) == primary:
            ch = r["chosen"][ev.oname(JUDGE)]
            if thr is None:
                thr, sc, Z = handoff_fit(train, rep, iso, o)
            else:
                thr2, sc, Z = handoff_fit(train, rep, iso, o)
                assert abs(thr2["noop_sufficient"]["threshold"] - thr["noop_sufficient"]["threshold"]) < 1e-12 and \
                    abs(thr2["out_of_range"]["threshold"] - thr["out_of_range"]["threshold"]) < 1e-9, "동결한 문턱이 재계산과 다르다"
            out["handoff"] = dict(thresholds=thr, test=handoff_apply(thr, sc, Z, rep, test, cal, ch))
            out["_primary"] = dict(reg=reg, cal=cal, chosen=ch, sc=sc, Z=Z, iso=iso, model=m, fixed=fixed, thr=thr)
    return out


def confirm(rows, outdir):
    sel = json.load(open(os.path.join(outdir, "selection.json")))
    rep, v = sel["chosen"].split("|"); primary = (v, rep)
    train, val = pool(rows, False), pool(rows, True)
    out = evaluate(train, val, [(v, r) for v in VARIANTS for r in features.REPRESENTATIONS], primary)
    P = out.pop("_primary")
    out = dict(stage="validation confirmation (nothing re-chosen here; only %s was selected, the other combos are shown for comparison and were not used to choose)" % sel["chosen"],
               primary=sel["chosen"], **out)
    # 차이 학습이 선택을 바꾼 상태 수 (표현별, 목적함수별)
    out["diff_changes_choice"] = {rp: {o: sum(a != out["combos"][key("abs+diff", rp)]["chosen"][o][s] for s, a in ch.items())
                                       for o, ch in out["combos"][key("abs", rp)]["chosen"].items()} for rp in features.REPRESENTATIONS}
    # 구역 판(다른 세션의 확인 판)의 관측 파일: 파일만 읽어 문턱에 댄다
    try:
        import build_dataset
        z = [r for r in build_dataset.rows_of(os.path.join("results", "recovery-v3", "planfmt-20261007T1000"))
             if r["obs_path"] and not r["ood"].get("kind") in ("battery", "fault")]
        for r in z:
            r["obs"] = json.load(open(os.path.join(ROOT, r["obs_path"])))
        zp, _ = predict(P["model"], z, rep); zc = calibrate(P["iso"], zp)
        out["handoff"]["zone_files"] = dict(source="results/recovery-v3/planfmt-20261007T1000 (read only, 0 runs)",
                                            **handoff_apply(P["thr"], P["sc"], P["Z"], rep, z, zc, {}))
    except Exception as e:                       # 못 읽으면 "미실행"으로 남긴다(조용히 넘기지 않는다)
        out["handoff"]["zone_files"] = dict(status="not run", error=repr(e))
    json.dump(out, open(os.path.join(outdir, "validation_confirm.json"), "w"), ensure_ascii=False, indent=1)
    json.dump(out["handoff"]["thresholds"], open(os.path.join(outdir, "handoff_thresholds.json"), "w"), ensure_ascii=False, indent=1)
    j = out["combos"][sel["chosen"]]["objectives"][ev.oname(JUDGE)]
    print("confirm", sel["chosen"], "battery", j["regret"]["battery"], "vs fixed", j["battery_vs_fixed"], "fault", j["fault_replace_picked"])
    return out


def holdout(train_rows, hold_rows, freeze, out_path):
    """동결한 것을 한 번 적용한다. 다시 맞추는 것은 동결한 학습 자료·하이퍼파라미터의 결정적 재적합뿐이다."""
    fr = json.load(open(freeze))
    for f, h in fr["code_sha256"].items():          # 동결 뒤에 바뀐 파일이 있으면 열지 않는다
        assert sha(os.path.join(ROOT, f)) == h, "동결 뒤에 바뀐 파일: " + f
    assert sha(sys.argv[2]) == fr["train"]["sha256"], "학습 자료가 동결한 것과 다르다"
    rep, v = fr["evaluator"]["combo"].split("|"); primary = (v, rep)
    train, test = pool(train_rows, False), pool(hold_rows, True)
    assert all(r["meta"]["family"].startswith("holdout|") for r in test) and len(train) == fr["train"]["rows"]
    out = evaluate(train, test, [primary] + [(v2, r) for v2 in ("abs", "abs+diff") for r in features.REPRESENTATIONS if (v2, r) != primary],
                   primary, thr=fr["handoff_thresholds"])
    P = out.pop("_primary"); states = ev.group(test); allk = sorted(states)
    fxr = fixed_rows(states, P["fixed"][JUDGE]); fx = regret_of(states, fxr, JUDGE)
    d = [P["reg"][JUDGE][s] - fx[s] for s in allk]
    comp = [float(next(r for r in states[s] if r["plan"] == P["chosen"][s])["complete"]) - float(fxr[s]["complete"]) for s in allk]
    B = fr["judgement"]["bootstrap"]
    lo, ub = boot(d, [.025, .975], B["n"], B["seed"]); lb = boot(comp, [.05], B["n"], B["seed"])[0]
    bat = {s: v for s, v in states.items() if is_bat(v)}
    wins = {"NOOP": 0, "SwapBattery": 0, "tie": 0}
    for s, vv in bat.items():
        a = {r["plan"]: ev.label(r, JUDGE) for r in vv}
        wins["tie" if a["NOOP"] == a["SwapBattery"] else min(a, key=a.get)] += 1
    enough = wins["NOOP"] >= 5 and wins["SwapBattery"] >= 5 and wins["NOOP"] + wins["SwapBattery"] >= 15
    verdict = "우위" if (ub < 0 and lb >= -0.05) else ("우위 아님" if (lo > 0 or lb < -0.05) else "판정 불가")
    out = dict(stage="holdout, evaluated once with the frozen evaluator", primary=fr["evaluator"]["combo"],
               judgement=dict(objective=ev.oname(JUDGE), n_states=len(allk), mean_regret_evaluator=float(np.mean([P["reg"][JUDGE][s] for s in allk])),
                              mean_regret_fixed=float(np.mean([fx[s] for s in allk])), mean_diff=float(np.mean(d)),
                              regret_diff_one_sided_97_5_upper=ub, regret_diff_one_sided_2_5_lower=lo, completion_diff_mean=float(np.mean(comp)),
                              completion_diff_one_sided_95_lower=lb, verdict=verdict,
                              n_catastrophic=int(sum(P["reg"][JUDGE][s] > 1000 for s in allk)),
                              battery_true_winners=wins, enough_evidence_for_state_dependent_claim=bool(enough)), **out)
    json.dump(out, open(out_path, "w"), ensure_ascii=False, indent=1)
    print(json.dumps(out["judgement"], ensure_ascii=False, indent=1))
    return out


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "select":
        select(load(sys.argv[2]), sys.argv[3])
    elif cmd == "confirm":
        confirm(load(sys.argv[2]), sys.argv[3])
    elif cmd == "holdout":
        holdout(load(sys.argv[2]), load(sys.argv[3]), sys.argv[4], sys.argv[5])
    else:
        raise SystemExit(__doc__)
