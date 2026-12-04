"""학습 풀로 맞추고 validation 풀로 성적표를 낸다 (recovery-v3, day3).

    .venv/bin/python tools/recovery/eval_validation.py <dataset.jsonl> <out.json>

dataset.jsonl 은 build_dataset.py 의 출력이다. `meta.family` 가 "val|" 로 시작하는 상태가 validation 이고
나머지가 학습이다. validation 행은 fit·보정 어디에도 들어가지 않는다(코드에서 단언한다).

내는 것
  labels       묶음별 범위, 미완주 행 분포, validation 의 충전량 구간 × c_swap 승자 표
  diagnosis    후보 간 예측 p 차이와 그것이 Jhat 차이에서 차지하는 몫(상태별), 학습 OOF 와 validation 둘 다
  scores       표현(F0·F1·F2) × p 변형(raw·isotonic) × delta_p grid × 목적함수(J_base, c_swap 0.5/1.0/2.0)
  baselines    언제나 한 행동, 사건 계열별 최선 고정 행동(학습 풀에서 고른 것 / validation 에서 고른 것)

선택은 언제나 selector.select = feasible 집합 위 argmin Jhat(+알려진 자원 비용) 이고, 달라지는 자리는
deadband 하나다. p 보정(isotonic)은 Jhat 의 p 를 더 정확한 확률로 바꾸는 것이라 규칙이 아니다.
🔴 delta_p 를 validation 으로 고른 뒤 같은 validation 성적을 최종 성능이라 부르지 않는다: `tuned_on_validation`
   표시가 붙고, 반쪽에서 고르고 다른 반쪽에서 재는 `crossfit` 값을 옆에 낸다. holdout(31001~)은 읽지 않는다.
"""
import json, os, sys
import numpy as np
from sklearn.isotonic import IsotonicRegression

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("CB_ROOT") or os.path.normpath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "src", "decision", "recovery"))
sys.path.insert(0, HERE)
import features, evaluator, selector   # noqa: E402

K = 5
C_SWAP = (None, "0.5", "1.0", "2.0")
C_REPLACE = 6.0
DECLARED = {"NOOP": (0, 0), "SwapBattery": (1, 0), "Replace": (0, 1)}
SOC_BINS = ((0.05, "<5%"), (0.10, "5-10%"), (0.20, "10-20%"), (9.0, ">=20%"))
HEADS = ("p", "Ts", "Es", "Uf", "Tf")
oname = lambda c: "J_base" if c is None else "J_resource(c_swap=%s)" % c


def label(r, c):
    return r["J_base"] if c is None else r["J_base"] + float(c) * r["n_battery_swaps"] + C_REPLACE * r["n_robot_replacements"]


def cost(plan, c):
    return 0.0 if c is None else float(c) * DECLARED[plan][0] + C_REPLACE * DECLARED[plan][1]


def event(r):                      # 기준선·표 묶기에만 쓴다(표현 인코더는 안 읽는다)
    return r["meta"]["family"].replace("val|", "").replace("train|", "")


def soc_bin(v):
    return next(n for hi, n in SOC_BINS if v < hi)


def group(rows):
    st = {}
    for r in rows:
        st.setdefault(r["state"], []).append(r)
    return {s: v for s, v in st.items() if len(v) > 1}


def stats(x):
    x = np.asarray(x, float)
    return dict(mean=float(x.mean()), median=float(np.median(x)), max=float(x.max()),
                n_nonzero=int((x > 1e-9).sum()), n_catastrophic=int((x > 1000).sum()), n=int(len(x)))


