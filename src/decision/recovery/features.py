"""encode(record, plan, representation) -> (names, vector, coverage)   (계획 2026-10-05 §6·§8)

  F0  기존 표현: 상태 서술자 6 + 행동 ψ 10 + 교차 6 (surrogate_features.build_features 그대로).
  F1  F0 + 종류 무관 global 요약: recovery-observation/1 의 작업·자원·제약을 fleet 전체로 요약한 값.
      대상(focus) 한 대의 값은 F2 의 몫이라 여기 넣지 않는다.
  F2  F1 + 대상(focus)·공급 로봇 중심 관계: 대상의 충전 여유, 그 로봇이 쥔 열린 작업과 그 뒤에 매달린 작업,
      가장 가까운 예비 로봇까지의 거리와 그 배터리 재고, 대상의 현재 단계. `*_est` 는 추정값이다(F2_EST).

읽지 않는 것: 사건 이름(`metadata`, `ood.kind`), 시드, 원본 ID 문자열, plan 이름 자체.
plan 은 ψ(그 행동이 물리적으로 무엇을 하는가)로만 들어간다. 못 잰 값은 nan 이고 coverage 에 남는다.
각 global 필드가 J 또는 전이에 닿는 이유는 `observation_field_sources.json` 의 `f1` 항목에 있다.
"""
import math, os, sys
import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.environ.get("CB_ROOT", os.path.join(_HERE, "..", "..", ".."))
for d in ("core", "surrogate"):
    sys.path.insert(0, os.path.join(_ROOT, "src", "decision", d))
import action_registry                      # noqa: E402
from surrogate_features import build_features   # noqa: E402

REPRESENTATIONS = ("F0", "F1", "F2")
# 기존 학습 행 계약(tools/selfimprove/rows.py 의 SURRO_FIELDS·_NONE_AS)과 같은 규약
_FIELDS = ("severity", "soc", "zone_overlap", "agent_pending", "n_active", "spare_count",
           "closed_at_fire", "total_nodes", "progress", "zone_nav_blocked", "zone_nav_downstream")
_NONE_AS = {"soc": math.nan, "zone_overlap": -1.0, "zone_nav_blocked": -1.0, "zone_nav_downstream": -1.0}
_MACRO_ID = {v: k for k, v in action_registry.MACRO_NAME.items()}

F1_GLOBAL = ("g_soc_min", "g_soc_mean", "g_soc_depletion_weighted_work", "g_faulted_frac",
             "g_work_on_faulted", "g_usable_frac", "g_spare_robots", "g_spare_batteries",
             "g_active_per_fleet", "g_remaining_frac", "g_pending_per_fleet", "g_pending_max_share",
             "g_energy_so_far_ref", "g_blocked_goals")


def f0(ood, plan):
    row = {k: (_NONE_AS.get(k, 0.0) if ood.get(k) is None else float(ood[k])) for k in _FIELDS}
    row["macro"] = _MACRO_ID[plan]          # ψ 조회용. 모르는 plan 은 KeyError (NOOP 으로 안 무너뜨린다)
    X = build_features([row])
    return list(X.columns), [float(v) for v in X.values[0]]


def f1_global(obs, E_ref):
    cov = {}
    fleet = [r for r in obs["resources"] if r["role"] == "fleet"]
    n = max(len(fleet), 1)
    soc = np.array([r["soc"] for r in fleet], float)
    pend = np.array([r["pending_work"] for r in fleet], float)
    flt = np.array([bool(r["faulted"]) for r in fleet])
    tot = pend.sum()
    g = obs["global"]
    stock = [r["spare_batteries"] for r in obs["resources"] if r.get("spare_batteries") is not None]
    e = obs["clock"].get("energy_so_far_J")
    out = dict(
        g_soc_min=soc.min() if len(soc) else math.nan,
        g_soc_mean=soc.mean() if len(soc) else math.nan,
        g_soc_depletion_weighted_work=float(((1 - soc) * pend).sum() / tot) if tot > 0 else 0.0,
        g_faulted_frac=flt.sum() / n,
        g_work_on_faulted=float(pend[flt].sum() / tot) if tot > 0 else 0.0,
        g_usable_frac=g["usable_fleet"] / n,
        g_spare_robots=float(g["spare_count"]),
        g_spare_batteries=float(sum(stock)) if stock else math.nan,
        g_active_per_fleet=g["active_tasks"] / n,
        g_remaining_frac=1.0 - g["closed"] / max(g["total"], 1),
        g_pending_per_fleet=tot / n,
        g_pending_max_share=float(pend.max() / tot) if tot > 0 else 0.0,
        g_energy_so_far_ref=math.nan if e is None else e / E_ref,
        g_blocked_goals=math.nan if g.get("blocked_goals") is None else float(g["blocked_goals"]))
    for k, v in out.items():
        if isinstance(v, float) and math.isnan(v):
            cov[k] = "unmeasured"
    return [float(out[k]) for k in F1_GLOBAL], cov


