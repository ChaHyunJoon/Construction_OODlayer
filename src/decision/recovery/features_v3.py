"""encode(record, plan) -> (names, vector, coverage) — 표현 P1 (설계 2026-10-06 §4.3).

F0 와 다른 점: 행동을 **매크로 번호의 ψ 표**가 아니라 **계획 자료에서 직접 센 값**으로 읽는다. 그래서 새 틀이
등록돼도 특징 목록은 그대로이고, 새 틀의 계획은 같은 칸에 다른 값으로 들어온다. `features.py`(동결)는 import 만 한다.

  상태 6      F0 의 상태 서술자 그대로(결정 기록의 ood_features 에서, 사건 이름을 안 읽는다)
  대상 3      관측의 초점 로봇: 충전량 · 고장 · 매달린 작업 (초점이 없으면 nan)
  구역 9      관측 2판의 구역·경로 칸을 fleet/목표 전체로 요약한 값
  계획 15     연산 수(배터리 교체·몸체 교체·현장 옮기기·그 밖) · 심부름과 단계 · 대상과의 관계 · 현장을 옮기는 계획의 미리보기 효과

읽지 않는 것: 사건 이름, 시드, ID 문자열(일치 비교에만 쓴다), 틀 이름, 틀 지문.
관측 1판(구역 칸이 없다)은 **구역 목록이 비어 있을 때만** 받는다 — 구역이 없으면 막힌 것도 없으므로 구역 칸은 0 이고,
그렇게 채웠다는 것을 coverage 에 남긴다. 구역이 있는 1판 관측은 오류다(0 으로 채우지 않는다).
해당 없는 값은 nan 이다(초점 없는 사고의 대상 칸, 현장을 안 옮기는 계획의 미리보기 칸).
"""
import json, math, os, sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.environ.get("CB_ROOT") or os.getcwd()
for d in (os.path.join(_ROOT, "src", "decision", "recovery"), os.path.join(_ROOT, "src", "decision", "core")):
    sys.path.insert(0, d)
import features                                             # noqa: E402  (동결. 상태 서술자의 입력 규약만 빌린다)
from features_agnostic import STATE_DESCRIPTORS, descriptors_from_row   # noqa: E402

VERSION = "P1/1"
FOCUS = ("fo_soc", "fo_faulted", "fo_pending")
ZONE = ("z_n_zones", "z_blocked_goal_frac", "z_disconnected_goal_frac", "z_downstream_stalled_frac", "z_required_blocked_frac",
        "z_completion_blocked", "z_robots_in_zone_frac", "z_blocked_sites_movable_frac", "z_pending_recoveries")
PLAN = ("pl_battery_swaps", "pl_robot_replacements", "pl_site_moves", "pl_other_ops", "pl_errands", "pl_steps", "pl_wait_steps",
        "pl_targets_focus", "pl_actor_dist", "pl_same_target_pending",
        "pl_move_over_radius_max", "pl_goals_freed", "pl_blocked_after", "pl_downstream_freed", "pl_completion_blocked_after")
NAMES = tuple(STATE_DESCRIPTORS) + FOCUS + ZONE + PLAN
NOOP_PLAN = dict(schema="recovery-plan/1", tool=dict(name="noop", artifact=None, surface="atomic"), bindings={}, requirements=[],
                 changes=[], errands=[], resource_use=dict(battery_swaps=0, robot_replacements=0), preview=None)
nan = math.nan


def _state(ood):
    row = {k: (features._NONE_AS.get(k, 0.0) if ood.get(k) is None else float(ood[k])) for k in features._FIELDS}
    s = descriptors_from_row(row)
    return [float(s[k]) for k in STATE_DESCRIPTORS]


def _zone(obs, cov):
    g = obs["global"]; res = obs["resources"]
    pending = g["pending_recoveries"] if "pending_recoveries" in g else sum(r.get("errand") is not None for r in res)
    if not obs["zones"]:
        if obs["schema"].endswith("/1"):
            cov["zone_block"] = "filled as no-zone: observation/1 has an empty zone list"
        return [0.0] * 8 + [float(pending)]
    if "nav_goals" not in g:
        raise ValueError("구역이 있는 관측인데 2판의 경로 칸이 없다 — 구역 칸을 0 으로 채우지 않는다")
    fleet = max(g["fleet_count"], 1)
    bs = [s for s in obs["sites"] if s["blocked_goals"] > 0]
    return [float(len(obs["zones"])), g["blocked_goals"] / max(g["nav_goals"], 1), g["disconnected_goals"] / max(g["nav_goals"], 1),
            g["downstream_stalled"] / max(g["total"], 1), g["required_blocked"] / max(g["required_open"], 1),
            float(bool(g["completion_blocked_now"])), g["robots_in_zone"] / fleet,
            sum(s["movable"] and not s["started"] for s in bs) / len(bs) if bs else 0.0, float(pending)]


