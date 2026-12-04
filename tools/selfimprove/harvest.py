"""수확: 판 하나 → 큐 행 (spec §6, §0.0 R6·R7).

🔴 body 는 **실제로 설치·집행된** 기록만이다: 재집행된 rewrite 가 있으면 그 시도의 원장 행, 없으면 decide
행이 굴렀을 때만(결정 기록 steps 비지 않음), 그 밖은 None. 신원은 artifact 해시. 판 완주는 그 body 가
원인이라는 증거가 아니라 트리거의 약한 신호일 뿐이다."""
import hashlib, json, os, re, sys
from . import library, paths, rows
from .versions import canonical

sys.path.insert(0, os.path.join(paths.ROOT, "tools", "monitor"))
import build_sweep_dataset as bsd  # noqa: E402


def world_interface_names(path=paths.WORLD_INTERFACE):
    return {m["name"] for m in json.load(open(path, encoding="utf-8"))["methods"]}


def behavior_key(impl_code, kind, names):
    """kind | 정렬된 world-interface 호출 집합 — **트리거 묶음 전용**(R7). 정확한 중복은 artifact 해시."""
    called = sorted(n for n in names
                    if re.search(r"(?<![\w!])" + re.escape(n) + r"\(", impl_code))
    return kind + "|" + (",".join(called) if called else "∅")


def arm_like(row):
    """원장 행 → artifact 해시·arm.json 이 보는 필드. rewrite 행은 body_names 가 없어 calls 에서 유도한다."""
    calls = row.get("calls") or []
    return {"impl_name": row["impl_name"], "impl_code": row["impl_code"], "calls": calls,
            "params": row.get("params") or {}, "surface": row.get("surface") or "unknown",
            "reversible": bool(row.get("reversible")),
            "body_names": row.get("body_names") or [c["primitive"] for c in calls]}


def artifact_of(row):
    return library.artifact_hash(arm_like(row))


def _ctx_match(row, campaign_id, run_id):
    c = row.get("run_ctx") or {}
    return c.get("campaign_id") == campaign_id and c.get("run_id") == run_id


def executed_body(ledger_rows, campaign_id, run_id, decision, kind="zone", n_same_kind=1):
    """이 결정이 실제로 집행한 코드의 원장 행. 재집행된 rewrite 가 있으면 그 행, 없으면 decide 행이 굴렀을 때만.

    decide 행은 결정 기록의 `router.record_id`(+`response_id`)로 잇는다. id 가 없는 옛 기록은 그 판에 같은
    종류의 LLM 결정이 **하나뿐일 때만** 예전 방식(그 종류의 첫 행)으로 잇고, 둘 이상이면 None — 추측하지 않는다."""
    decides = [r for r in ledger_rows if r.get("row_type") == "decide" and _ctx_match(r, campaign_id, run_id)]
    if not decides:                       # 이 campaign·판의 원장 행이 없다 — rewrite 행도 남의 것이다
        return None
    rt = ((decision or {}).get("input") or {}).get("router") or {}
    rid, resp = rt.get("record_id"), rt.get("response_id")
    if rid:
        hit = [r for r in decides if r.get("record_id") == rid and (not resp or r.get("response_id") == resp)]
        d = hit[0] if hit else None
    elif n_same_kind == 1 and decides:
        d = next((r for r in decides if r.get("kind") == kind), decides[0])
    else:
        d = None
    installed = [o for o in bsd.rewrite_outcome(decision) if o["installed"]]
    if installed:
        rid2 = installed[-1]["record_id"]
        hit = [r for r in ledger_rows if r.get("record_id") == rid2 and r.get("row_type") == "rewrite"]
        return hit[0] if hit else None
    return d if (d is not None and (decision.get("steps") or [])) else None


def llm_cost(ledger_rows, campaign_id, run_id):
    cost, models = 0.0, set()
    for r in ledger_rows:
        if not _ctx_match(r, campaign_id, run_id):
            continue
        for calls in (r.get("raw_lm") or {}).values():
            for c in calls or []:
                cost += float(c.get("cost") or 0.0)
                c.get("model") and models.add(c["model"])
    return cost, sorted(models)


def save_body(exp, row):
    d = os.path.join(paths.state_dir(exp), "bodies")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, artifact_of(row) + ".json")
    if not os.path.exists(p):
        with open(p, "w", encoding="utf-8") as f:
            f.write(canonical(row))
    return p


def _jsonl(path):
    return [json.loads(l) for l in open(path, encoding="utf-8") if l.strip()] if os.path.exists(path) else []


_LIBARM_RE = re.compile(r"^\[libarm\] (\{.*\})\s*$", re.M)
_INV_RE = re.compile(r"^\[invariant\] (\{.*\})\s*$", re.M)


