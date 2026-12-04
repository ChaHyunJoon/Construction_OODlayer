"""심사·재생·닫힌 고리 판의 구성과 수집 (설계 2026-10-06 §6.1 "재생"·"심사 패널", §6.3).

판은 전부 기존 감독 스크립트(`tools/recovery/probe_supervisor.py`)가 돌린다: canonical 레인, 서비스·LLM 호출 없음, 판마다 새 프로세스.
이 모듈은 설정 파일을 만들고(상태 × 팔), 여러 묶음으로 나눠 띄우고, 끝난 판을 모은다.

  심사 패널 팔   noop  그냥 두기(`DEMO_FORCE_MACRO=NOOP`)
                 tool  **틀의 첫 계획을 강제**(채우기 → 미리보기 → 해석기). 평가기가 고르지 않는다 — 틀의 심사와 평가기의 심사를 안 섞는다
                 null  빈 틀(변경이 없는 틀)을 같은 경로로 강제 — 집행 봉투만으로 판이 풀리는지의 대조
  모든 팔이 관측 2판과 계획 파일을 남긴다(`RECOVERY_OBS=2`, `RECOVERY_PLAN=1`). 구역은 지금 주입기 그대로다(시각·크기 손잡이 없음).
평가 규약의 잠금 시드(201–230)는 어떤 설정에도 들어가지 못한다.
"""
import datetime, json, os, subprocess, sys

ROOT = os.environ.get("CB_ROOT") or os.getcwd()
SUPERVISOR = os.path.join(ROOT, "tools", "recovery", "probe_supervisor.py")
BOARDS = {"tractor": ("tractor.mpd", "t"), "xwing": ("30051-1 - X-wing Fighter - Mini.mpd", "x"),
          "shuttle": ("4494-1 - Imperial Shuttle - Mini.mpd", "i")}
# 큐 행의 origin.model → 보드 키. 옛 큐 행은 도면 이름을 밑줄로 바꾼 표기를 쓴다
BOARD_OF = dict({b: b for b in BOARDS}, **{"30051_1_X_wing_Fighter_Mini": "xwing"})
OBS = {"RECOVERY_OBS": "2", "RECOVERY_PLAN": "1"}
LOCKED = set(range(201, 231))
# 기존 종류의 판은 day3/day4 의 validation·holdout 과 같은 분포 손잡이를 쓴다
CASE_ENV = {"battery": {"DEMO_BSOC_AFTER": "0.01,0.40", "DEMO_BTARGET_RANDOM": "1"}, "fault": {"DEMO_FTARGET_RANDOM": "1"}, "zone": {}, "all3": {}}


def _sha(p):
    import hashlib
    return hashlib.sha256(open(p, "rb").read()).hexdigest()


def forced_env(arm_json, tool_path=None):
    e = dict(OBS, SELFIMPROVE_ARM=os.path.abspath(arm_json), SELFIMPROVE_ARM_SHA=_sha(arm_json))
    if tool_path:
        e["RECOVERY_PLAN_FORCED_TOOL"] = os.path.abspath(tool_path)
    return e


def policy_env(version_path):
    return dict(OBS, RECOVERY_V3="1", RECOVERY_V3_FREEZE=os.path.abspath(version_path), RECOVERY_V3_FREEZE_SHA=_sha(version_path))


def states(prefix, case, seeds, boards, arms, allow_locked=False):
    """arms: {접미사: (env, 감독 스크립트의 팔 이름 — "NOOP" 또는 "POLICY")}. 상태 이름 = <prefix>_<보드>_<case>_s<seed>__<접미사>."""
    bad = [] if allow_locked else sorted(set(seeds) & LOCKED)     # 잠금 시드는 최종 평가(`loop.py final`)만 연다
    if bad:
        raise ValueError("locked evaluation seeds may not be used: %s" % bad)
    out = []
    for b in boards:
        model, tag = BOARDS[b]
        for s in seeds:
            for suf, (env, arm) in arms.items():
                out.append(dict(id="%s_%s_%s_s%d__%s" % (prefix, tag, case, s, suf), model=model, case=case, seed=s, family=prefix,
                                group="%s|%s" % (case, b), env=dict(CASE_ENV[case], **env), candidates=[arm]))
    return out