def _ops(plan):
    return list(plan["changes"]) + [o for e in plan["errands"] for s in e["steps"] if s["kind"] == "act" for o in s["ops"]]


def _plan(obs, plan, cov):
    res = {r["id"]: r for r in obs["resources"]}
    ids = {k: v["id"] for k, v in plan["bindings"].items()}
    ops = _ops(plan); n = lambda name: float(sum(o["op"] == name for o in ops))
    steps = [s for e in plan["errands"] for s in e["steps"]]
    foc = res.get(obs.get("focus"))
    actors = [res[ids[e["actor"]]] for e in plan["errands"] if ids.get(e["actor"]) in res]
    out = dict(pl_battery_swaps=n("swap_battery"), pl_robot_replacements=n("swap_body"), pl_site_moves=n("set_site"),
               pl_other_ops=float(sum(o["op"] not in ("swap_battery", "swap_body", "set_site") for o in ops)),
               pl_errands=float(len(plan["errands"])), pl_steps=float(len(steps)), pl_wait_steps=float(sum(s["kind"] == "wait" for s in steps)),
               pl_targets_focus=float(foc is not None and foc["id"] in ids.values()),
               pl_actor_dist=min((math.dist(a["position"], foc["position"]) for a in actors), default=nan) if foc else nan,
               pl_same_target_pending=float(any(p.get("target") in ids.values() for p in obs.get("pending_recovery", []))))
    moves = [o for o in plan["changes"] if o["op"] == "set_site"]
    eff = (plan.get("preview") or {}).get("effect")
    if moves:
        sites = {s["id"]: s for s in obs["sites"]}
        out["pl_move_over_radius_max"] = max(math.dist(o["args"][1], sites[ids[o["args"][0]]]["position"]) / sites[ids[o["args"][0]]]["radius"] for o in moves)
        if eff is None:
            cov["preview_effect"] = "unmeasured"
        else:
            b, a = eff["before"], eff["after"]
            dn = lambda x: nan if x["downstream_tasks"] is None else float(x["downstream_tasks"])
            out.update(pl_goals_freed=float(eff["goals_freed"]), pl_blocked_after=float(a["blocked_goals"]),
                       pl_downstream_freed=dn(b) - dn(a), pl_completion_blocked_after=float(a["completion_blocked"]))
    return [float(out.get(k, nan)) for k in PLAN]


def encode(record, plan):
    """record: {"ood": 결정 기록의 ood_features, "obs": recovery-observation/1(구역 없음) 또는 /2}. plan: recovery-plan/1."""
    obs = record["obs"]; cov = {}
    foc = {r["id"]: r for r in obs["resources"]}.get(obs.get("focus"))
    fx = [nan] * 3 if foc is None else [float(foc["soc"]), float(bool(foc["faulted"])), float(foc["pending_work"])]
    x = _state(record["ood"]) + fx + _zone(obs, cov) + _plan(obs, plan, cov)
    return list(NAMES), x, cov


# ---- 관측에서 기준 틀을 채운다 (이미 모은 행에는 계획 파일이 없다) ----------------------------------------------
def fill_from_observation(tool, obs):
    """고르기 원천이 focus·spares 뿐인 틀을 관측만으로 채운다 → 계획 또는 None. 엔진의 `fill_plans` 와 같은 규칙:
    거르고(`eq`), 정렬하고(대상까지 제곱거리, id), nth 번째. `has_slot` 은 관측에 없어 참으로 둔다(주차 자리를 잃은
    예비는 이미 한 번 투입된 것이고 그런 관측은 `busy`/`role` 에서 갈린다 — 엔진이 채운 계획과의 대조가 이 가정을 본다)."""
    res = {r["id"]: r for r in obs["resources"]}
    b = {}; unbound = set()
    for s in tool["select"]:
        if s["from"] == "focus":
            rows = [res[obs["focus"]]] if obs.get("focus") in res else []
        elif s["from"] == "spares":
            rows = [dict(r, busy=r.get("errand") is not None, has_slot=True) for r in obs["resources"] if r["role"] == "spare"]
        else:
            raise ValueError("fill_from_observation: source %r needs the engine" % s["from"])
        for w in s.get("where", []):
            rows = [r for r in rows if r[w["field"]] == w["eq"]]
        for o in reversed(s.get("order", [])):
            rows.sort(key=(lambda r: sum((p - q) ** 2 for p, q in zip(r["position"], res[b[o["dist_to"]]]["position"])))
                      if "dist_to" in o else (lambda r: str(r[o["field"]])))
        n = s.get("nth", 1)
        if len(rows) >= n:
            b[s["bind"]] = rows[n - 1]["id"]
        elif s.get("optional"):
            unbound.add(s["bind"])
        else:
            return None
    errands = [e for e in tool["errands"] if e["actor"] not in unbound]
    plan = dict(schema="recovery-plan/1", tool=dict(name=tool["name"], surface=tool["surface"]),
                bindings={k: dict(type="robot", id=v) for k, v in b.items()}, requirements=tool["requirements"],
                changes=tool["changes"], errands=errands, preview=None, filled_by="fill_from_observation")
    ops = _ops(plan)
    plan["resource_use"] = dict(battery_swaps=sum(o["op"] == "swap_battery" for o in ops),
                                robot_replacements=sum(o["op"] == "swap_body" for o in ops))
    return plan


