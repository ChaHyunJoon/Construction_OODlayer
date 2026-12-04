"""틀의 등록부: 서명 · 형식 검증 · 해시 사슬이 달린 append-only 원장 (설계 2026-10-06 §3.5·§6.1·§6.2).

등록 행 = 틀 본문 · 틀 지문 · 서명 · 사고 종류(참고 칸) · 어휘 판 · 생성 기록 · 심사 요약 지문 · 해시 사슬.
함수별 특성표와 범위 점은 없다 — 특징은 계획에서 직접 나오고, "어디에 쓸 수 있는가"는 틀의 전제·채우기와
평가기의 학습 범위가 정한다. 고유성은 틀 지문, 같은 해법인가는 서명으로 본다.
"""
import json, os, sys
from selfimprove.versions import canonical, sha256_bytes          # 옛 경로의 안 바뀌는 부품

ROOT_HASH = sha256_bytes(b"recovery-v3-library/1")


def signature(tool):
    """틀이 쓰는 연산·술어·부품 이름의 정렬된 집합. 사고 종류·틀 이름·인자 값은 들어가지 않는다."""
    ops, preds, grounders = set(), set(), set()

    def pred(q):
        if not isinstance(q, dict):
            return
        for k in ("all", "any"):
            if k in q:
                for x in q[k]:
                    pred(x)
                return
        if "not" in q:
            return pred(q["not"])
        if q.get("pred"):
            preds.add(q["pred"])
    for q in tool.get("requirements") or []:
        pred(q)
    for o in tool.get("changes") or []:
        ops.add(o.get("op"))
    for e in tool.get("errands") or []:
        for s in e.get("steps") or []:
            pred(s.get("until")); pred(s.get("guard"))
            for o in s.get("ops") or []:
                ops.add(o.get("op"))
    for g in (tool.get("place") or {}).values():
        grounders.add(g.get("grounder"))
    return "|".join(["op:%s" % x for x in sorted(map(str, ops))] + ["pred:%s" % x for x in sorted(preds)] +
                    ["grounder:%s" % x for x in sorted(map(str, grounders))]) or "∅"


def static_check(tool, workdir, check=None):
    """형식 검증: 어휘 안의 연산·술어·부품만, 타입 일치, 상한. 정본은 엔진 쪽 `validate_tool` 하나다(금지 토큰 목록이 아니다).
    -> {problems, artifact, signature}. `check(paths)` 는 시험이 바꿔 끼운다(기본: v3_version.tool_check = Julia 한 번)."""
    if check is None:
        sys.path.insert(0, os.path.join(os.environ.get("CB_ROOT") or os.getcwd(), "tools", "recovery"))
        import v3_version
        check = v3_version.tool_check
    os.makedirs(workdir, exist_ok=True)
    p = os.path.join(workdir, "candidate_%s.json" % sha256_bytes(canonical(tool).encode())[:12])
    json.dump(tool, open(p, "w"), ensure_ascii=False, indent=1)
    c = check([p])[0]
    return dict(problems=c["problems"], artifact=c["artifact"], signature=signature(tool) if isinstance(tool, dict) and not c["problems"] else None, path=p)   # 형식이 틀린 틀은 서명을 못 낸다


def _path(D):
    return os.path.join(D, "library", "library.jsonl")


def read(D):
    return [json.loads(l) for l in open(_path(D), encoding="utf-8")] if os.path.exists(_path(D)) else []


def _hash(row):
    return sha256_bytes((row["prev_hash"] + canonical({k: v for k, v in row.items() if k != "hash"})).encode())


def approve(D, cycle, tool, artifact, kind, generation, review_sha256):
    """멱등: 같은 회전이면 그 행. 같은 지문의 틀은 두 번 등록되지 않는다. 틀 본문은 `library/tools/<지문>.json` 에 놓인다."""
    rows = read(D)
    for r in rows:
        if r["cycle"] == cycle:
            return r
        if r["artifact"] == artifact:
            raise ValueError("tool %s is already registered (cycle %s)" % (artifact, r["cycle"]))
    sig = signature(tool)
    d = os.path.join(D, "library", "tools"); os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "%s.json" % artifact)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(tool, f, ensure_ascii=False, indent=1)
    row = dict(schema="recovery-v3-library-row/1", cycle=cycle, tool=tool, artifact=artifact, signature=sig, kind=kind,
               vocabulary=tool.get("capability"), generation=generation, review_sha256=review_sha256,
               tool_path=os.path.relpath(path, os.environ.get("CB_ROOT") or os.getcwd()),
               track="update" if any(r["signature"] == sig for r in rows) else "add",
               prev_hash=rows[-1]["hash"] if rows else ROOT_HASH)
    row["hash"] = _hash(row)
    with open(_path(D), "a", encoding="utf-8") as f:
        f.write(canonical(row) + "\n")
    return row


def verify_chain(D):
    probs, prev = [], ROOT_HASH
    for i, r in enumerate(read(D)):
        if r["prev_hash"] != prev:
            probs.append("row %d prev_hash break" % i)
        if _hash(r) != r["hash"]:
            probs.append("row %d hash mismatch" % i)
        prev = r["hash"]
    return probs