def instance(state):
    return "%s|s%d" % (state["group"], state["seed"])


def launch(base, name, sts, n_shards, deadline, timeout_s=1500):
    """상태를 n 묶음으로 나눠(같은 상태의 팔들이 흩어지도록 순서대로) 묶음마다 감독 스크립트 하나를 띄운다. -> [(dir, pid)]"""
    out = []
    for k in range(n_shards):
        d = os.path.join(base, "%s-%d" % (name, k)); os.makedirs(d, exist_ok=True)
        cfg = dict(name="%s-%d" % (name, k), candidates=["NOOP"], run_timeout_s=timeout_s, states=sts[k::n_shards])
        if not cfg["states"]:
            continue
        cp = os.path.join(d, "config.json"); json.dump(cfg, open(cp, "w"), indent=1, ensure_ascii=False)
        mp = os.path.join(d, "manifest.json")
        if not os.path.exists(mp):
            json.dump({"created": datetime.datetime.now().astimezone().isoformat(), "purpose": name}, open(mp, "w"))
        log = open(os.path.join(d, "supervisor.log"), "a")
        p = subprocess.Popen([sys.executable, SUPERVISOR, "run", d, cp, "--deadline", deadline], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                             start_new_session=True)
        out.append((d, p.pid))
    return out


def jobs(dirs):
    """끝난 판(상태 이름 → 감독 스크립트의 기록). 같은 상태가 두 번 있으면 마지막 `done`."""
    out = {}
    for d in dirs:
        p = os.path.join(d, "jobs.jsonl")
        for l in (open(p) if os.path.exists(p) else []):
            j = json.loads(l)
            if j["status"] == "done":
                out[j["state"]["id"]] = j
    return out


def run_of(job):
    """옛 심사 기준(C1~C8)이 읽는 모양의 판 기록."""
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    from selfimprove import harvest
    grid = os.path.join(ROOT, job["grid"])
    r = harvest.collect_run(grid, "canonical__%s__s%d" % (job["state"]["case"], job["state"]["seed"]))
    r["stratum"] = job["state"]["group"]
    return r


def decisions_of(job):
    """정책 판의 v3 결정 기록 전부(결정 번호순)."""
    d = os.path.join(ROOT, job["grid"], "v3"); out = []
    for f in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        if f.startswith("decision_") and f.endswith(".json") and ".request" not in f and "_a" not in f:
            out.append(json.load(open(os.path.join(d, f))))
    return sorted(out, key=lambda r: r["decision_index"])


def gate_record(job, llm_cost_of_defer=None):
    """배포 관문이 읽는 판 기록. 넘긴 결정이 있는 판의 LLM 비용은 못 잰 것이다(무료 실험은 LLM 을 안 부른다) — 0 이 아니라 None."""
    ds = decisions_of(job)
    deferred = sum(1 for r in ds if r["selection"]["defer"] is not None)
    # 실행 칸이 안 닫힌 결정(판이 그 집행 도중에 시한으로 끝났다)의 나르지 않은 이동은 못 잰 것이다(None)
    unc = [None if not r["execution"] else (r["execution"].get("envelope") or {}).get("uncarried_moved")
           for r in ds if not r["execution"] or r["execution"]["status"] not in ("noop",)]
    return dict(instance=instance(job["state"]), seed=job["state"]["seed"], case=job["state"]["case"], complete=bool(job["result"]["complete"]),
                J=job["result"].get("J"), llm_cost_usd=0.0 if deferred == 0 else llm_cost_of_defer, n_decisions=len(ds), n_deferred=deferred,
                uncarried=unc)
