"""트리거와 후보 트랙 (spec §7, §0.0 R7).

- 묶음 = behavior_key. 셈 = lane=="dspy" ∧ complete ∧ body 있음 ∧ artifact 가 어느 회전의 후보도,
  승인된 artifact 도 아님.
- 그 키의 **끝난** 회전(거부·배포)이 있으면 그 회전이 열린 뒤 큐에 들어온 행만 센다(`queue_pos`).
  진행 중 회전이 있는 키는 제외.
- 현재 버전에 같은 키의 팔이 있으면 track="replace"(그 팔과 쌍대 비교, C7), 없으면 "add"."""
import re
from . import cluster

TERMINAL = ("REJECTED", "DEPLOYED")


def _done(c):
    return str(c.get("state", "")).startswith(TERMINAL)


def due(queue, cycles, library_rows, active_arms, m=3, eps=0.2, kinds=None):
    """묶음 = 종류|함수 집합이 같고 상태 서술자 거리 ≤ eps 로 이어진 행들 (spec §0.2 R16).

    회전이 쓴 경험은 `used_q_ids` 로 뺀다 — 회전이 끝나며 키가 바뀌어도 같은 경험이 다시 트리거되지 않고,
    같은 키의 **안 쓴** 묶음은 계속 살아 있다. `kinds` 를 주면 그 종류의 묶음만 회전을 연다(심사 케이스가 정해진 종류). `used_q_ids` 가 없는 옛 회전에는 예전 규칙(키 + queue_pos)을 쓴다."""
    used = {x for c in cycles for x in (c.get("used_q_ids") or [])}
    legacy = [c for c in cycles if "used_q_ids" not in c]
    taken = {c.get("candidate_artifact") for c in legacy} | {r["artifact_sha256"] for r in library_rows}
    busy = {c.get("input_key") or c["behavior_key"] for c in cycles if not _done(c)}
    since = {}
    for c in legacy:
        if _done(c):
            since[c["behavior_key"]] = max(since.get(c["behavior_key"], 0), int(c["queue_pos"]))
    incumbent = {a["behavior_key"]: a["arm_id"] for a in active_arms}
    groups = {}
    for pos, r in enumerate(queue):
        k = r.get("behavior_key")
        if (r.get("lane") != "dspy" or not r.get("complete") or not r.get("artifact_sha256")
                or r["artifact_sha256"] in taken or r.get("q_id") in used or k in busy
                or pos < since.get(k, 0)):
            continue
        groups.setdefault(k, []).append(r)
    out = []
    for k, rows in groups.items():
        if kinds is not None and k.split("|", 1)[0] not in kinds:
            continue
        for cl in cluster.clusters(rows, eps):
            if len(cl) >= m:
                out.append({"kind": k.split("|", 1)[0], "behavior_key": k,
                            "track": "replace" if k in incumbent else "add",
                            "incumbent_arm_id": incumbent.get(k), "members": cl})
    return sorted(out, key=lambda d: (d["behavior_key"], d["members"][0].get("q_id") or ""))


def normalized_len(code):
    code = re.sub(r"#=.*?=#", "", code, flags=re.S)
    code = re.sub(r"#[^\n]*", "", code)
    return len(re.sub(r"\s+", "", code))


def representative(members):
    """정규화(주석·공백 제거) 길이 최소 → logged_at 최소. members 는 impl_code 를 싣고 있어야 한다."""
    return min(members, key=lambda r: (normalized_len(r["impl_code"]), r.get("logged_at") or ""))
