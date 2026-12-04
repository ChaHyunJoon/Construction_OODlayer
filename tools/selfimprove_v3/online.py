"""온라인 구동 — 새 평가기의 버전 파일에 고정한 정책 판, 넘긴 결정은 LLM 레인, 끝난 판은 큐로 수확한다.

  버전 지문   판을 띄우기 전에 `v3_version.open_version` 이 버전 파일을 전부 대조한다(코드·학습 자료·틀·다시 맞춘 평가기).
              옛 구동기(`selfimprove/online.py`)는 옛 모델의 지문을 쟀다 — 여기서는 버전 파일이 정본이다.
  넘김        상태의 env 에 `RECOVERY_V3_DEFER=llm` 과 `DSPY_URL` 을 싣는다. 엔진이 넘긴 결정을 LLM 레인에 맡긴다(`policy_v3.jl`).
  유료 방어   LLM 을 부를 판은 `RECOVERY_V3_PAID=1` 없이는 시작하지 않는다(`gate.paid_guard`).
  수확        넘긴 결정마다 큐 행 하나. LLM 비용은 **그 결정의** 원장 행(decide + 그 결정의 rewrite)만 더한다.
              비용을 모르는 호출이 하나라도 있으면 None 이다(0 이 아니다).
"""
import hashlib, json, os, subprocess, sys, time, urllib.request

ROOT = os.environ.get("CB_ROOT") or os.getcwd()
for d in ("tools", os.path.join("tools", "recovery"), os.path.join("src", "decision", "recovery"), os.path.join("src", "respec", "llm_service")):
    sys.path.insert(0, os.path.join(ROOT, d))
from selfimprove import harvest as old_harvest                           # noqa: E402  (행동 열쇠·코드 지문: 안 바뀌는 부품)
from selfimprove.service import LLM_ENV, SERVICE_DIR, stop as service_stop  # noqa: E402,F401
from . import gate, panel, queue                                         # noqa: E402
import state_v3                                                          # noqa: E402


def ledger_path(D, v):
    return os.path.join(D, "ledgers", "%s.jsonl" % v)


