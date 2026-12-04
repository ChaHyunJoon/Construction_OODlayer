"""일반화 단계: 묶인 경험 → 틀 하나 (설계 2026-10-06 §3.8·§6.1 "생성").

입력은 묶인 경험(관측 요약 + 그때 통한 도구 — 틀이든 Julia 코드든), 출력은 `recovery-tool/1` 하나다. 어휘로 못 적으면
LLM 은 "못 쓴다"고 답하고 무엇이 모자랐는지(어휘 확장 요청)를 적는다 — 정직한 답이고 실패가 아니다.

  호출 전 기록   시도마다 호출 **전에** `generation.jsonl` 에 한 줄(프롬프트 지문·방식). 응답 뒤에 결과 한 줄.
  유료 관문      실제 LLM 호출은 `RECOVERY_V3_PAID=1` 일 때만. 아니면 회전은 `awaiting_generation` 에서 멈춘다 —
                 조용히 과금되지도, 조용히 거부(REJECTED)되지도 않는다.
  재시도         회전당 3회. 형식이 틀렸거나 형식 검증에 걸리면 그 사유를 다음 프롬프트에 준다.
  픽스처         `fixture=<틀 파일>` 이면 LLM 자리에 그 파일을 꽂는다. 기록에 `mode: fixture` 로 남는다(모델이 쓴 것이 아니다).

실제 서비스에 붙이는 `caller` 는 여기 없다(`src/respec/llm_service/` 는 이 작업에서 건드리지 않는다). 유료가 허용돼도
`caller` 가 없으면 `awaiting_generation: service not connected` 로 멈춘다.
"""
import datetime, json, os
from selfimprove.versions import canonical, sha256_bytes
from . import queue, registry
from .queue import state_v3

PAID_ENV = "RECOVERY_V3_PAID"
ATTEMPTS = 3
INSTRUCTIONS = """You are writing ONE reusable recovery tool template for a multi-robot assembly simulator.
Below are experiences: situations where a recovery worked, with the tool that worked then (free-form code or a template).
Each experience gives the decision state: the 18 numbers listed under "state_columns" (null = not measured or not applicable).
Write a single template in the closed vocabulary that would produce that recovery when filled against a new world.
The template is DATA (JSON), not code: the engine fills it (select -> place -> changes/errands), previews it and executes it.
Rules:
- Use only the operations, predicates, select sources, where-operators and grounders listed under "vocabulary".
- Search (where to put things) is done by an engine grounder that you call by name and arguments. You cannot write loops or closures.
- Do not name an event kind, a seed or a concrete id. Targets come from `select`.
- Output exactly one JSON object and nothing else. Either the template (schema "recovery-tool/1", surface "atomic"), or, if the
  vocabulary cannot express the recovery: {"cannot_write": true, "reason": "...", "vocabulary_request": ["what is missing", ...]}.
"""


# ponytail: 틀 문법을 손으로 옮겨 적은 것이다(정본은 `plan.jl` 의 `validate_tool` · `_select_rows`). 어휘가 바뀌면 같이 고친다 —
# 엔진 표에서 뽑으려면 `tool_check.jl --vocabulary` 에 넣으면 된다. 2026-10-08 유료 확인: 이 안내 없이는 세 번 다 형식에서 떨어졌다.
GRAMMAR = {
    "select": [
        'A list of {"bind": name, "from": source, "where": [...], "order": [...]} entries, evaluated in order.',
        'Without "all": the entry binds ONE row (the first after filtering/ordering, or "nth": 1..5). It can be an operation argument.',
        'With "all": true the entry binds the LIST of all rows that pass. A list cannot be an operation argument; only a later select '
        '("in_refs", "require_all_of") or "place" may refer to it. "nav_goals" can only be selected with "all": true. "focus" is never a list.',
        'where item: {"field": f, OP: value} with OP one of eq|ne|lt|le|gt|ge|in, or {"field": f, "in_refs": "<earlier list binding>.<field>"} '
        '(a STRING like "blocked.site": keeps rows whose f equals that field of some row of the list).',
        '"require_all_of": "<earlier list binding>.<field>" (only with "all": true): the tool does not apply unless every referenced id passed the filter.',
        'order item: {"field": f} or {"dist_to": <robot bound earlier>}.',
    ],
    "row_fields": {
        "focus|robots": ["id", "pos", "busy", "role", "stage", "soc", "faulted", "banned"],
        "spares": ["id", "pos", "busy", "has_slot", "batteries", "faulted", "banned"],
        "sites": ["id", "pos", "radius", "movable", "started", "done", "root"],
        "nav_goals": ["id", "pos", "kind", "radius", "site", "status (one of: clear, engulfed, disconnected)"],
    },
    "place": [
        'An OBJECT with at most one entry: {"<name>": {"grounder": "site_placement/1", "sites": <a list binding of sites>, "pattern": "ring", '
        '"objective": "first_fit", "nested": "same_offset", "step_site_radii": number in (0, 4], "ring_points": integer 1..64, '
        '"max_rings": integer 1..300, "take": integer 1..5}}. The engine searches new positions for all those sites together.',
        'Inside "changes" only, the result is referred to as the strings "each:<name>.site" (a site) and "each:<name>.position" (its new point): '
        'one change written with these is applied once per placed site, e.g. {"op": "set_site", "args": ["each:<name>.site", "each:<name>.position"]}.',
    ],
    "points": 'A point argument is "each:<name>.position", or one of {"pos": <robot>}, {"slot": <robot>}, {"site": <site>}, '
              '{"toward": [point, point, distance]}.',
    "other": 'Top-level keys: schema, name, surface, doc, select, requirements, place (optional), changes, errands, capability '
             '(copy "capability" from the example).',
}


