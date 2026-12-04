"""큐 묶음: 결정 시점 상태 서술자의 거리로 잇는다 (spec §0.2 R16).

거리 = 서술자 6개의 축별 차이 최댓값. 묶음 = 거리 ≤ eps 로 이어진 행들(단일 연결).
상태가 없는 행(재생·주입)은 자기들끼리만 묶인다 — 못 잰 것을 "가깝다"로 읽지 않는다."""
import math

DESCRIPTORS = ("harm", "work_at_risk", "resource_loss", "recovery_capacity", "progress", "slack")


def distance(a, b):
    if a is None or b is None:
        return None
    d = 0.0
    for k in DESCRIPTORS:
        x, y = a.get(k), b.get(k)
        if x is None and y is None:
            continue
        if x is None or y is None:
            return math.inf
        d = max(d, abs(float(x) - float(y)))
    return d


def clusters(rows, eps):
    stated = [r for r in rows if r.get("state") is not None]
    out = [[r for r in rows if r.get("state") is None]]
    left = list(stated)
    while left:
        grp, frontier = [], [left.pop(0)]
        while frontier:
            cur = frontier.pop()
            grp.append(cur)
            near = [r for r in left if distance(cur["state"], r["state"]) <= eps]
            left = [r for r in left if not any(r is n for n in near)]
            frontier.extend(near)
        out.append(grp)
    return [c for c in out if c]