def service_start(D, v, port, model="gpt-5.6-sol", wait_s=300):
    """이 트리의 LLM 서비스를 띄우고 세대 판정(`generation.check_health`)을 통과해야 돌려준다. -> {port, pid}"""
    import generation
    os.makedirs(os.path.join(D, "ledgers"), exist_ok=True); os.makedirs(os.path.join(D, "services"), exist_ok=True)
    env = dict(os.environ, **LLM_ENV, DSPY_MODEL=model, SYNTH_RECORD_LOG=ledger_path(D, v))
    for k in ("SELFIMPROVE_MANIFEST", "SURRO_DATA", "SURRO_TAU", "SURRO_RULE"):      # 옛 모델의 손잡이는 물려받지 않는다
        env.pop(k, None)
    log = open(os.path.join(D, "services", "%s.log" % v), "a")
    p = subprocess.Popen([sys.executable, "-m", "uvicorn", "dspy_service:app", "--host", "127.0.0.1", "--port", str(port), "--workers", "1"],
                         env=env, cwd=SERVICE_DIR, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    h, t0 = None, time.time()
    while time.time() - t0 < wait_s and p.poll() is None:
        try:
            h = json.loads(urllib.request.urlopen("http://127.0.0.1:%d/health" % port, timeout=5).read()); break
        except Exception:
            time.sleep(0.5)
    ok, code, msg = (False, "no_health", "") if h is None else generation.check_health(h, SERVICE_DIR, require_tool_synthesis=True, require_multi_agent=True)
    if not ok:
        service_stop(p.pid)
        raise RuntimeError("LLM service on :%d refused: %s %s" % (port, code, msg))
    return dict(port=port, pid=p.pid, model=model, cache=h.get("cache"))


def states(prefix, version_path, port, cases, boards, defer="llm", allow_locked=False):
    """cases: {case: [seed, ...]}. 정책 판 하나씩. defer="noop" 이면 넘김 자리에서 아무것도 안 한다(무료)."""
    import v3_version
    v, _ = v3_version.open_version(version_path)                          # 버전 지문: 하나라도 다르면 여기서 던진다
    env = dict(panel.policy_env(version_path), RECOVERY_V3_DEFER=defer)
    if defer == "llm":
        env["DSPY_URL"] = "http://127.0.0.1:%d" % port
    out = []
    for case, seeds in cases.items():
        out += panel.states(prefix, case, seeds, boards, {v["name"]: (env, "POLICY")}, allow_locked)
    return out


def launch(base, name, sts, n_shards, deadline, timeout_s=2400):
    gate.paid_guard(sum(1 for s in sts if s["env"].get("RECOVERY_V3_DEFER") == "llm"))
    return panel.launch(base, name, sts, n_shards, deadline, timeout_s)


def _jsonl(p):
    return [json.loads(l) for l in open(p, encoding="utf-8") if l.strip()] if os.path.exists(p) else []


def decision_rows(ledger, record_id):
    """그 결정의 원장 행: decide 행과 그 결정에서 나온 rewrite 행."""
    return [r for r in ledger if record_id and (r.get("record_id") == record_id or r.get("parent_record_id") == record_id)]


def decision_cost(ledger, record_id):
    """-> (cost_usd | None, 호출 수, 모델). 행이 없거나 비용을 모르는 호출이 있으면 None."""
    calls = [c for r in decision_rows(ledger, record_id) for v in (r.get("raw_lm") or {}).values() for c in (v or [])]
    costs = [c.get("cost") for c in calls]
    return (None if (not calls or any(x is None for x in costs)) else float(sum(costs))), len(calls), sorted({c["model"] for c in calls if c.get("model")})


def _executed_body(rows):
    """실제로 설치·집행된 코드의 원장 행(마지막 rewrite, 없으면 decide). 코드가 없으면 None."""
    for r in sorted(rows, key=lambda r: (r.get("row_type") != "rewrite", -(r.get("attempt") or 0))):
        if r.get("impl_code") and r.get("impl_name"):
            return r
    return None


def minted_uncarried(out_dir):
    """그 판에서 LLM 이 만든 도구가 집행될 때마다의 나르지 않은 이동 수(`[minted] lane=present … uncarried=N`). 못 잰 것은 None."""
    import glob, re
    out = []
    for f in sorted(glob.glob(os.path.join(out_dir, "log", "*.log"))):
        for m in re.finditer(r"^\[minted\] lane=present .*? uncarried=(\S+)", open(f, errors="replace").read(), re.M):
            out.append(int(m.group(1)) if m.group(1).isdigit() else None)
    return out


def all_jobs(dirs):
    """끝난 판 전부 — **채점 줄 없이 끝난 판(시한 초과 등)도 미완주로 센다.** 빼 버리면 짝비교에서 그 판이 조용히 사라진다
    (2026-10-09: LLM 이 쓴 도구가 끝나지 않아 판이 시한까지 멈춘 일이 있었다). 같은 상태가 두 번 있으면 마지막 것."""
    out = {}
    for d in dirs:
        for j in _jsonl(os.path.join(d, "jobs.jsonl")):
            if j.get("status") == "done":
                out[j["state"]["id"]] = j
            elif j.get("status") == "error" and j.get("grid"):
                out[j["state"]["id"]] = dict(j, result=dict(complete=False, J=None, closed=None, makespan=None, libarm=[], no_score=j.get("detail")))
    return out


def harvest(D, dirs, ledger_file, names=None):
    """끝난 정책 판 → 큐 행(넘긴 결정마다 하나)과 판 기록(배포 관문이 읽는다). 결정 기록의 `llm` 칸에 비용을 채워 다시 쓴다.
    -> {queued: [...], runs: {instance: 판 기록}}"""
    ledger = _jsonl(ledger_file); names = names if names is not None else old_harvest.world_interface_names()
    new, runs = [], {}
    for sid, job in sorted(all_jobs(dirs).items()):
        out_dir = os.path.join(ROOT, job["grid"]); total, unknown = 0.0, False
        for rec in panel.decisions_of(job):
            if rec["selection"]["defer"] is None:
                continue
            llm = rec.get("llm")
            if not llm:                                                   # 무료 판(noop_control): LLM 을 안 불렀다 — 비용은 못 잰 것이다
                unknown = True; continue
            rows = decision_rows(ledger, llm.get("record_id"))
            cost, n_calls, models = decision_cost(ledger, llm.get("record_id"))
            body = _executed_body(rows) if llm.get("handled") else None
            llm.update(cost_usd=cost, calls=n_calls, model=models)
            if body is not None:
                kind = body.get("kind") or job["state"]["case"]
                bp = os.path.join(D, "bodies", old_harvest.artifact_of(body) + ".json")
                os.makedirs(os.path.dirname(bp), exist_ok=True)
                os.path.exists(bp) or open(bp, "w", encoding="utf-8").write(json.dumps(body, ensure_ascii=False, sort_keys=True))
                llm.update(returned="opaque", artifact=old_harvest.artifact_of(body), impl_name=body["impl_name"],
                           signature="opaque:" + old_harvest.behavior_key(body["impl_code"], kind, names).split("|", 1)[1])
            json.dump(rec, open(os.path.join(out_dir, "v3", "decision_%d.json" % rec["decision_index"]), "w"), ensure_ascii=False)
            unknown = unknown or cost is None; total += cost or 0.0
            req = json.load(open(os.path.join(out_dir, "v3", "decision_%d.request.json" % rec["decision_index"])))
            obs = json.load(open(os.path.join(out_dir, rec["observation"]["path"])))
            q = queue.row_from_decision(rec, "%s/%s" % (os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(out_dir)))), sid), out_dir,
                                        bool(job["result"]["complete"]), state_v3.state({"ood": req["ood"], "obs": obs}))
            q.update(kind=(body or {}).get("kind") or job["state"]["case"], code_path=bp if body is not None else None,
                     origin=dict(q["origin"], model=next(b for b, (m, _) in panel.BOARDS.items() if m == job["state"]["model"]),
                                 case=job["state"]["case"], seed=job["state"]["seed"]))
            new.append(q)
        g = panel.gate_record(job, llm_cost_of_defer=None if unknown else total)
        g["uncarried"] = g["uncarried"] + minted_uncarried(out_dir)        # LLM 이 만든 도구의 나르지 않은 이동(안전 단계가 본다)
        runs[panel.instance(job["state"])] = g
    return dict(queued=queue.append(D, new), runs=runs)


