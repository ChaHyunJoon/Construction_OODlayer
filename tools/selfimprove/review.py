"""S4 사람 검토: 검토 묶음(packet.md)과 결정 파일 (spec §10). 검토자는 승인·거부만 — 코드는 안 고친다."""
import datetime, difflib, hashlib, json, os
from . import paths


def _cdir(exp, c):
    return os.path.join(paths.state_dir(exp), "cycles", c)


def _load(p, default=None):
    return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else default


def called_names(behavior_key):
    names = behavior_key.split("|", 1)[1]
    return [] if names == "∅" else names.split(",")


def psi_table(exp):
    return _load(os.path.join(paths.data_dir(exp), "psi", "base_psi.json"), {})


DESCRIPTORS = ("harm", "work_at_risk", "resource_loss", "recovery_capacity", "progress", "slack")


def anim_picks(instances, k=2):
    """구조된 인스턴스(NOOP 미완주 ∧ T 완주)에서 모델마다 하나씩, 최대 k 개."""
    out, seen = [], set()
    for i in sorted(instances):
        r = instances[i]
        if r.get("complete") and r.get("noop_complete") is False and i.split("|")[0] not in seen:
            out.append(i)
            seen.add(i.split("|")[0])
    return out[:k]


def coverage(members, instances):
    """창작 시점 상태(큐 행 `state`) vs 게이트 풀 상태 범위 — 서술자마다 (lo, mid, hi) 와 범위 밖 목록."""
    pool = [r["state"] for r in instances.values() if r.get("state")]
    rng = {}
    for k in DESCRIPTORS:
        v = sorted(x[k] for x in pool if x.get(k) is not None)
        rng[k] = (v[0], v[len(v) // 2], v[-1]) if v else None
    out = []
    for m in members:
        st = m.get("state")
        bad = [] if st is None else [k for k in DESCRIPTORS if rng[k] and st.get(k) is not None
                                     and not rng[k][0] <= st[k] <= rng[k][2]]
        out.append((m.get("q_id"), st, bad))
    return rng, out, len(pool)


def _fmt(x):
    return "—" if x is None else "%.3g" % x


def write_packet(exp, c, anims=None):
    d = _cdir(exp, c)
    cy, cand = _load(os.path.join(d, "cycle.json")), _load(os.path.join(d, "candidate.json"))
    s0, s1 = _load(os.path.join(d, "s0.json"), {}), _load(os.path.join(d, "s1", "report.json"), {})
    s3 = _load(os.path.join(d, "s3_summary.json"), {})
    body = cand["body"]
    members = cand.get("members") or []
    arm = cand.get("arm") or _load(os.path.join(d, "arms", "candidate.json"))
    sha = hashlib.sha256(body["impl_code"].encode()).hexdigest()
    diff = list(difflib.unified_diff(body["impl_code"].splitlines(), arm["impl_code"].splitlines(),
                                     "ledger", "arm", lineterm=""))
    names, table = called_names(cy["behavior_key"]), psi_table(exp)
    wi = {m["name"]: m for m in json.load(open(paths.WORLD_INTERFACE, encoding="utf-8"))["methods"]}
    crit = s3.get("criteria", {})
    inst = s3.get("instances") or {}
    failed = [(i, r.get("fail_mode")) for i, r in sorted(inst.items()) if not r.get("complete")]
    models = sorted({x for m in members for x in (m.get("llm_model") or [])})
    origins = sorted({m.get("origin") or body.get("origin") or "llm" for m in members}) or [body.get("origin") or "llm"]
    need_psi = [n for n in names if n not in table]
    c8 = crit.get("C8_carried")
    rng, cov, npool = coverage(members, inst)
    out_of_range = [(q, bad) for q, _, bad in cov if bad]
    L = ["# 검토 묶음 — 회전 %s" % c, "",
         "## 0. 검토자가 할 일", "",
         "기계가 **이미 판정한 것**(다시 보지 않는다): S0 정적 검사 · S1 재생 · S3 C1–C8. "
         "**R2(로봇이 나르지 않는 이동)는 C8 이 판정한다** — 현재 %s." %
         ("판정 없음(C8 미측정)" if c8 is None else ("통과" if c8.get("pass") else "**위반 — 이 후보는 거부 대상**")), "",
         "| 항목 | 질문 | 볼 곳 |", "|---|---|---|",
         "| R1 현실성 | 이 기전이 실제 현장에서 가능한가 | §2 body · §7 애니(전·후) |",
         "| R3 설명 일치 | 설명(§3 의 status 뜻)이 실제 동작과 맞는가 — 이름의 뉘앙스는 보지 않는다 | §2 · §3 |",
         "| R4 ψ 주석 | ψ 행이 없는 함수의 9칸 작성 | §3 — %s |" %
         ("작성 필요: " + ", ".join("`%s`" % n for n in need_psi) if need_psi else "모두 있음"), "",
         "참고: §4 커버리지 — 창작 시점 상태가 게이트 풀 범위 밖이면 S3 라벨이 그 상황을 보증하지 않는다. %s" %
         ("**비교 불가** — 게이트 풀 상태 %d 판 · 창작 시점 기록 %d 건" % (npool, sum(st is not None for _, st, _ in cov))
          if npool == 0 or all(st is None for _, st, _ in cov) else
          "**범위 밖 %d 건**" % len(out_of_range) if out_of_range else "범위 밖 없음"), "",
         "결정: `python -m tools.selfimprove review %s --exp %s --approve|--reject --reviewer <id> --reason <text> "
         "--R1 yes|no --R2 none|<설명> --R3 yes|no [--psi-rows-added ...]`" % (c, exp), "",
         "> 🔴 **판 완주는 인과 증거가 아니다.** 인과 판정은 C5(T vs T_null)와 C7(교체 트랙)뿐이다.", "",
         "## 1. 후보", "",
         "- impl_name `%s` → 등록 이름 `%s`" % (body["impl_name"], arm["impl_name"]),
         "- behavior_key `%s` · track `%s` · incumbent `%s`" % (cy["behavior_key"], cy.get("track"), cy.get("incumbent_arm_id")),
         "- 출처 %s/%s record `%s` (%s)" % ((body.get("run_ctx") or {}).get("campaign_id"),
                                          (body.get("run_ctx") or {}).get("run_id"), body.get("record_id"), body.get("logged_at")),
         "- 만든 쪽: origin %s · LLM %s" % (", ".join(origins), ", ".join(models) or "—"),
         "- artifact `%s`" % arm["artifact_sha256"], "",
         "## 2. body 원문 (ledger impl_code sha256 `%s`)" % sha, "", "```julia", body["impl_code"].rstrip(), "```", "",
         "arm 과의 diff (이름 교체 외 0 이어야 한다):", "", "```diff", *(diff or ["(no diff)"]), "```", "",
         "## 3. 호출 그래프", ""]
    for n in names:
        m = wi.get(n, {})
        L.append("- `%s%s` — ψ 행 %s" % (n, m.get("signature", ""), "있음" if n in table else "**없음 (R4: 작성 필요)**"))
        L += ["  - %s" % x for x in m.get("status_meanings") or []]
    if not names:
        L.append("- (world-interface 호출 없음 — ψ 기본값, spec §11.3)")
    L += ["", "## 4. 상태 커버리지 (창작 시점 vs 게이트 풀 %d 판)" % npool, "",
          "surrogate 가 보는 6 서술자. 게이트 풀 열은 최소 / 중앙 / 최대.", "",
          "| 서술자 | 게이트 풀 | " + " | ".join("`%s`" % q for q, _, _ in cov) + " |",
          "|---|---|" + "---|" * len(cov)]
    for k in DESCRIPTORS:
        L.append("| %s | %s | " % (k, " / ".join(map(_fmt, rng[k])) if rng[k] else "—") +
                 " | ".join(("—" if st is None else _fmt(st.get(k)) + (" ⚠" if k in bad else ""))
                            for _, st, bad in cov) + " |")
    if any(st is None for _, st, _ in cov):
        L.append("")
        L.append("— = 창작 시점 상태 기록 없음(fixture 이거나 상태 수확 이전 큐 행).")
    L += ["", "## 5. S0 · S1", "", "- S0 소프트 플래그: " + (", ".join(s0.get("soft") or []) or "없음"),
          "- S1: %s%s" % ("통과" if s1.get("pass") else "실패", "" if s1.get("pass") else " — " + ", ".join(s1.get("why") or []))]
    for r in s1.get("runs") or []:
        if r:
            L.append("  - complete=%s closed=%s · " % (r.get("complete"), r.get("closed")) +
                     " · ".join("wall %.1fs execution_ok=%s" % (x.get("wall_s", 0), x.get("execution_ok"))
                                for x in r.get("libarm") or []))
    L += ["", "원문: `s1/report.json`", "",
          "## 6. S3 기준 (C1–C8) · 층별", "", "```json", json.dumps(crit, indent=1, ensure_ascii=False), "```", "",
          "실패 인스턴스: " + (", ".join("%s(%s)" % x for x in failed) or "없음"), "",
          "## 7. 전·후 애니 (구조된 인스턴스: NOOP 미완주 → T 완주)", ""]
    anims = anims or {}
    for i in anim_picks(inst):
        a = anims.get(i) or {}
        L.append("- `%s`: 전(NOOP) %s · 후(T) %s" % (i, "`%s`" % a["noop"] if a.get("noop") else "렌더 없음",
                                                  "`%s`" % a["candidate"] if a.get("candidate") else "렌더 없음"))
    if not anim_picks(inst):
        L.append("- 구조된 인스턴스 없음")
    L += ["", "## 8. 같은 행동 키의 다른 1회용 body", ""]
    L += ["- %s `%s`" % (m.get("q_id"), m.get("impl_name")) for m in members]
    os.makedirs(os.path.join(d, "review"), exist_ok=True)
    p = os.path.join(d, "review", "packet.md")
    open(p, "w", encoding="utf-8").write("\n".join(L) + "\n")
    return p


def record_decision(exp, c, decision, reviewer, reason, R1, R2, R3, psi_rows_added):
    if decision not in ("approve", "reject"):
        raise ValueError("decision must be approve|reject")
    d = _cdir(exp, c)
    p = os.path.join(d, "review", "decision.json")
    if os.path.exists(p):
        raise FileExistsError("decision for %s already recorded — decisions are immutable" % c)
    if decision == "approve":
        table = psi_table(exp)
        missing = [n for n in called_names(_load(os.path.join(d, "cycle.json"))["behavior_key"]) if n not in table]
        claimed_absent = [n for n in psi_rows_added if n not in table]
        if missing or claimed_absent:
            raise ValueError("approve refused: ψ rows missing from the table for %s" % (missing or claimed_absent))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    ev = {k: (hashlib.sha256(open(os.path.join(d, f), "rb").read()).hexdigest()
              if os.path.exists(os.path.join(d, f)) else None)
          for k, f in (("s3_summary_sha256", "s3_summary.json"), ("packet_sha256", os.path.join("review", "packet.md")))}
    rec = {"decision": decision, "reviewer": reviewer, "reason": reason, "R1": R1, "R2": R2, "R3": R3,
           "psi_rows_added": list(psi_rows_added), **ev,
           "decided_at": datetime.datetime.now(datetime.timezone.utc).isoformat()}
    with open(p, "x", encoding="utf-8") as f:
        json.dump(rec, f, indent=1, ensure_ascii=False)
    return p
