"""결정 state — recovery-v3 의 SMDP state 는 이 18칸 하나다 (사용자 결정 2026-10-08, 설계 2026-10-06 §4.3).

평가기(P1 의 앞 18칸) · 경험 큐 · LLM 프롬프트가 전부 이 목록과 이 함수를 쓴다. 값은 `features_v3.encode` 가 낸 것을
그대로 자른 것이라 평가기 입력과 어긋날 수 없다(그 파일은 버전 지문에 들어가므로 고치지 않고 import 만 한다).
해당 없는 칸은 None 이다(초점 로봇이 없는 사고의 대상 3칸). 0 으로 채우지 않는다.

    python src/decision/recovery/state_v3.py        자체 확인
"""
import math, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from features_v3 import NAMES, PLAN, NOOP_PLAN, encode       # noqa: E402

STATE = tuple(NAMES[:len(NAMES) - len(PLAN)])
COUNTS = ("fo_pending", "z_n_zones", "z_pending_recoveries")  # 0~1 이 아닌 칸(개수). 거리는 x/(1+x) 로 접어 잰다
DOC = {
    "harm": "how damaging the event is (1 = maximally damaging)",
    "work_at_risk": "work this event threatens, in units of one robot's average share of the remaining work",
    "resource_loss": "how much of the affected robot's own capability was lost (1 = the robot is gone; 0 = no robot involved)",
    "recovery_capacity": "spare provisioning relative to the active fleet",
    "progress": "build progress when the event fired",
    "slack": "remaining parallelism (active fleet vs reference fleet)",
    "fo_soc": "state of charge of the robot the event points at (null = the event points at no robot)",
    "fo_faulted": "1 if that robot is faulted",
    "fo_pending": "number of tasks hanging on that robot (count)",
    "z_n_zones": "number of forbidden zones (count)",
    "z_blocked_goal_frac": "fraction of navigation goals inside a zone",
    "z_disconnected_goal_frac": "fraction of navigation goals with no path",
    "z_downstream_stalled_frac": "fraction of all tasks that wait behind a blocked goal",
    "z_required_blocked_frac": "fraction of the open required tasks that are blocked",
    "z_completion_blocked": "1 if the build cannot complete as things stand",
    "z_robots_in_zone_frac": "fraction of the fleet inside a zone",
    "z_blocked_sites_movable_frac": "fraction of the blocked work sites that can still be moved",
    "z_pending_recoveries": "number of recoveries already in progress (count)",
}
assert tuple(DOC) == STATE and len(STATE) == 18, STATE


def state(record):
    """record: {"ood": 결정 기록의 ood_features, "obs": recovery-observation/1|2} -> {이름: 값 | None} (18칸)."""
    n, x, _ = encode(record, NOOP_PLAN)
    return {k: (None if math.isnan(v) else v) for k, v in zip(n, x) if k in STATE}


def distance(a, b):
    """두 state 의 축별 차이 최댓값. 잰 칸의 집합이 다르면 견줄 수 없다(inf) — 못 잰 칸을 "같다"로 읽지 않는다."""
    ka = {k for k in STATE if a.get(k) is not None}
    if not ka or ka != {k for k in STATE if b.get(k) is not None}:
        return float("inf")
    f = lambda k, v: v / (1.0 + v) if k in COUNTS else v
    return max(abs(f(k, float(a[k])) - f(k, float(b[k]))) for k in ka)


if __name__ == "__main__":
    ood = dict(kind="battery", soc=0.08, agent_pending=3, pending_total=40, spares=2, n_active=6, closed_frac=0.3, total_nodes=100)
    obs = dict(schema="recovery-observation/1", focus="R1", zones=[], sites=[], pending_recovery=[],
               resources=[dict(id="R1", soc=0.08, faulted=False, pending_work=3, position=[0.0, 0.0], errand=None)], **{"global": dict(fleet_count=6)})
    s = state(dict(ood=ood, obs=obs))
    full = encode(dict(ood=ood, obs=obs), NOOP_PLAN)
    assert list(s) == list(STATE) and [s[k] for k in STATE] == full[1][:18] and s["fo_soc"] == 0.08 and s["z_n_zones"] == 0.0, s
    assert distance(s, s) == 0.0 and distance(s, dict(s, fo_soc=None)) == float("inf")
    assert distance(s, dict(s, progress=s["progress"] + 0.5)) == 0.5 and abs(distance(s, dict(s, z_n_zones=1.0)) - 0.5) < 1e-12
    print("state_v3 ok", len(STATE))