def labels_section(train, val):
    out = dict(bundles={}, incomplete={}, val_swap_wins_by_c_swap_and_soc={}, val_fault_replace_wins=None)
    for name, rows in (("train", train), ("validation", val)):
        b = {}
        for r in rows:
            k = "%s | %s" % (r["run"].rstrip("/").split("/")[-1], r["meta"]["family"])
            e = b.setdefault(k, dict(states=set(), soc={}, seeds=[]))
            e["states"].add(r["state"]); e["seeds"].append(r["meta"]["seed"])
            if "battery" in k and r["focus_soc"] is not None:
                e["soc"][r["state"]] = r["focus_soc"]
        out["bundles"][name] = {k: dict(states=len(e["states"]), seeds=[min(e["seeds"]), max(e["seeds"])],
                                        soc_range=[min(e["soc"].values()), max(e["soc"].values())] if e["soc"] else None,
                                        soc_bins={n: sum(soc_bin(x) == n for x in e["soc"].values())
                                                  for _, n in SOC_BINS} if e["soc"] else None)
                                for k, e in sorted(b.items())}
        inc = {}
        for r in rows:
            k = "%s | %s | %s" % (event(r).split("|")[0], r["plan"],
                                  soc_bin(r["focus_soc"]) if "battery" in event(r) else "-")
            e = inc.setdefault(k, [0, 0]); e[1] += 1; e[0] += not r["complete"]
        out["incomplete"][name] = dict(rows=len(rows), incomplete_rows=sum(not r["complete"] for r in rows),
                                       by_event_plan_soc={k: "%d/%d" % tuple(v) for k, v in sorted(inc.items())})
    vs = group(val)
    for c in (None, "0.5", "1.0", "2.0", "3.0"):
        tab = {n: [0, 0] for _, n in SOC_BINS}
        for s, v in vs.items():
            a = {r["plan"]: r for r in v}
            if "SwapBattery" not in a:
                continue
            lab = (lambda r: r["J_base"]) if c is None else (lambda r: r["J_base"] + float(c) * r["n_battery_swaps"])
            b = soc_bin(a["NOOP"]["focus_soc"]); tab[b][1] += 1
            tab[b][0] += lab(a["SwapBattery"]) < lab(a["NOOP"])
        out["val_swap_wins_by_c_swap_and_soc"]["0.0" if c is None else c] = {b: "%d/%d" % tuple(v) for b, v in tab.items()}
    fl = [{r["plan"]: r for r in v} for v in vs.values() if any(r["plan"] == "Replace" for r in v)]
    out["val_fault_replace_wins"] = dict(
        n=len(fl), replace_wins=sum(a["Replace"]["J_base"] + C_REPLACE < a["NOOP"]["J_base"] for a in fl),
        noop_incomplete=sum(not a["NOOP"]["complete"] for a in fl),
        min_gap=min((a["NOOP"]["J_base"] - a["Replace"]["J_base"] for a in fl), default=None))
    return out


def fit_predict(tr, te, rep):
    X = lambda rows: [features.encode(r, r["plan"], rep)[1] for r in rows]
    m = evaluator.MultiHead().fit(X(tr), tr)
    p = m.predict(X(te))
    return [{k: float(p[k][i]) for k in HEADS} for i in range(len(te))], m.cold


def oof(train, rep):
    st = sorted(group(train)); rng = np.random.default_rng(0); rng.shuffle(st)
    pred = {}
    for i in range(K):
        test = set(st[i::K])
        tr = [r for r in train if r["state"] not in test]; te = [r for r in train if r["state"] in test]
        ps, _ = fit_predict(tr, te, rep)
        pred.update({id(r): p for r, p in zip(te, ps)})
    return pred