# ---- F2: focus 중심 관계 -------------------------------------------------------------------------
# 추정에 쓰는 가정. 관측에 실리지 않는 엔진 설정이라 여기 상수로 두고 version 으로 묶는다(바뀌면 올린다).
# 선택 규칙이 아니다 — 평가기의 입력을 만드는 동역학 근사이고, 고르는 것은 여전히 argmin Jhat 다.
F2_EST = dict(version="f2-est/1", stall_soc=0.05, derate_hi=0.5, derate_min=0.35, soc0=1.0)
F2_STAGES = ("approach", "carrying", "waiting", "forming", "depositing")   # 그 밖(idle 등)은 전부 0
F2_FOCUS = ("f2_soc", "f2_faulted", "f2_pending", "f2_owned_open", "f2_owned_active", "f2_team_max",
            "f2_downstream", "f2_downstream_frac", "f2_drain_per_task_est", "f2_charge_margin_est",
            "f2_speed_factor_est", "f2_slow_exposure_est", "f2_supplier_dist", "f2_supplier_stock",
            "f2_usable_spares") + tuple("f2_stage_" + s for s in F2_STAGES)


def _speed_est(soc):
    e = F2_EST
    if soc <= e["stall_soc"]:
        return 0.0
    if soc >= e["derate_hi"]:
        return 1.0
    return e["derate_min"] + (1 - e["derate_min"]) * (soc - e["stall_soc"]) / (e["derate_hi"] - e["stall_soc"])


def f2_focus(obs):
    """대상(obs["focus"])과 그 주변만 읽는다. ID 는 일치 비교에만 쓰고 값으로 쓰지 않는다."""
    nan = math.nan
    res = {r["id"]: r for r in obs["resources"]}
    foc = res.get(obs.get("focus"))
    if foc is None:
        return [nan] * len(F2_FOCUS), {k: "no focus resource in observation" for k in F2_FOCUS}
    fid = foc["id"]
    tasks = {t["id"]: t for t in obs["tasks"]}
    open_ = {i for i, t in tasks.items() if not t["closed"]}
    owned = [t for i, t in tasks.items() if i in open_ and fid in t["owners"]]
    succ = {}
    for a, b in obs["edges"]:
        succ.setdefault(a, []).append(b)
    seen, stack = set(), [t["id"] for t in owned]
    while stack:                                   # 대상의 열린 작업에서 내려가는 열린 후손
        for w in succ.get(stack.pop(), ()):
            if w in open_ and w not in seen:
                seen.add(w); stack.append(w)
    down = len(seen - {t["id"] for t in owned})
    # 작업당 소모 추정: 대상을 뺀 fleet 이 지금까지 쓴 충전량 / 그들이 닫은 작업 수
    used = n_closed = 0.0
    for r in obs["resources"]:
        if r["role"] == "fleet" and r["id"] != fid:
            used += max(F2_EST["soc0"] - r["soc"], 0.0)
            n_closed += sum(1 for t in tasks.values() if t["closed"] and r["id"] in t["owners"])
    drain = used / n_closed if n_closed > 0 else nan
    sp = _speed_est(foc["soc"])
    sup = [r for r in obs["resources"] if r["role"] == "spare" and not r["faulted"] and not r["banned"]
           and r["id"] != fid]
    near = min(sup, key=lambda r: (math.dist(r["position"], foc["position"]), r["soc"]), default=None)
    out = dict(
        f2_soc=foc["soc"], f2_faulted=float(bool(foc["faulted"])), f2_pending=float(foc["pending_work"]),
        f2_owned_open=float(len(owned)), f2_owned_active=float(sum(bool(t["active"]) for t in owned)),
        f2_team_max=float(max((len(t["owners"]) for t in owned), default=0)),
        f2_downstream=float(down), f2_downstream_frac=down / max(len(open_), 1),
        f2_drain_per_task_est=drain,
        f2_charge_margin_est=foc["soc"] - F2_EST["stall_soc"] - len(owned) * drain,
        f2_speed_factor_est=sp, f2_slow_exposure_est=(1.0 - sp) * len(owned),
        f2_supplier_dist=nan if near is None else math.dist(near["position"], foc["position"]),
        f2_supplier_stock=nan if near is None or near.get("spare_batteries") is None else float(near["spare_batteries"]),
        f2_usable_spares=float(len(sup)))
    for s in F2_STAGES:
        out["f2_stage_" + s] = float(foc["stage"] == s)
    x = [float(out[k]) for k in F2_FOCUS]
    return x, {k: "unmeasured" for k, v in zip(F2_FOCUS, x) if math.isnan(v)}