if __name__ == "__main__":
    T = os.path.join(_ROOT, "src", "decision", "recovery", "tools")
    swap = json.load(open(os.path.join(T, "swap_battery_reference.json"))); rep = json.load(open(os.path.join(T, "replace_robot_reference.json")))
    mk = lambda i, pos, role="fleet", soc=1.0, faulted=False, errand=None: dict(id=i, position=pos, role=role, soc=soc, faulted=faulted,
                                                                                  errand=errand, pending_work=2, spare_batteries=1)
    ood = dict(severity=0.08, soc=0.08, agent_pending=2, n_active=16, spare_count=8, closed_at_fire=100, total_nodes=305, progress=0.33)
    obs = dict(schema="recovery-observation/1", focus="R1", zones=[], sites=[], **{"global": dict(fleet_count=2)},
               resources=[mk("R1", [0, 0], soc=0.08), mk("R2", [5, 0]), mk("S1", [3, 4], "spare"), mk("S2", [30, 4], "spare"), mk("S0", [1, 0], "spare", errand="e")])
    same = lambda a, b: all(p == q or (math.isnan(p) and math.isnan(q)) for p, q in zip(a, b))
    ps, pr = fill_from_observation(swap, obs), fill_from_observation(rep, obs)
    assert ps["bindings"]["courier"]["id"] == "S1" and pr["bindings"]["tower"]["id"] == "S2" and len(pr["errands"]) == 2   # 바쁜 S0 은 건너뛴다
    n, xs, cov = encode(dict(ood=ood, obs=obs), ps); v = dict(zip(n, xs))
    assert len(n) == len(NAMES) == 33 and v["pl_battery_swaps"] == 1 and v["pl_actor_dist"] == 5.0 and v["pl_targets_focus"] == 1 and "zone_block" in cov
    assert math.isnan(v["pl_goals_freed"]) and v["z_n_zones"] == 0
    xn = encode(dict(ood=ood, obs=obs), NOOP_PLAN)[1]; xr = encode(dict(ood=ood, obs=obs), pr)[1]
    assert not same(xn, xs) and not same(xr, xs) and dict(zip(n, xr))["pl_robot_replacements"] == 1
    # 사건 이름·시드·틀 이름을 안 읽는다. ID 를 바꿔 달아도 같다
    ren = {"R1": "q", "R2": "a", "S1": "m", "S2": "b", "S0": "z9"}
    obs2 = dict(obs, focus="q", metadata=dict(event="X", seed=9), resources=[dict(r, id=ren[r["id"]]) for r in obs["resources"][::-1]])
    ps2 = dict(ps, tool=dict(name="other"), bindings={k: dict(b, id=ren[b["id"]]) for k, b in ps["bindings"].items()})
    assert same(encode(dict(ood=dict(ood, kind="zzz"), obs=obs2), ps2)[1], xs)
    # 구역이 있는 1판 관측은 오류. 2판이면 구역 칸과 미리보기 칸이 채워진다
    try:
        encode(dict(ood=ood, obs=dict(obs, zones=[dict(id="z")])), NOOP_PLAN); raise SystemExit("must fail")
    except ValueError:
        pass
    o2 = dict(obs, schema="recovery-observation/2", focus=None, zones=[dict(id="z")], pending_recovery=[],
              sites=[dict(id="A3", position=[6.0, 0.0], radius=2.0, movable=True, started=False, blocked_goals=4)],
              **{"global": dict(fleet_count=2, pending_recoveries=0, nav_goals=100, blocked_goals=4, disconnected_goals=0, downstream_stalled=61,
                                total=305, required_blocked=50, required_open=200, completion_blocked_now=True, robots_in_zone=0)})
    mv = dict(NOOP_PLAN, bindings={"moves.1": dict(type="site", id="A3")}, changes=[dict(op="set_site", args=["moves.1", [6.0, 1.0]])],
              preview=dict(effect=dict(before=dict(blocked_goals=4, downstream_tasks=61, completion_blocked=1),
                                       after=dict(blocked_goals=0, downstream_tasks=0, completion_blocked=0), goals_freed=4, sites_moved=1)))
    v = dict(zip(n, encode(dict(ood=ood, obs=o2), mv)[1]))
    assert (v["pl_site_moves"], v["pl_goals_freed"], v["pl_downstream_freed"], v["pl_move_over_radius_max"]) == (1, 4, 61, 0.5), v
    assert v["z_blocked_goal_frac"] == 0.04 and v["z_completion_blocked"] == 1 and v["z_blocked_sites_movable_frac"] == 1 and math.isnan(v["fo_soc"])
    print("features_v3 ok", len(NAMES))