def prompt(members, vocabulary, example, feedback=None):
    exps = []
    for r in members:
        code = None
        if r.get("code_path") and os.path.exists(r["code_path"]):
            code = open(r["code_path"], encoding="utf-8").read()
            try:                                          # 수확이 남긴 것은 원장 행 전체다(50KB 넘는다) — 도구의 코드와 호출만 보여 준다
                row = json.loads(code)
                code = dict(code=row["impl_code"], calls=row.get("calls")) if isinstance(row, dict) and row.get("impl_code") else code
            except ValueError:
                pass
        exps.append(dict(state=queue.state_of(r), observation_file=(r.get("observation") or {}).get("path"),
                         observation_missing=r.get("observation_missing"), kind_reference_only=r.get("kind"), tool_form=r.get("form"),
                         tool_signature=r.get("signature"), tool=code, run_completed=(r.get("outcome") or {}).get("run_complete")))
    doc = dict(vocabulary=vocabulary, template_grammar=GRAMMAR, template_format_example=example, state_columns=state_v3.DOC, experiences=exps)
    text = INSTRUCTIONS + "\n" + json.dumps(doc, ensure_ascii=False, indent=1)
    if feedback:
        text += "\n\nYour previous answer was not accepted:\n" + "\n".join("- " + str(x) for x in feedback) + "\nWrite it again."
    return text


def parse(text):
    """-> ("tool", dict) | ("cannot", {reason, vocabulary_request}) | ("malformed", 사유)."""
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`"); t = t[t.index("\n") + 1:] if "\n" in t else t
    try:
        d = json.loads(t)
    except ValueError as e:
        return "malformed", "not a single JSON object: %s" % e
    if not isinstance(d, dict):
        return "malformed", "the answer must be a JSON object"
    if d.get("cannot_write") is True:
        if not d.get("reason"):
            return "malformed", "cannot_write needs a reason"
        return "cannot", dict(reason=str(d["reason"]), vocabulary_request=list(d.get("vocabulary_request") or []))
    return "tool", d


def _log(path, rec):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(canonical(dict(rec, at=datetime.datetime.now().astimezone().isoformat())) + "\n")


def run(cdir, members, vocabulary, example, fixture=None, caller=None, check=None, env=None):
    """한 회전의 생성. -> {state, ...}. state: generated | cannot_write | rejected_generation | awaiting_generation.
    `caller(prompt) -> (text, {model, cost_usd, response_id})` 는 실제 호출(또는 시험의 가짜 응답)."""
    env = os.environ if env is None else env
    log = os.path.join(cdir, "generation.jsonl")
    feedback, calls = None, []
    for attempt in range(1, ATTEMPTS + 1):
        text = prompt(members, vocabulary, example, feedback)
        mode = "fixture" if fixture else "llm"
        base = dict(attempt=attempt, mode=mode, prompt_sha256=sha256_bytes(text.encode()), members=[r["q_id"] for r in members])
        if not fixture:
            if env.get(PAID_ENV) != "1":
                _log(log, dict(base, event="blocked", why="paid generation not allowed (%s != 1)" % PAID_ENV))
                return dict(state="awaiting_generation", why="paid generation not allowed", attempt=attempt, calls=calls)
            if caller is None:
                _log(log, dict(base, event="blocked", why="service not connected"))
                return dict(state="awaiting_generation", why="service not connected", attempt=attempt, calls=calls)
        _log(log, dict(base, event="call", fixture=fixture))                      # 호출 **전** 기록
        if fixture:
            answer, meta = open(fixture, encoding="utf-8").read(), dict(model=None, cost_usd=0.0, response_id=None, fixture=fixture)
        else:
            answer, meta = caller(text)
        calls.append(meta)
        kind, body = parse(answer)
        rec = dict(base, event="answer", answer_sha256=sha256_bytes(answer.encode()), parsed=kind, llm=meta)
        if kind == "malformed":
            feedback = [body]; _log(log, dict(rec, problems=feedback)); continue
        if kind == "cannot":
            _log(log, dict(rec, **body))
            return dict(state="cannot_write", attempt=attempt, calls=calls, **body)
        chk = registry.static_check(body, os.path.join(cdir, "static"), check)
        if chk["problems"]:
            feedback = chk["problems"]; _log(log, dict(rec, problems=feedback)); continue
        _log(log, dict(rec, artifact=chk["artifact"], signature=chk["signature"]))
        return dict(state="generated", tool=body, artifact=chk["artifact"], signature=chk["signature"], attempt=attempt, calls=calls,
                    generation=dict(mode=mode, fixture=fixture, attempt=attempt, calls=len(calls), model=meta.get("model"),
                                    cost_usd=sum((c.get("cost_usd") or 0.0) for c in calls), members=[r["q_id"] for r in members]))
    _log(log, dict(event="exhausted", attempts=ATTEMPTS, last_problems=feedback))
    return dict(state="rejected_generation", why="no valid template in %d attempts" % ATTEMPTS, last_problems=feedback, calls=calls)
