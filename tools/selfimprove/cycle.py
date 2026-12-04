"""회전 상태 기계 (spec §4.2, §0.0 R2·R9).

  TRIGGERED → (AWAITING_GENERATION →) GEN_PASS → S0_PASS → S1_PASS → S3_T_PASS → S3_CTRL_PASS → AWAITING_REVIEW   (멈춤: 사람 검토)
  --from APPROVED: APPROVED → ARTIFACT_RECORDED → VERSION_BUILT → D_PASS → DEPLOYED
  어디서든 → REJECTED(stage, reason). 버전이 빌드된 뒤 D 에서 떨어지면 버전은 built 로 남고 포인터는 불변.

각 단계는 산출물 sha 를 기록하고, `--from X` 는 X 앞 단계 산출물이 그대로일 때만 허용한다.
외부 작업(판·빌드·게이트·배포)은 `Ops` 가 한다 — 시험은 가짜를 주입한다."""
import contextlib, datetime, glob, json, os, uuid
from . import harvest, panel, paths, review, rows, static_check, versions

A_STAGES = ("GEN", "S0", "S1", "S3_T", "S3_CTRL", "REVIEW")
OUTPUTS = {"GEN": [], "S0": ["candidate.json", "s0.json"], "S1": ["s1/report.json", "arms/candidate.json"],
           "S3_T": ["s3_t.json"], "S3_CTRL": ["s3_summary.json"], "REVIEW": []}
S3_T_NEED = ("C1_honest", "C2_sound", "C3_rescue", "C4_harm", "C6_strata", "C8_carried")


def _d(exp, c, *p):
    return os.path.join(paths.state_dir(exp), "cycles", c, *p)


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _load(p):
    return json.load(open(p, encoding="utf-8"))


def _save(p, obj):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, ensure_ascii=False)


@contextlib.contextmanager
def lock(exp):
    p = os.path.join(paths.state_dir(exp), "cycles", ".lock")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    try:
        fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise RuntimeError("another cycle is running (%s)" % p)
    try:
        os.write(fd, str(os.getpid()).encode())
        yield
    finally:
        os.close(fd)
        os.remove(p)


def open_cycle(exp, c, body, representative, members, behavior_key, track, incumbent, queue_pos, parent_version,
               kind="zone", examples=None, incumbent_source=None):
    """`examples` 가 있으면 후보 body 는 GEN 이 쓴다(`body=None` 으로 연다). 없으면 예전처럼 `body` 가 후보다."""
    _save(_d(exp, c, "candidate.json"), {"body": body, "representative": representative, "members": members,
                                         "examples": examples, "incumbent": incumbent_source,
                                         "gen_attempt": 0, "gen_history": []})
    _save(_d(exp, c, "cycle.json"), {
        "cycle": c, "state": "TRIGGERED", "kind": kind, "input_key": behavior_key, "behavior_key": behavior_key,
        "used_q_ids": [m.get("q_id") for m in members], "track": track, "incumbent_arm_id": incumbent,
        "candidate_artifact": representative["artifact_sha256"],
        "queue_pos": queue_pos, "parent_version": parent_version, "triggered_at": _now(),
        "history": [{"state": "TRIGGERED", "at": _now()}], "outputs": {}})


def _sha_outputs(exp, c, stage):
    return {f: versions.sha256_file(_d(exp, c, f)) for f in OUTPUTS[stage] if os.path.exists(_d(exp, c, f))}


def _set(exp, c, st, state, **kw):
    st["state"] = state
    st.update(kw)
    st["history"].append({"state": state, "at": _now()})
    _save(_d(exp, c, "cycle.json"), st)


def _reject(exp, c, st, stage, reason):
    _set(exp, c, st, "REJECTED", reject={"stage": stage, "reason": reason})


def _src(rep):
    base2name = {harvest.bsd.model_base(f): k for k, f in paths.MODEL_FILES.items()}
    return {"model": base2name.get(rep["model"], rep["model"]), "case": rep["case"], "seed": int(rep["seed"])}


def _summ(runs, noop):
    """인스턴스별 T 결과 + 같은 인스턴스의 NOOP 완주 + 결정 순간 상태(검토 묶음의 구조 목록·커버리지 절)."""
    return {i: {"complete": r["complete"], "fail_mode": r.get("fail_mode"),
                "noop_complete": noop[i]["complete"] if i in noop else None,
                "state": rows.state_descriptors(r)} for i, r in runs.items()}