def diagnose(states, pred, cfg, w):
    """두 후보 상태마다 Jhat(a)-Jhat(b) = dp*(S-F 평균) + [pbar*dS + (1-pbar)*dF] 로 정확히 쪼갠다."""
    per = []
    for s, v in states.items():
        if len(v) != 2:
            continue
        a, b = sorted(v, key=lambda r: r["plan"] == "NOOP")      # b = NOOP
        pa, pb = pred[id(a)], pred[id(b)]
        S = lambda p: p["Ts"] + w * p["Es"]
        F = lambda p: cfg["C_fail"] + cfg["C_unclosed"] * p["Uf"] + cfg["tie_eps"] * p["Tf"]
        dp = pa["p"] - pb["p"]; pbar = (pa["p"] + pb["p"]) / 2
        p_term = dp * ((S(pa) + S(pb)) / 2 - (F(pa) + F(pb)) / 2)
        c_term = pbar * (S(pa) - S(pb)) + (1 - pbar) * (F(pa) - F(pb))
        true = a["J_base"] - b["J_base"]
        per.append(dict(state=s, event=event(a), other=a["plan"], soc=a["focus_soc"],
                        both_complete=bool(a["complete"] and b["complete"]),
                        p_other=pa["p"], p_noop=pb["p"], dp=dp, p_term=p_term, cost_term=c_term,
                        jhat_diff=p_term + c_term, true_diff=true,
                        p_share=abs(p_term) / (abs(p_term) + abs(c_term) + 1e-12)))
    bc = [d for d in per if d["both_complete"]]
    def summ(ds):
        if not ds:
            return dict(n=0)
        ad = np.abs([d["dp"] for d in ds]); pt = np.abs([d["p_term"] for d in ds]); ct = np.abs([d["cost_term"] for d in ds])
        tr = np.abs([d["true_diff"] for d in ds])
        return dict(n=len(ds), abs_dp_median=float(np.median(ad)), abs_dp_p90=float(np.quantile(ad, .9)), abs_dp_max=float(ad.max()),
                    abs_p_term_median=float(np.median(pt)), abs_cost_term_median=float(np.median(ct)),
                    abs_true_diff_median=float(np.median(tr)),
                    cost_term_abs_err_median=float(np.median([abs(d["cost_term"] - d["true_diff"]) for d in ds])),
                    p_share_median=float(np.median([d["p_share"] for d in ds])),
                    n_p_term_dominates=int(sum(d["p_share"] > .5 for d in ds)),
                    # p 항이 순위를 뒤집은 상태: 비용 항만 봤으면 다른 후보였다
                    n_sign_set_by_p_term=int(sum(np.sign(d["jhat_diff"]) != np.sign(d["cost_term"]) for d in ds)),
                    n_raw_sign_right=int(sum(np.sign(d["jhat_diff"]) == np.sign(d["true_diff"]) for d in ds)),
                    n_cost_term_sign_right=int(sum(np.sign(d["cost_term"]) == np.sign(d["true_diff"]) for d in ds)))
    return dict(all_two_candidate_states=summ(per), both_candidates_complete=summ(bc),
                not_both_complete=summ([d for d in per if not d["both_complete"]]), per_state=per)


def score(states, pred, cfg, w, c, dp):
    best = {s: min(label(r, c) for r in v if r["feasible"]) for s, v in states.items()}
    reg, picks, conf, n_raw, n_feas, n_db = {}, {}, {}, 0, 0, 0
    bysoc = {n: dict(n=0, picked_swap=0, true_swap=0, correct=0) for _, n in SOC_BINS}
    for s, v in states.items():
        cands = [dict(name=r["plan"], feasible=r["premise"], cost=cost(r["plan"], c),
                      **{k: pred[id(r)][k] for k in HEADS}) for r in v]
        rc = selector.select(cands, cfg, w, delta_p=dp)
        ch = next(r for r in v if r["plan"] == rc["chosen"])
        reg[s] = label(ch, c) - best[s]
        ev = event(ch).split("|")[0]
        picks.setdefault(ev, {}).setdefault(rc["chosen"], 0); picks[ev][rc["chosen"]] += 1
        win = min((r for r in v if r["feasible"]), key=lambda r: (label(r, c), r["plan"]))["plan"]
        k = "%s: true %s -> picked %s" % (ev, win, rc["chosen"]); conf[k] = conf.get(k, 0) + 1
        if ev == "battery":
            e = bysoc[soc_bin(ch["focus_soc"])]; e["n"] += 1; e["picked_swap"] += rc["chosen"] == "SwapBattery"
            e["true_swap"] += win == "SwapBattery"; e["correct"] += rc["chosen"] == win
        n_raw += rc["differs_from_raw_argmin"]; n_feas += rc["differs_by_feasibility"]; n_db += rc["differs_by_deadband"]
    return reg, dict(picks=picks, confusion=dict(sorted(conf.items())), battery_by_soc=bysoc, differs_from_raw_argmin=int(n_raw),
                     differs_by_feasibility=int(n_feas), differs_by_deadband=int(n_db))