def encode(record, plan, representation, E_ref=121818.21302894586):
    """record: {"ood": 결정 기록의 ood_features, "obs": recovery-observation/1 또는 None}."""
    if representation not in REPRESENTATIONS:
        raise ValueError("unknown representation %r" % representation)
    names, x = f0(record["ood"], plan)
    cov = {}
    if representation in ("F1", "F2"):
        if record.get("obs") is None:
            raise ValueError("%s 은 recovery-observation/1 이 필요하다 — 없는 행을 0 으로 채우지 않는다" % representation)
        gx, cov = f1_global(record["obs"], E_ref)
        names, x = names + list(F1_GLOBAL), x + gx
    if representation == "F2":
        fx, fcov = f2_focus(record["obs"])
        names, x, cov = names + list(F2_FOCUS), x + fx, dict(cov, **fcov)
    return names, x, cov


if __name__ == "__main__":
    ood = dict(severity=0.08, soc=0.08, agent_pending=2, n_active=16, spare_count=8, closed_at_fire=100,
               total_nodes=305, progress=0.33, kind="battery")
    mk = lambda i, soc, pw, faulted=False, role="fleet", sb=None: dict(
        id=i, soc=soc, pending_work=pw, faulted=faulted, banned=False, role=role, spare_batteries=sb)
    obs = dict(resources=[mk("R1", 0.08, 2), mk("R2", 0.9, 4), mk("S1", 1.0, 0, role="spare", sb=2)],
               **{"global": dict(usable_fleet=2, spare_count=1, active_tasks=3, closed=100, total=305,
                                 blocked_goals=None)},
               clock=dict(energy_so_far_J=4e4), metadata=dict(event="BatteryTruth", seed=1))
    n0, x0, _ = encode(dict(ood=ood, obs=obs), "NOOP", "F0")
    n1, x1, cov = encode(dict(ood=ood, obs=obs), "SwapBattery", "F1")
    assert len(n0) == 22 and len(n1) == 22 + len(F1_GLOBAL) and "g_blocked_goals" in cov
    # 사건 이름·시드를 바꿔도, 자원 ID 를 재명명·재정렬해도 특징은 같다
    obs2 = dict(obs, metadata=dict(event="X", seed=9),
                resources=[dict(r, id="Z%d" % i) for i, r in enumerate(obs["resources"][::-1])])
    a, b = encode(dict(ood=dict(ood, kind="other"), obs=obs2), "SwapBattery", "F1")[1], x1
    assert all((p == q) or (math.isnan(p) and math.isnan(q)) for p, q in zip(a, b))
    # 정보가 바뀌면 달라진다: 고장 한 대 -> g_faulted_frac·g_work_on_faulted
    obs3 = dict(obs, resources=[mk("R1", 0.08, 2, faulted=True)] + obs["resources"][1:])
    assert encode(dict(ood=ood, obs=obs3), "NOOP", "F1")[1] != encode(dict(ood=ood, obs=obs), "NOOP", "F1")[1]
    try:
        encode(dict(ood=ood, obs=None), "NOOP", "F1"); raise SystemExit("F1 without obs must fail")
    except ValueError:
        pass
    # ---- F2 ----
    same = lambda a, b: all((p == q) or (math.isnan(p) and math.isnan(q)) for p, q in zip(a, b))
    mk2 = lambda i, soc, pw, pos, role="fleet", sb=None, stage="approach": dict(
        mk(i, soc, pw, role=role, sb=sb), position=pos, stage=stage)
    T = lambda i, own, closed=False, active=False: dict(id=i, operation="RobotGo", closed=closed, active=active, owners=own)
    o = dict(obs, focus="R1", edges=[[1, 2], [2, 3], [4, 5], [6, 1]],
             resources=[mk2("R1", 0.08, 2, [0, 0]), mk2("R2", 0.9, 4, [5, 0], stage="carrying"),
                        mk2("S1", 1.0, 0, [3, 4], role="spare", sb=2, stage="idle"),
                        mk2("S2", 1.0, 0, [30, 4], role="spare", sb=5, stage="idle")],
             tasks=[T(1, ["R1"], active=True), T(2, ["R1", "R2"]), T(3, []), T(4, ["R2"]), T(5, []),
                    T(6, ["R2"], closed=True), T(7, ["R2"], closed=True)])
    rec = lambda ob, kind="battery": dict(ood=dict(ood, kind=kind), obs=ob)
    n2, x2, c2 = encode(rec(o), "SwapBattery", "F2")
    v = dict(zip(n2, x2))
    assert len(n2) == len(n1) + len(F2_FOCUS)
    assert (v["f2_owned_open"], v["f2_owned_active"], v["f2_team_max"], v["f2_downstream"]) == (2, 1, 2, 1), v
    assert v["f2_supplier_dist"] == 5.0 and v["f2_supplier_stock"] == 2 and v["f2_stage_approach"] == 1
    assert abs(v["f2_drain_per_task_est"] - 0.05) < 1e-12 and abs(v["f2_charge_margin_est"] - (0.08 - 0.05 - 0.1)) < 1e-12
    assert 0.35 < v["f2_speed_factor_est"] < 0.4
    # (a) 총량은 같고 대상만 바뀐다: F1 은 같고 F2 는 다르다
    oa = dict(o, focus="R2")
    assert same(encode(rec(oa), "SwapBattery", "F1")[1], encode(rec(o), "SwapBattery", "F1")[1])
    assert not same(encode(rec(oa), "SwapBattery", "F2")[1], x2)
    # 공급 로봇만 멀어져도(다른 총량 불변) F2 는 다르다
    ob = dict(o, resources=o["resources"][:2] + [dict(o["resources"][2], position=[9, 12])] + o["resources"][3:])
    assert same(encode(rec(ob), "NOOP", "F1")[1], encode(rec(o), "NOOP", "F1")[1])
    assert not same(encode(rec(ob), "NOOP", "F2")[1], encode(rec(o), "NOOP", "F2")[1])
    # (b) ID 재명명 + 자원·작업·간선 목록 재정렬에 불변
    ren = {"R1": "q9", "R2": "a1", "S1": "m3", "S2": "b7"}; tid = {i: 100 - i for i in range(1, 8)}
    oc = dict(o, focus=ren["R1"], resources=[dict(r, id=ren[r["id"]]) for r in o["resources"][::-1]],
              tasks=[dict(t, id=tid[t["id"]], owners=[ren[w] for w in t["owners"]][::-1]) for t in o["tasks"][::-1]],
              edges=[[tid[a], tid[b]] for a, b in o["edges"][::-1]])
    assert same(encode(rec(oc), "SwapBattery", "F2")[1], x2)
    # (c) 사건 이름·시드를 안 읽는다
    od = dict(o, metadata=dict(event="RobotFault", seed=123456, decision_index=7))
    assert same(encode(rec(od, kind="fault"), "SwapBattery", "F2")[1], x2)
    # focus 가 없으면 0 이 아니라 nan + coverage
    xe, ce = encode(rec(dict(o, focus=None)), "NOOP", "F2")[1:]
    assert all(math.isnan(z) for z in xe[-len(F2_FOCUS):]) and "f2_soc" in ce
    print("features ok", len(n0), len(n1), len(n2))