def _write_arm(exp, c, name, arm):
    p = _d(exp, c, "arms", name + ".json")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    raw = versions.canonical(arm).encode()
    open(p, "wb").write(raw)
    return p, versions.sha256_bytes(raw)


def _check_from(exp, c, st, upto):
    for stage in upto:
        for f, sha in (st["outputs"].get(stage) or {}).items():
            if not os.path.exists(_d(exp, c, f)) or versions.sha256_file(_d(exp, c, f)) != sha:
                raise RuntimeError("--from refused: %s output %s changed since it was produced" % (stage, f))


COLLISION_WHY = ("GEN: this tool uses the same functions as the registered tool given as current_tool. "
                 "Write the replacement for that tool: it must cover that tool's occurrences as well as the new ones.")


class PaidRequired(Exception):
    """생성 호출이 필요한데 유료 허용(`SELFIMPROVE_PAID=1`)도 픽스처도 없다 — 거부가 아니라 멈춤."""


def _gen_allowed():
    return os.environ.get("SELFIMPROVE_PAID") == "1" or bool(os.environ.get("SELFIMPROVE_GEN_FIXTURE"))


def _replay_sources(cand):
    """재생 대상 = 생성 입력과 같은 경험 합집합의 출처 판 (spec §0.2 R17·R19). 생성 입력이 없으면 구성원."""
    out, seen = [], set()
    for m in (cand.get("examples") or cand["members"]):
        s = _src(m)
        k = (s["model"], s["case"], s["seed"])
        if k not in seen:
            seen.add(k)
            out.append(s)
    return out


def _call_gen(exp, c, ops, cand, rejected):
    """생성 호출 한 번. 호출 **전에** id 를 발급하고, 결과가 어떻든 `gen_history` 에 남긴다. → (out|None, 사유|None)"""
    cfg = _load(os.path.join(paths.state_dir(exp), "config.json"))
    if cand["gen_attempt"] >= cfg.get("gen_attempts", 3):
        return None, "gen_attempts_exhausted"
    if not _gen_allowed():                # 유일한 관문: 첫 생성·재생성·충돌 재생성이 전부 여기를 지난다
        raise PaidRequired("generation needs SELFIMPROVE_PAID=1 (or SELFIMPROVE_GEN_FIXTURE)")
    cand["gen_attempt"] += 1
    rid = "gen-%s-a%d-%s" % (c, cand["gen_attempt"], uuid.uuid4().hex[:8])
    # 호출 **전에** 번호와 시도를 디스크에 남긴다 — 서버에서 과금된 뒤 이쪽이 시한초과해도 흔적과 상한이 남는다.
    cand["gen_history"].append({"record_id": rid, "attempt": cand["gen_attempt"], "error": "in_flight"})
    _save(_d(exp, c, "candidate.json"), cand)
    try:
        out = ops.generalize(c, cand["examples"], cand.get("incumbent"), rejected, rid)
    except Exception as e:                # noqa: BLE001 -- 기록 없이 죽으면 그 호출은 없던 일이 된다
        out = {"wrote": None, "error": "generalize_call: %s: %s" % (type(e).__name__, e)}
    ok = bool(out.get("wrote") and out.get("impl_code") and out.get("impl_name"))
    cand["gen_history"][-1].update({
        "record_id": rid, "attempt": cand["gen_attempt"], "response_id": out.get("response_id"),
        "llm": out.get("llm"), "fixture": out.get("origin") == "oracle_fixture", "wrote": out.get("wrote"),
        "error": out.get("error"), "impl_code_sha256": versions.sha256_bytes(out["impl_code"].encode()) if ok else None,
        "after_refusal": None if not rejected else rejected.get("why"), "refused_for": None})
    _save(_d(exp, c, "candidate.json"), cand)
    return (out, None) if ok else (None, out.get("error") or "wrote=%r" % out.get("wrote"))