def by_event(states, reg):
    out = {"all": stats(list(reg.values()))}
    for ev in ("battery", "fault"):
        x = [reg[s] for s, v in states.items() if event(v[0]).startswith(ev)]
        if x:
            out[ev] = stats(x)
    return out


def paired_ci(a, b, keys, n=4000):
    d = np.array([a[k] - b[k] for k in keys]); rng = np.random.default_rng(0)
    m = d[rng.integers(0, len(d), (n, len(d)))].mean(1)
    return dict(mean_diff=float(d.mean()), ci95=[float(np.quantile(m, .025)), float(np.quantile(m, .975))],
                n_better=int((d < -1e-9).sum()), n_worse=int((d > 1e-9).sum()), n_same=int((np.abs(d) <= 1e-9).sum()))


def run(rows):
    val = [r for r in rows if r["meta"]["family"].startswith("val|")]
    train = [r for r in rows if not r["meta"]["family"].startswith("val|")]
    train = [r for r in train if r.get("obs") is not None]           # 관측 있는 것만 (결정 4)
    assert not {r["state"] for r in val} & {r["state"] for r in train}
    assert not {r["meta"]["seed"] for r in val} & {r["meta"]["seed"] for r in train}
    tr_states, va_states = group(train), group(val)
    train = [r for v in tr_states.values() for r in v]; val = [r for v in va_states.values() for r in v]
    cfg = evaluator.objective.load(); w = evaluator.w_E(cfg)
    out = dict(status="small_sample_validation (delta_p tuned on validation is not final performance; holdout untouched)",
               n_train_states=len(tr_states), n_train_rows=len(train), n_val_states=len(va_states), n_val_rows=len(val),
               f2_estimator=features.F2_EST, labels=labels_section(train, val), baselines={}, arms={})
    bat = [s for s, v in va_states.items() if event(v[0]).startswith("battery")]

    # ---- 기준선 ----
    base_reg = {}
    for c in C_SWAP:
        best = {s: min(label(r, c) for r in v if r["feasible"]) for s, v in va_states.items()}
        def fixed(policy):
            reg = {}
            for s, v in va_states.items():
                byp = {r["plan"]: r for r in v if r["feasible"]}
                reg[s] = label(byp.get(policy(v[0]), byp["NOOP"]), c) - best[s]
            return reg
        def per_family(states):
            per = {}
            for f in {event(v[0]) for v in states.values()}:
                ss = [v for v in states.values() if event(v[0]) == f]
                per[f] = min(("NOOP", "SwapBattery", "Replace"), key=lambda n: np.mean(
                    [label({r["plan"]: r for r in v if r["feasible"]}.get(n, next(r for r in v if r["plan"] == "NOOP")), c) for v in ss]))
            return per
        ptr, pva = per_family(tr_states), per_family(va_states)
        b = {"always " + n: fixed(lambda r, n=n: n) for n in ("NOOP", "SwapBattery", "Replace")}
        b["best fixed per event family, chosen on train (uses the event label)"] = fixed(lambda r: ptr.get(event(r), "NOOP"))
        b["best fixed per event family, chosen on validation (hindsight)"] = fixed(lambda r: pva[event(r)])
        base_reg[c] = b["best fixed per event family, chosen on train (uses the event label)"]
        out["baselines"][oname(c)] = dict({k: by_event(va_states, v) for k, v in b.items()},
                                          _per_family_choice_train=ptr, _per_family_choice_validation=pva)

    # ---- 표현 arm ----
    for rep in features.REPRESENTATIONS:
        raw, cold = fit_predict(train, val, rep)
        raw = {id(r): p for r, p in zip(val, raw)}
        o = oof(train, rep)
        iso = IsotonicRegression(y_min=0.0, y_max=1.0, out_of_bounds="clip").fit(
            [o[id(r)]["p"] for r in train], [float(r["complete"]) for r in train])
        cal = {k: dict(v, p=float(iso.predict([v["p"]])[0])) for k, v in raw.items()}
        comp = np.array([r["complete"] for r in val], float)
        arm = dict(n_features=len(features.encode(val[0], val[0]["plan"], rep)[0]), cold_start_heads=cold,
                   p_brier_val=dict(raw=float(np.mean((np.array([raw[id(r)]["p"] for r in val]) - comp) ** 2)),
                                    isotonic=float(np.mean((np.array([cal[id(r)]["p"] for r in val]) - comp) ** 2))),
                   isotonic_distinct_levels=int(len(set(np.round(iso.predict(np.linspace(0, 1, 2001)), 9)))),
                   head_error_val=dict(
                       Ts_mae_complete=float(np.mean([abs(raw[id(r)]["Ts"] - r["makespan"]) for r in val if r["complete"]])),
                       Es_mae_complete=float(np.mean([abs(raw[id(r)]["Es"] - r["energy_J"]) for r in val if r["complete"]]))),
                   diagnosis=dict(train_oof=diagnose(tr_states, o, cfg, w), validation_raw=diagnose(va_states, raw, cfg, w),
                                  validation_isotonic=diagnose(va_states, cal, cfg, w)),
                   objectives={})
        halves = [set(sorted(va_states)[0::2]), set(sorted(va_states)[1::2])]
        for c in C_SWAP:
            ob = {}
            for pv, pred in (("raw", raw), ("isotonic", cal)):
                grid, regs = {}, {}
                for dp in selector.DELTA_P_GRID:
                    reg, info = score(va_states, pred, cfg, w, c, dp)
                    regs[dp] = reg
                    grid[str(dp)] = dict(regret=by_event(va_states, reg), **info,
                                         battery_vs_fixed_per_family=paired_ci(reg, base_reg[c], bat),
                                         all_vs_fixed_per_family=paired_ci(reg, base_reg[c], sorted(va_states)))
                mean = lambda dp, ss: np.mean([regs[dp][s] for s in ss])
                pick = lambda ss: min(selector.DELTA_P_GRID, key=lambda dp: (mean(dp, ss), dp))
                d_all = pick(sorted(va_states))
                cross = {s: regs[pick(sorted(halves[1 - i]))][s] for i in (0, 1) for s in halves[i]}
                ob[pv] = dict(grid=grid, tuned_on_validation=dict(delta_p=d_all, mean_regret=float(mean(d_all, sorted(va_states)))),
                              crossfit=dict(delta_p_per_half=[pick(sorted(halves[1])), pick(sorted(halves[0]))],
                                            regret=by_event(va_states, cross),
                                            battery_vs_fixed_per_family=paired_ci(cross, base_reg[c], bat)))
            arm["objectives"][oname(c)] = ob
        out["arms"][rep] = arm
    return out