def _selftest():
    led = [dict(record_id="a", row_type="decide", raw_lm=dict(observe=[dict(model="m", cost=0.1)], compose=[dict(model="m", cost=0.2)]), impl_code="f()", impl_name="f!"),
           dict(record_id="b", parent_record_id="a", row_type="rewrite", attempt=2, raw_lm=dict(rewrite=[dict(model="m", cost=0.05)]), impl_code="g()", impl_name="g!"),
           dict(record_id="z", row_type="decide", raw_lm=dict(observe=[dict(model="m", cost=9.0)])),
           dict(record_id="u", row_type="decide", raw_lm=dict(observe=[dict(model="m", cost=None)]))]
    c, n, m = decision_cost(led, "a")
    assert abs(c - 0.35) < 1e-12 and n == 3 and m == ["m"], (c, n, m)      # 그 결정의 행만, 남의 판(z)은 안 더한다
    assert decision_cost(led, "u")[0] is None and decision_cost(led, "nope")[0] is None and decision_cost(led, None)[0] is None
    assert _executed_body(decision_rows(led, "a"))["impl_name"] == "g!"    # 재작성이 있으면 그것이 집행된 코드다
    try:
        gate.paid_guard(1, env={}); raise AssertionError("paid guard did not fire")
    except gate.PaidNotAllowed:
        pass
    import tempfile
    with tempfile.TemporaryDirectory() as t:
        os.makedirs(os.path.join(t, "log"))
        open(os.path.join(t, "log", "a.log"), "w").write("x\n[minted] lane=present tool=f verdict=admit resolve=x uncarried=0 apply=1/1\n"
                                                         "[minted] lane=present tool=g uncarried=n/a apply=0/1\n[minted] lane=absent\n")
        assert minted_uncarried(t) == [0, None], minted_uncarried(t)
    with tempfile.TemporaryDirectory() as t:
        st = lambda i: dict(id=i, model="tractor.mpd", case="zone", seed=1, group="zone|tractor")
        open(os.path.join(t, "jobs.jsonl"), "w").write("\n".join(json.dumps(j) for j in [
            dict(state=st("a"), status="done", grid="g/a", result=dict(complete=True, J=20.0)),
            dict(state=st("b"), status="error", grid="g/b", detail="no [score] line"),          # 시한 초과: 미완주로 센다
            dict(state=st("c"), status="error", detail="init rc=1")]))                          # 판이 뜨지도 못했다: 셀 것이 없다
        js = all_jobs([t])
        assert set(js) == {"a", "b"} and js["b"]["result"]["complete"] is False and js["b"]["result"]["J"] is None, js
    print("online selftest ok")


if __name__ == "__main__":
    _selftest()