def _generate(exp, c, st, ops, cand, rejected):
    """examples → 일반화 body 를 candidate.json 에 쓴다. 반환: None(성공) 또는 실패 사유.

    생성 결과가 **다른** 등록 도구와 같은 함수 집합이면 추가가 아니라 그 도구의 갱신이다(R19): 그 도구의 코드와
    출처 경험을 입력에 합쳐 한 번 더 쓰게 한다."""
    kind, names = st.get("kind", "zone"), harvest.world_interface_names()
    for _ in range(2):                    # 두 번째는 충돌 병합 뒤의 재생성. 병합 뒤엔 inc == have 라 반드시 빠져나온다
        out, err = _call_gen(exp, c, ops, cand, rejected)
        if err is not None:
            return err
        key = harvest.behavior_key(out["impl_code"], kind, names)
        inc = ops.incumbent_for(key)
        have = (cand.get("incumbent") or {}).get("arm_id")
        if inc is None or inc == have:
            break
        if have is not None:
            return "key_collision_with_arm_%d_while_updating_arm_%d" % (inc, have)
        src = ops.incumbent_source(inc)
        mine = {e["q_id"] for e in cand["examples"]}
        cand["incumbent"] = src
        cand["examples"] = [e for e in src["examples"] if e["q_id"] not in mine] + cand["examples"]
        cand["gen_history"][-1]["refused_for"] = COLLISION_WHY
        rejected = {"impl_code": out["impl_code"], "why": COLLISION_WHY}
    else:
        return "key_collision_unresolved"
    name, h = out["impl_name"], cand["gen_history"][-1]
    # 사용자 결정(2026-10-05, spec §0.2 R19 보충): 갱신으로 연 회전인데 새 도구가 어느 등록 도구와도 다른 함수 집합이면
    # 다른 해법이다 — 기존 도구를 두고 **추가**한다(쌍대 비교 없음). 조용히 바뀌면 안 되므로 회전·후보에 남긴다.
    switched = have if (have is not None and inc is None) else None
    if switched is not None:
        st["track_switch"] = {"from": "replace", "to": "add", "kept_arm_id": switched,
                              "input_key": st.get("input_key"), "generated_key": key}
        st["history"].append({"state": "TRACK_SWITCHED", "at": _now(), "kept_arm_id": switched, "generated_key": key})
        print("[selfimprove] cycle %s was opened to update arm %d but the new tool is a different solution (%s) — "
              "it will be ADDED beside arm %d, not compared with it" % (c, switched, key, switched))
    else:
        st.pop("track_switch", None)      # 재생성이 같은 해법으로 돌아왔다
    cand["body"] = {
        "record_id": h["record_id"], "response_id": h["response_id"], "row_type": "generalize",
        "impl_name": name, "impl_code": out["impl_code"],
        "calls": out.get("calls") or [{"primitive": name, "args": {}}], "params": out.get("params") or {},
        "surface": out.get("surface") or "basis", "reversible": bool(out.get("reversible")), "body_names": [name],
        "origin": "oracle_fixture" if h["fixture"] else "generalized_llm", "logged_at": _now(),
        "run_ctx": {"campaign_id": "si-gen-%s" % exp, "run_id": c},
        "gen": {"record_id": h["record_id"], "attempt": h["attempt"], "response_id": h["response_id"],
                "llm": h["llm"], "fixture": h["fixture"], "incumbent_arm_id": inc,
                "written_as_update_of": switched,
                "parent_q_ids": [e["q_id"] for e in cand["examples"]],
                "parent_artifacts": [m["artifact_sha256"] for m in cand["members"]]}}
    _save(_d(exp, c, "candidate.json"), cand)
    st.update(candidate_artifact=harvest.artifact_of(cand["body"]), behavior_key=key,
              track="replace" if inc is not None else "add", incumbent_arm_id=inc)
    return None