if __name__ == "__main__":
    rows = [json.loads(l) for l in open(sys.argv[1])]
    for r in rows:
        r["obs"] = json.load(open(os.path.join(ROOT, r["obs_path"]))) if r.get("obs_path") else None
    res = run(rows)
    json.dump(res, open(sys.argv[2], "w"), ensure_ascii=False, indent=1)
    print("train %d states / validation %d states" % (res["n_train_states"], res["n_val_states"]))
    for o, b in res["baselines"].items():
        print(o)
        for k, v in b.items():
            k.startswith("_") or print("   %-66s all %9.3f  battery %7.3f" % (k[:66], v["all"]["mean"], v.get("battery", {}).get("mean", float("nan"))))
        for rep, a in res["arms"].items():
            for pv, x in a["objectives"][o].items():
                t = x["tuned_on_validation"]; g = x["grid"]; cf = x["crossfit"]
                print("   %s %-8s d=0: all %8.3f bat %6.3f | best d=%s all %8.3f | crossfit all %8.3f bat %6.3f  picks(bat,d=0) %s" % (
                    rep, pv, g["0.0"]["regret"]["all"]["mean"], g["0.0"]["regret"].get("battery", {}).get("mean", float("nan")),
                    t["delta_p"], t["mean_regret"], cf["regret"]["all"]["mean"],
                    cf["regret"].get("battery", {}).get("mean", float("nan")), g["0.0"]["picks"].get("battery")))
    print("status:", res["status"])
