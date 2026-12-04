"""경험 큐와 묶음 (설계 2026-10-06 §6.1·§6.2). 행 하나 = 결정 하나.

묶음 열쇠 = **서명 + state 거리**. 사고 종류는 심사 풀을 고르는 참고 칸일 뿐 묶는 데 쓰지 않는다.
  서명    틀이면 연산·술어·부품 집합(registry.signature). 불투명 도구(Julia 코드)면 그 코드가 부른 엔진 함수 집합에 `opaque:` 를 붙인 것.
  state   결정 state 18칸(`state_v3.STATE`, 사용자 결정 2026-10-08) — 평가기·LLM 프롬프트와 같은 것. 행의 `state` 칸.
  거리    `state_v3.distance`: 축별 차이 최댓값 ≤ eps 로 이어진 것끼리(단일 연결). 잰 칸의 집합이 다르면 안 묶인다.
관측 파일이 없는 행(옛 루프에서 읽어 온 경험)은 `observation_missing` 으로 표시되고 18칸 중 여섯만 갖는다(나머지는 None).
그런 행은 관측이 있는 행과 묶이지 않고 자기들끼리만 묶인다. 2026-10-08 이전 행은 state 를 `global_features` 칸에 13칸으로 갖는다(읽기만 한다).
"""
import json, os, sys
from selfimprove.versions import canonical, sha256_bytes
sys.path.insert(0, os.path.join(os.environ.get("CB_ROOT") or os.getcwd(), "src", "decision", "recovery"))
import state_v3                                                         # noqa: E402

STATE6 = state_v3.STATE[:6]                                             # 옛 루프의 행이 가진 칸


def state_of(r):
    return r.get("state") or r.get("global_features")


def _jsonl(p):
    return [json.loads(l) for l in open(p, encoding="utf-8") if l.strip()] if os.path.exists(p) else []


def read(D):
    return _jsonl(os.path.join(D, "queue.jsonl"))


def append(D, rows):
    have = {r["q_id"] for r in read(D)}
    new = [r for r in rows if r["q_id"] not in have]
    os.makedirs(D, exist_ok=True)
    with open(os.path.join(D, "queue.jsonl"), "a", encoding="utf-8") as f:
        for r in new:
            f.write(canonical(r) + "\n")
    return new


def row_from_old_loop(q, source, body_dir=None):
    """옛 루프의 큐 행(결정 단위, 관측 파일 없음) → v3 큐 행. 그 폴더는 읽기만 한다."""
    key = q.get("behavior_key")
    body = os.path.join(body_dir, "%s.json" % q["artifact_sha256"]) if body_dir and q.get("artifact_sha256") else None
    return dict(
        q_id="old:" + q["q_id"], source=source, kind=q.get("kind"), form="opaque" if key else None,
        code_sha256=q.get("artifact_sha256") if key else None, code_path=body if body and os.path.exists(body) else None,
        signature=("opaque:" + key.split("|", 1)[1]) if key else None,
        observation=None, observation_missing=True, state={k: q["state"].get(k) for k in state_v3.STATE} if q.get("state") else None,
        defer_reason=q.get("defer_reason"), llm_cost_usd=None,
        llm_cost_note="the old queue repeats the whole run's LLM cost on every row (%s) — not this decision's cost" % q.get("llm_cost_usd"),
        outcome=dict(run_complete=q.get("complete"), execution=None, errands=None),
        origin=dict(model=q.get("model"), case=q.get("case"), seed=q.get("seed"), decision_index=q.get("decision_index")))


def row_from_decision(rec, run, out_dir, complete, state):
    """v3 결정 기록(§6.2) → 큐 행. 넘긴 결정이 LLM 경험의 자리다(무료 실험에서는 LLM 응답이 없어 코드 칸이 빈다).
    `state` 는 `state_v3.state({"ood": 그 결정의 ood_features, "obs": 그 결정의 관측})` 이다(18칸)."""
    assert tuple(state) == state_v3.STATE, "the queue row's state must be the 18 decision-state columns"
    llm = rec.get("llm") or {}
    return dict(
        q_id="v3:%s#%s" % (run, rec["decision_id"]), source=run, kind=None, form=llm.get("returned"), code_sha256=llm.get("artifact"),
        code_path=None, signature=llm.get("signature"),
        observation=dict(path=os.path.join(out_dir, rec["observation"]["path"]), sha256=rec["observation"]["sha256"]), observation_missing=False,
        state=state, defer_reason=rec["selection"]["defer"], llm_cost_usd=llm.get("cost_usd"), llm_cost_note=None,
        outcome=dict(run_complete=complete, execution=(rec.get("execution") or {}).get("status"),
                     errands=[f["outcome"] for f in rec.get("followups", [])]),
        origin=dict(decision_index=rec["decision_index"], version=(rec.get("version") or {}).get("name")))


def clusters(rows, eps):
    """코드가 있는 행만 묶는다. -> [{key, signature, observation, members}] (members 는 q_id 순)."""
    groups = {}
    for r in rows:
        if r.get("signature") and r.get("code_sha256"):
            groups.setdefault((r["signature"], not r["observation_missing"]), []).append(r)
    out = []
    for (sig, has_obs), rs in sorted(groups.items()):
        left = sorted(rs, key=lambda r: r["q_id"])
        nofeat = [r for r in left if state_of(r) is None]
        left = [r for r in left if state_of(r) is not None]
        comps = [nofeat] if nofeat else []
        while left:
            grp, frontier = [], [left.pop(0)]
            while frontier:
                cur = frontier.pop(); grp.append(cur)
                near = [r for r in left if state_v3.distance(state_of(cur), state_of(r)) <= eps]
                left = [r for r in left if all(r is not n for n in near)]
                frontier.extend(near)
            comps.append(sorted(grp, key=lambda r: r["q_id"]))
        for c in comps:
            out.append(dict(key=sha256_bytes(canonical([sig, has_obs, c[0]["q_id"]]).encode())[:12], signature=sig, observation=has_obs, members=c))
    return out


def due(rows, used_q_ids, kind_pools, m=3, eps=0.2):
    """발동할 묶음: 아직 어느 회전에도 안 쓰인 행이 m 건 이상이고, 그 사고 종류(참고 칸)의 심사 풀이 정해져 있는 것."""
    out = []
    for c in clusters(rows, eps):
        fresh = [r for r in c["members"] if r["q_id"] not in used_q_ids]
        kinds = sorted({r["kind"] for r in fresh if r.get("kind")})
        if len(fresh) >= m and len(kinds) == 1 and kinds[0] in kind_pools:
            out.append(dict(cluster=c["key"], signature=c["signature"], observation=c["observation"], kind=kinds[0],
                            members=fresh[:m], cluster_size=len(c["members"])))
    return out