def _retry(exp, c, st, ops, stage, why):
    """S0/S1 에서 떨어진 일반화 도구: 사유를 주고 다시 쓰게 한 뒤 S0 부터. 생성 후보가 아니거나 횟수가 찼으면 거부."""
    cand = _load(_d(exp, c, "candidate.json"))
    if not cand.get("examples"):
        return _reject(exp, c, st, stage, why)
    if not _gen_allowed() and cand["gen_attempt"] < _load(os.path.join(paths.state_dir(exp), "config.json")).get("gen_attempts", 3):
        print("[selfimprove] cycle %s needs a regeneration after %s but SELFIMPROVE_PAID is not set — stopping at %s"
              % (c, stage, st["state"]))
        return None                       # 거부가 아니라 멈춤: 상태를 안 바꾼다(다시 돌리면 같은 단계에서 이어진다)
    cand["gen_history"][-1]["refused_for"] = "%s: %s" % (stage, why)
    err = _generate(exp, c, st, ops, cand, {"impl_code": cand["body"]["impl_code"], "why": "%s: %s" % (stage, why)})
    if err is not None:
        _save(_d(exp, c, "candidate.json"), cand)
        return _reject(exp, c, st, stage, why)
    _set(exp, c, st, "GEN_PASS")
    return _part_a(exp, c, st, ops, "S0")


def _part_a(exp, c, st, ops, start):
    tau = _load(os.path.join(paths.state_dir(exp), "config.json"))["tau"]
    memo = {}

    def pan(role, p=None, sha=None):                     # 같은 실행 안에서 같은 패널을 두 번 안 돈다
        if role not in memo:
            memo[role] = ops.panel(role, p, sha)
        return memo[role]

    for stage in A_STAGES[A_STAGES.index(start):]:
        cand = _load(_d(exp, c, "candidate.json"))
        body = cand["body"]
        if stage == "GEN":
            if cand.get("examples") and body is None:
                if not _gen_allowed():
                    if st["state"] != "AWAITING_GENERATION":
                        _set(exp, c, st, "AWAITING_GENERATION")
                    return None                              # 유료 허용이 없다 — 거부가 아니라 멈춤
                err = _generate(exp, c, st, ops, cand, None)
                if err is not None:
                    return _reject(exp, c, st, "GEN", err)
            nxt = "GEN_PASS"
        elif stage == "S0":
            s0 = static_check.s0(body, harvest.world_interface_names(), st.get("kind", "zone"))
            _save(_d(exp, c, "s0.json"), s0)
            if not s0["ok"]:
                return _retry(exp, c, st, ops, "S0", s0["hard"])
            nxt = "S0_PASS"
        elif stage == "S1":
            arm = static_check.arm_json(body, 900, "candidate", "cand_%s_%s" % (c, body["impl_name"]))
            arm["kind"] = st.get("kind", "zone")
            p, sha = _write_arm(exp, c, "candidate", arm)
            where = "a%d_%s" % (cand.get("gen_attempt", 0), arm["artifact_sha256"][:12])   # 시도·도구별 디렉터리
            by = {}
            for s in _replay_sources(cand):
                m = "%(model)s_%(case)s_s%(seed)d" % s
                by[m] = ops.s1(c, p, sha, s, "%s/%s" % (where, m))
            rep = {"pass": all(r["pass"] for r in by.values()),
                   "why": sorted({w for r in by.values() for w in r["why"]}), "where": where, "by_member": by}
            _save(_d(exp, c, "s1", "report.json"), rep)
            if not rep["pass"]:
                return _retry(exp, c, st, ops, "S1", rep["why"])
            nxt = "S1_PASS"
        elif stage == "S3_T":
            p, sha = _d(exp, c, "arms", "candidate.json"), versions.sha256_file(_d(exp, c, "arms", "candidate.json"))
            noop, t = pan("noop"), pan("candidate", p, sha)
            miss = panel.unmeasured(noop, t)
            if miss:
                return _reject(exp, c, st, "S3_T", "unmeasured:%s" % miss[:5])
            crit = panel.criteria(noop, t, None, None, tau)
            _save(_d(exp, c, "s3_t.json"), {"criteria": crit, "instances": _summ(t, noop)})
            bad = [k for k in S3_T_NEED if not crit[k]["pass"]]
            if bad:
                return _reject(exp, c, st, "S3_T", bad)
            nxt = "S3_T_PASS"
        elif stage == "S3_CTRL":
            arm = _load(_d(exp, c, "arms", "candidate.json"))
            p, sha = _write_arm(exp, c, "null", static_check.null_arm(arm))
            noop = pan("noop")
            t = pan("candidate", _d(exp, c, "arms", "candidate.json"),
                    versions.sha256_file(_d(exp, c, "arms", "candidate.json")))
            tnull = pan("null", p, sha)
            inc = ops.incumbent(st["incumbent_arm_id"]) if st.get("track") == "replace" else None
            miss = panel.unmeasured(noop, tnull) + (panel.unmeasured(noop, inc) if inc is not None else [])
            if miss:
                return _reject(exp, c, st, "S3_CTRL", "unmeasured:%s" % miss[:5])
            anchor = max(panel.rescue_rate(noop, p) for p in ops.approved_panels()) if inc is not None else None
            crit = panel.criteria(noop, t, tnull, inc, tau, anchor)
            _save(_d(exp, c, "s3_summary.json"), {"criteria": crit, "instances": _summ(t, noop)})
            if not crit["all_pass"]:
                return _reject(exp, c, st, "S3_CTRL", [k for k, v in crit.items() if isinstance(v, dict) and not v.get("pass", True)])
            nxt = "S3_CTRL_PASS"
        else:
            s3 = _load(_d(exp, c, "s3_summary.json"))
            anims = ops.render_anims(c, review.anim_picks(s3.get("instances") or {}))
            review.write_packet(exp, c, anims)
            nxt = "AWAITING_REVIEW"
        st["outputs"][stage] = _sha_outputs(exp, c, stage)
        _set(exp, c, st, nxt)