def collect_run(grid, run_key):
    """판 하나의 사실: `parse_log` + `attach_stream` + `[invariant]`·`[libarm]` + 결정 기록 원본 + rc.
    채점 줄이 없으면 None. 모양은 `rows.row_from_run` 이 소비한다."""
    lane, case, s = run_key.split("__")
    log = os.path.join(grid, "log", run_key + ".log")
    if not os.path.exists(log):
        return None
    txt = open(log, encoding="utf-8", errors="replace").read()
    r = bsd.parse_log(txt, lane, case, int(s.lstrip("s")))
    if r is None:
        return None
    job = next((j for j in _jsonl(os.path.join(grid, "jobs.jsonl")) if j["run_key"] == run_key), {})
    stream = job.get("stream")
    bsd.attach_stream(r, stream if stream and os.path.exists(stream) else None, stream, r["closed"])
    last = bsd.last_json_line(stream) if stream and os.path.exists(stream) else None
    r["decisions_raw"] = (last or {}).get("respec_history") or []
    nt = re.findall(r"n_total: (\d+)", txt)
    r["n_total"] = int(nt[-1]) if nt else None
    m = _INV_RE.search(txt)
    r["inv"] = json.loads(m.group(1)) if m else None
    r["libarm"] = [json.loads(x) for x in _LIBARM_RE.findall(txt)]
    r["minted_verdict"] = bsd.grab(txt, r"\[minted\] lane=present tool=\S+ verdict=(\S+)")
    r["run_ctx_full"] = bsd.run_ctx_of(txt) or {}
    run = [x for x in _jsonl(os.path.join(grid, "runs.jsonl")) if x.get("run_key") == run_key]
    r["rc"] = run[-1].get("rc") if run else None
    return r


def zone_decision(run):
    for h in run.get("decisions_raw") or []:
        rt = (h.get("input") or {}).get("router") or {}
        if (rt.get("ood_features") or {}).get("kind") == "zone" or \
                str(rt.get("routing_kind", "")).endswith("zone"):
            return h
    return None


def kind_of(decision):
    """라우팅 종류에서 `unknown:` 접두사를 뗀 값 (spec §0.2 R15). 못 읽으면 None."""
    rt = ((decision or {}).get("input") or {}).get("router") or {}
    k = str(rt.get("routing_kind") or (rt.get("ood_features") or {}).get("kind") or "")
    k = k[len("unknown:"):] if k.startswith("unknown:") else k
    return k or None


def llm_decisions(run):
    """그 판에서 LLM 레인이 집행한 결정 전부 — (결정 순번, 결정 기록)."""
    return [(i, h) for i, h in enumerate(run.get("decisions_raw") or [])
            if (h.get("input") or {}).get("enacted") == "dspy"]


def harvest_decisions(exp, grid, run_key, ledger_path, names=None):
    """판 하나 → 큐 행들. LLM 이 집행한 결정마다 한 행. LLM 결정이 없으면 zone 결정의 레인 통계 행 하나(코드 없음).
    이미 수확한 행(q_id)은 건너뛴다."""
    run = collect_run(grid, run_key)
    if run is None:
        return []
    ctx = run["run_ctx_full"]
    qp = os.path.join(paths.state_dir(exp), "queue.jsonl")
    have = {q["q_id"] for q in _jsonl(qp)}
    names = names if names is not None else world_interface_names()
    todo = llm_decisions(run)
    if not todo:
        z = zone_decision(run)
        todo = [] if z is None else [((run.get("decisions_raw") or []).index(z), z)]
    ledger = _jsonl(ledger_path) if any((h.get("input") or {}).get("enacted") == "dspy" for _, h in todo) else []
    cost, models = llm_cost(ledger, ctx.get("campaign_id"), run_key)
    kinds = [kind_of(h) for _, h in todo]
    out = []
    for i, h in todo:
        q_id = "%s/%s#%d" % (ctx.get("campaign_id"), run_key, i)
        if q_id in have:
            continue
        kind = kind_of(h) or "zone"
        rt = h["input"].get("router") or {}
        lane = h["input"].get("enacted")
        body = executed_body(ledger, ctx.get("campaign_id"), run_key, h, kind,
                             sum(1 for k in kinds if k == kind_of(h))) if lane == "dspy" else None
        q = {"q_id": q_id, "decision_index": i, "kind": kind,
             "version": ctx.get("agent_version") or None, "model": ctx.get("model"),
             "case": run["case"], "seed": run["seed"], "lane": lane,
             "router_axis": rt.get("router_axis"), "defer_reason": rt.get("defer_reason"),
             "complete": run["complete"], "fail_mode": run.get("fail_mode"), "closed": run["closed"],
             "n_total": run["n_total"], "record_id": None, "final_row": None, "impl_name": None,
             "artifact_sha256": None, "impl_code_sha256": None, "behavior_key": None,
             "llm_model": models,
             "llm_cost_usd": round(cost, 6),      # 판 전체의 비용 — 한 판의 행마다 같은 값이다(집계는 판 단위로 한 번)
             "logged_at": None, "state": rows.state_of(h)}
        if body is not None:
            q.update(record_id=body["record_id"], final_row=body["row_type"], impl_name=body["impl_name"],
                     artifact_sha256=artifact_of(body), logged_at=body.get("logged_at"),
                     impl_code_sha256=hashlib.sha256(body["impl_code"].encode()).hexdigest(),
                     behavior_key=behavior_key(body["impl_code"], kind, names))
            save_body(exp, body)
        os.makedirs(os.path.dirname(qp), exist_ok=True)
        with open(qp, "a", encoding="utf-8") as f:
            f.write(canonical(q) + "\n")
        out.append(q)
    return out


def harvest_run(exp, grid, run_key, ledger_path, names=None):
    """옛 호출부용: 그 판의 첫 큐 행(없으면 None)."""
    rows_ = harvest_decisions(exp, grid, run_key, ledger_path, names)
    return rows_[0] if rows_ else None