B_STATES = ("AWAITING_REVIEW", "APPROVED", "ARTIFACT_RECORDED", "VERSION_BUILT", "D_PASS")


def _check_decision_evidence(exp, c, dec):
    """승인은 그것이 본 증거(S3 요약·검토 묶음)에 묶인다. 결정 뒤 증거가 바뀌었으면 승인을 쓰지 않는다."""
    for k, f in (("s3_summary_sha256", "s3_summary.json"), ("packet_sha256", os.path.join("review", "packet.md"))):
        now = versions.sha256_file(_d(exp, c, f)) if os.path.exists(_d(exp, c, f)) else None
        if dec.get(k) != now:
            raise RuntimeError("--from APPROVED refused: %s changed after the decision" % f)


def _part_b(exp, c, st, ops):
    """중단된 곳에서 이어 간다: 빌드된 버전은 다시 빌드하지 않고, D_PASS 면 배포만 한다."""
    i = B_STATES.index(st["state"])
    if i <= 0:
        dec = _load(_d(exp, c, "review", "decision.json"))
        if dec["decision"] != "approve":
            return _reject(exp, c, st, "S4", dec["reason"])
        _set(exp, c, st, "APPROVED")
    if i <= 1:
        row = ops.record(c)
        _set(exp, c, st, "ARTIFACT_RECORDED", arm_id=row["arm_id"])
    if i <= 2:
        v = ops.build_version(c, None)
        _set(exp, c, st, "VERSION_BUILT", version_built=v)
    v = st["version_built"]
    if not ops.version_ok(v):
        raise RuntimeError("built version %s fails verify — refusing to gate/deploy it" % v)
    if i <= 3:
        g = ops.gate(v)
        if not g.get("all_pass"):
            return _reject(exp, c, st, "D", {k: g.get(k) for k in ("D1", "D2", "D3", "missing")})
        _set(exp, c, st, "D_PASS")
    ops.deploy(v)
    _set(exp, c, st, "DEPLOYED")


A_PASS = {"GEN": ("TRIGGERED", "AWAITING_GENERATION"), "S0": ("GEN_PASS",), "S1": ("S0_PASS",),
          "S3_T": ("S1_PASS",), "S3_CTRL": ("S3_T_PASS",), "REVIEW": ("S3_CTRL_PASS",)}


def run(exp, c, from_stage=None, ops=None, reopen=False):
    """`from_stage` 없이 부르면 현재 상태에서 이어 간다. 거부된 회전을 다시 돌리려면 `reopen=True` 를
    명시해야 하고, 그 사실(이전 거부)이 history 에 남는다. 결정이 기록된 뒤에는 part A 를 다시 못 돈다."""
    with lock(exp):
        st = _load(_d(exp, c, "cycle.json"))
        ops = ops or RealOps(exp, c)
        if from_stage == "APPROVED":
            if st["state"] not in B_STATES:
                raise RuntimeError("cycle %s is %s — not awaiting a decision" % (c, st["state"]))
            _check_from(exp, c, st, A_STAGES)
            if not os.path.exists(_d(exp, c, "review", "decision.json")):
                # 사람 검토는 없앴다(2026-10-04 사용자 결정): 기계 심사(S0–S3)를 전부 통과한 회전은 자동 승인된다.
                # 사람이 먼저 결정을 기록했으면 그것을 따른다. ψ 행이 없는 함수가 있으면 여기서 이름과 함께 죽는다.
                review.record_decision(exp, c, "approve", "auto", "machine gates S0-S3 all passed (no human review)",
                                       "na", "none", "na", [])
            _check_decision_evidence(exp, c, _load(_d(exp, c, "review", "decision.json")))
            return _part_b(exp, c, st, ops)
        if os.path.exists(_d(exp, c, "review", "decision.json")):
            raise RuntimeError("cycle %s already has a review decision — part A is closed" % c)
        start = from_stage or next((s for s, pre in A_PASS.items() if st["state"] in pre), None)
        if start not in A_STAGES:
            raise RuntimeError("cycle %s is %s — nothing to run in part A" % (c, st["state"]))
        if st["state"] == "REJECTED":
            if not reopen:
                raise RuntimeError("cycle %s was rejected at %s — pass reopen=True (--reopen) to re-run it"
                                   % (c, st["reject"]["stage"]))
            st["history"].append({"state": "REOPENED", "at": _now(), "reopened_from": st.pop("reject")})
        elif st["state"] not in A_PASS[start]:
            raise RuntimeError("cycle %s is %s — cannot start part A at %s" % (c, st["state"], start))
        _check_from(exp, c, st, A_STAGES[:A_STAGES.index(start)])
        return _part_a(exp, c, st, ops, start)


class RealOps:
    """실제 판·빌드·게이트·배포. NOOP 패널은 실험 캐시(모든 회전 공유), 교체 트랙의 incumbent 는 그 팔이
    승격된 회전의 T 패널을 다시 모은다."""

    def __init__(self, exp, c, workers=None):
        from . import online
        self.exp, self.c = exp, c
        self.cfg = _load(os.path.join(paths.state_dir(exp), "config.json"))
        self.workers = workers or self.cfg["offline_workers"]
        self.rev, self.dirty = online.code_identity()
        kind = _load(_d(exp, c, "cycle.json")).get("kind", "zone")
        kc = self.cfg.get("kind_cases") or {"zone": self.cfg["zone_cases"]}    # 옛 config: zone 만
        if kind not in kc:
            raise RuntimeError("cycle %s is kind %r but config kind_cases has no gate cases for it" % (c, kind))
        self.cases = kc[kind]

    def _grid_dir(self, role):
        if role == "noop":
            k = panel.cache_key(self.rev, self.dirty, self.cfg, self.cfg["gate_seeds"], self.cfg["models"],
                                self.cases)
            return panel.cache_dir(self.exp, "noop", k)
        return panel.arm_dir(self.exp, self.c, role, self._art())

    def _art(self):
        return _load(_d(self.exp, self.c, "cycle.json")).get("candidate_artifact")

    def _prior_dir(self, row):
        """이전 회전의 승인된 도구가 돈 심사 그리드 (그 도구의 해시로 키잉돼 있다)."""
        return panel.arm_dir(self.exp, row["cycle"], "candidate", row["artifact_sha256"])

    def _collect(self, d):
        return panel.collect([(m, os.path.join(d, m)) for m in self.cfg["models"]], self.cases,
                             self.cfg["gate_seeds"])

    def panel(self, role, arm_path, arm_sha):
        d = self._grid_dir(role)
        panel.run_arm(self.exp, d, arm_path, arm_sha, self.cfg["gate_seeds"], self.cfg["models"],
                      self.cases, self.workers)          # 채점된 판은 campaign 이 건너뛴다(캐시)
        return self._collect(d)

    def incumbent(self, arm_id):
        from . import library
        row = next(r for r in library.read(self.exp) if r["arm_id"] == arm_id)
        return self._collect(self._prior_dir(row))

    def approved_panels(self):
        """R13 닻의 모집단: 라이브러리 원장의 **모든** 승인 팔(교체돼 빠진 팔 포함 — 닻이 내려가지 않게)."""
        from . import library
        return [self._collect(self._prior_dir(r)) for r in library.read(self.exp)]

    def generalize(self, c, examples, incumbent, rejected, record_id):
        """`SELFIMPROVE_GEN_FIXTURE`(무료, 시끄럽다) 가 있으면 그 파일의 body, 아니면 현재 버전 서비스의 /generalize."""
        fx = os.environ.get("SELFIMPROVE_GEN_FIXTURE")
        if fx:
            print("[selfimprove] GEN uses fixture %s — NOT an LLM generation" % fx)
            return dict(_load(fx), wrote=True, error=None, origin="oracle_fixture", record_id=record_id,
                        response_id=None, llm=None)
        import urllib.request
        from . import service, versions as V
        v, _ = V.read_current(self.exp)
        # 온라인 서비스(port_base + v)·D 게이트(+50)와 겹치지 않는 포트 — 겹치면 떠 있는 남의 프로세스가 /health 를 답한다
        info = service.start(self.exp, v, port=self.cfg["port_base"] + 90 + int(v[1:]), register=False)
        try:
            req = urllib.request.Request(
                "http://127.0.0.1:%d/generalize" % info["port"], method="POST",
                headers={"Content-Type": "application/json"},
                data=json.dumps({"examples": examples, "rejected": rejected, "record_id": record_id,
                                 "incumbent_code": (incumbent or {}).get("impl_code"),
                                 "run_ctx": {"campaign_id": "si-gen-%s" % self.exp, "run_id": c}}).encode())
            with urllib.request.urlopen(req, timeout=600) as r:
                return json.loads(r.read())
        finally:
            service.stop(info["pid"])

    def incumbent_for(self, key):
        from . import watch, versions as V
        v, _ = V.read_current(self.exp)
        return next((a["arm_id"] for a in watch._active_arms(self.exp, v) if a.get("behavior_key") == key), None)

    def incumbent_source(self, arm_id):
        from . import watch
        return watch.incumbent_source(self.exp, arm_id)

    def s1(self, c, path, sha, src, tag=None):
        return panel.s1(self.exp, c, path, sha, src, tag=tag)

    def render_anims(self, c, picks):
        """검토 묶음 §7: 인스턴스마다 NOOP(전)·T(후) 한 판씩 `DEMO_ANIM=1`. W=1 — 렌더 엔진이 모델마다
        같은 `visualization.html` 경로에 쓰고 퍼블리시 때 복사하므로 병렬이면 서로 덮는다."""
        cand = _d(self.exp, c, "arms", "candidate.json")
        arms = {"noop": (None, None), "candidate": (cand, versions.sha256_file(cand))}
        out = {}
        for inst in picks:
            model, case, s = inst.split("|")
            out[inst] = {}
            for role, (p, sha) in arms.items():
                g = _d(self.exp, c, "review", "anim", "%s__%s_%s_%s" % (role, model, case, s))
                panel.run_arm(self.exp, g, p, sha, [int(s[1:])], [model], [case], 1, extra_env={"DEMO_ANIM": "1"})
                f = sorted(glob.glob(os.path.join(g, model, "anim", "*.html")))
                out[inst][role] = os.path.relpath(f[0], _d(self.exp, c, "review")) if f else None
        return out

    # 승격·재학습은 옛 모델용이었다(`promote.py`·`refit.py` 는 outdated/ 로 갔다). 새 평가기의 등록과 버전 만들기는
    # `selfimprove_v3.cycle.register` · `selfimprove_v3.cycle.refit` 이고, 회전 전체는 `python -m selfimprove_v3.loop` 가 돈다.
    def record(self, c):
        raise RuntimeError("the old promotion stage is retired — register with selfimprove_v3 (python -m selfimprove_v3.loop <run-dir> register <cycle>)")

    def build_version(self, c, _panels):
        raise RuntimeError("the old refit stage is retired — build the version with selfimprove_v3 (python -m selfimprove_v3.loop <run-dir> refit <cycle>)")

    def version_ok(self, v):
        return versions.verify_version(self.exp, v) == []

    def gate(self, v):
        from . import policy_gate
        return policy_gate.run(self.exp, v, workers=self.cfg["online_workers"])

    def deploy(self, v):
        from . import service
        return service.deploy(self.exp, v)
