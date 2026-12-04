"""recovery_v3 평가기 버전 — 표현 P1(계획에서 직접 읽는 특징) 위의 같은 평가기 (설계 2026-10-06 §6.1·§6.2).

    v3_version.py build   <version.json> --name v0 --train <rows.jsonl> [...] [--parent <version.json>] [--tool <tool.json> ...]
    v3_version.py check   <version.json>                       # 채점기가 여는 것과 같은 대조 + 결정적 재현
    v3_version.py regress <out.json> <version.json> <held dataset.jsonl> [...]   # 기존 사고의 선택이 얼마나 갈리는가

손실·보정·선택 규칙·넘김 문턱의 규칙은 day4 에서 동결한 것과 같다(`eval_day4.py` 의 함수를 그대로 부른다 —
그 모듈의 `X` 만 P1 인코더로 바꿔 건다). 다시 고르는 것은 없다: 버전이 달라져도 바뀌는 것은 학습 행과 등록된 틀뿐이다.
버전 파일이 적는 것: 형식 판, 특징 이름 목록과 그 지문, 학습 행 파일과 그것이 읽는 관측·계획 파일의 지문, delta_p,
넘김 문턱 둘(이 학습 자료에서 다시 계산한 값), 목적함수 둘의 지문, 등록된 틀, 코드 지문, 학습 행 예측의 지문.
부모가 있으면 특징 이름 목록이 부모와 같아야 한다 — 다르면 등록이 아니라 형식 확장이고, 여기서는 오류다.
"""
import hashlib, json, os, sys
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("CB_ROOT") or os.getcwd()
for d in (os.path.join(ROOT, "src", "decision", "recovery"), os.path.join(ROOT, "tools", "recovery"), HERE):
    sys.path.insert(0, d)
SCHEMA = "recovery-v3-version/1"
REP = "P1"
REF_TOOLS = {"SwapBattery": "swap_battery_reference", "Replace": "replace_robot_reference"}     # 이미 모은 행의 행동 이름 → 기준 틀
# 평가기 쪽 파일. 앞의 여덟은 day4 가 동결한 것과 같다. 경로는 레포 뿌리 기준(개발 중에는 이 파일 옆의 사본을 본다).
CODE = ("src/decision/recovery/evaluator.py", "src/decision/recovery/selector.py", "src/decision/recovery/features.py",
        "src/decision/recovery/diff_evaluator.py", "src/decision/recovery/objective_resource.json", "src/decision/core/objective.json",
        "tools/recovery/eval_validation.py", "tools/recovery/eval_day4.py",
        "src/decision/core/features_agnostic.py", "src/decision/recovery/features_v3.py", "tools/recovery/v3_version.py",
        "src/decision/recovery/tools/swap_battery_reference.json", "src/decision/recovery/tools/replace_robot_reference.json",
        "src/decision/recovery/plan.jl", "src/decision/recovery/site_placement.jl")
sha_b = lambda b: hashlib.sha256(b).hexdigest()
sha = lambda p: sha_b(open(p, "rb").read())
rel = lambda p: p if os.path.isabs(p) else os.path.join(ROOT, p)


def code_path(f):
    """레포의 제자리. 아직 옮기기 전(run 디렉터리에서 개발 중)이면 이 파일 옆의 사본."""
    p = rel(f)
    return p if os.path.exists(p) else os.path.join(HERE, os.path.basename(f))


def tool_check(paths):
    """틀 파일마다 {path, problems, artifact, name} — 형식 검증과 지문의 정본은 `plan.jl` 하나다(엔진을 띄우지 않는 Julia 한 번)."""
    import subprocess
    cli = code_path("tools/recovery/tool_check.jl")
    env = dict(os.environ, JULIA_NUM_THREADS="1", RECOVERY_SRC=rel("src/decision/recovery"))
    out = subprocess.run(["julia", "+lts", "--project=" + ROOT, cli] + [os.path.abspath(p) for p in paths], env=env, cwd=ROOT,
                         capture_output=True, text=True)
    rows = [json.loads(l) for l in out.stdout.splitlines() if l.startswith("{")]
    if out.returncode != 0 or len(rows) != len(paths):
        raise RuntimeError("tool_check failed: rc=%s %s" % (out.returncode, out.stderr[-400:]))
    return rows


def attach(rows):
    """행마다 관측과 계획 자료를 붙인다. 계획 파일이 없는 행(이미 모은 198행)은 기준 틀을 그 관측에 채운다."""
    import features_v3 as fv
    tools = {m: json.load(open(rel("src/decision/recovery/tools/%s.json" % n))) for m, n in REF_TOOLS.items()}
    for r in rows:
        r["obs"] = json.load(open(rel(r["obs_path"]))) if r.get("obs_path") else None
        if r["obs"] is None:
            continue
        if r.get("plan_path"):
            r["plan_doc"] = json.load(open(rel(r["plan_path"])))
        elif r["plan"] == "NOOP":
            r["plan_doc"] = fv.NOOP_PLAN
        else:
            r["plan_doc"] = fv.fill_from_observation(tools[r["plan"]], r["obs"])
            if r["plan_doc"] is None:
                raise RuntimeError("기준 틀을 이 관측에 못 채웠다: %s %s" % (r["state"], r["plan"]))
    return rows


def load_rows(paths):
    return attach([json.loads(l) for p in paths for l in open(rel(p)) if l.strip()])


def files_digest(rows):
    """학습 행이 읽는 관측·계획 파일 전부의 지문(경로순)."""
    ps = sorted({r[k] for r in rows for k in ("obs_path", "plan_path") if r.get(k)})
    return sha_b("\n".join("%s %s" % (p, sha(rel(p))) for p in ps).encode()), len(ps)


def d4_p1():
    """eval_day4 를 P1 인코더로 건다. 그 모듈의 fit·predict·oof_p·handoff_fit 가 전부 이 `X` 를 부른다."""
    import eval_day4 as d4, features_v3 as fv
    d4.X = lambda rows, rep: [fv.encode(r, r["plan_doc"])[1] for r in rows]
    return d4, fv


class Fit:
    """학습 행에서 결정적으로 맞춘 평가기 한 벌: 모델 · 보정 · 문턱 둘 · 범위 거리의 척도."""

    def __init__(self, train):
        d4, fv = d4_p1()
        self.d4, self.fv, self.names = d4, fv, list(fv.NAMES)
        self.train = d4.pool(train, False)
        self.o = d4.oof_p(self.train, REP)
        self.iso = d4.iso_of(self.train, self.o)
        self.model = d4.fit(self.train, REP, "abs")
        self.thr, self.sc, self.Z = d4.handoff_fit(self.train, REP, self.iso, self.o)
        raw = self.model.predict(d4.X(self.train, REP))
        self.pred_digest = sha_b(json.dumps([[repr(float(raw[h][i])) for h in ("p", "Ts", "Es", "Uf", "Tf")]
                                              for i in range(len(self.train))]).encode())

    def predict(self, X):
        raw = self.model.predict(X)
        return raw, self.iso.predict(raw["p"]), self.d4.nearest(self.d4.embed(np.array(X, float), self.sc), self.Z)


def build(out, name, train_paths, parent=None, tool_paths=()):
    rows = load_rows(train_paths)
    F = Fit(rows); d4 = F.d4
    assert Fit(load_rows(train_paths)).pred_digest == F.pred_digest, "두 번 맞춘 모델이 다르다"     # 결정적 재현
    import objective_resource as orr
    rc = orr.load()
    names_sha = sha_b("\n".join(F.names).encode())
    par = None
    if parent:
        pv = json.load(open(parent))
        if pv["evaluator"]["feature_names"] != F.names:
            raise RuntimeError("특징 이름 목록이 부모 버전과 다르다 — 이것은 등록이 아니라 형식 확장이다")
        par = dict(name=pv["name"], path=os.path.relpath(os.path.abspath(parent), ROOT), sha256=sha(parent),
                   handoff_thresholds={k: v["threshold"] for k, v in pv["handoff_thresholds"].items()})
    tools = []
    for c in (tool_check(tool_paths) if tool_paths else []):
        if c["problems"]:
            raise RuntimeError("형식 검증을 못 지난 틀은 버전에 못 싣는다: %s %s" % (c["path"], c["problems"]))
        tools.append(dict(name=c["name"], artifact=c["artifact"], path=os.path.relpath(c["path"], ROOT), sha256=sha(c["path"])))
    fd, nf = files_digest(F.train)
    st = d4.ev.group(F.train)
    v = dict(
        schema=SCHEMA, name=name, parent=par,
        formats=dict(observation=["recovery-observation/1 (zone list empty)", "recovery-observation/2"], plan="recovery-plan/1",
                     tool="recovery-tool/1", interpreter="1"),
        evaluator=dict(representation=REP, feature_version=F.fv.VERSION, feature_names=F.names, feature_names_sha256=names_sha,
                       n_features=len(F.names), variant="abs", hyperparameters=d4.evaluator.HP, head_loss=dict(d4.evaluator.LOSS),
                       cold_heads=sorted(F.model.cold), train_prediction_sha256=F.pred_digest),
        train=dict(files=[dict(path=p, sha256=sha(rel(p))) for p in train_paths], rows=len(F.train), states=len(st),
                   observation_and_plan_files=nf, observation_and_plan_files_sha256=fd,
                   rows_by_family={f: sum(r["meta"]["family"] == f for r in F.train) for f in sorted({r["meta"]["family"] for r in F.train})},
                   rows_with_observation_1=sum(r["obs"]["schema"].endswith("/1") for r in F.train),
                   note="observation/1 rows have no zone: their zone features are the no-zone values (0); rows without a plan file "
                        "carry the reference tool filled on that observation (features_v3.fill_from_observation)"),
        completion_probability=dict(method="isotonic (y in [0,1], clip)", fitted_on="training rows, 5-fold state-level out-of-fold p (fold shuffle seed 0)"),
        selection=dict(rule=d4.selector.VERSION, delta_p=0.0),
        objective=dict(objective_hash=d4.evaluator.objective.objective_hash(), resource_variant_hash=orr.variant_hash(),
                       c_swap_judgement=float(rc["c_battery_swap"]), c_robot_replace=float(rc["c_robot_replace"])),
        handoff_thresholds=F.thr, tools=tools,
        code_sha256={f: sha(code_path(f)) for f in CODE})
    tmp = out + ".tmp"
    json.dump(v, open(tmp, "w"), ensure_ascii=False, indent=1); os.replace(tmp, out)
    print("built", name, "rows", len(F.train), "states", len(st), "thresholds", {k: x["threshold"] for k, x in F.thr.items()},
          "tools", [t["name"] for t in tools], "cold", sorted(F.model.cold))
    return v


def open_version(path):
    """버전 파일을 열어 전부 대조하고 평가기를 결정적으로 다시 맞춘다. 하나라도 다르면 던진다(조용히 다른 것으로 안 바꾼다)."""
    v = json.load(open(path))
    if v.get("schema") != SCHEMA:
        raise RuntimeError("버전 파일이 아니다: " + path)
    for f, h in v["code_sha256"].items():
        if sha(code_path(f)) != h:
            raise RuntimeError("버전을 만든 뒤에 바뀐 파일: " + f)
    for t in v["train"]["files"]:
        if sha(rel(t["path"])) != t["sha256"]:
            raise RuntimeError("학습 자료가 버전의 것과 다르다: " + t["path"])
    for t in v["tools"]:
        if sha(rel(t["path"])) != t["sha256"]:               # 지문(artifact)은 엔진이 판 시작 때 다시 대조한다
            raise RuntimeError("등록된 틀이 버전의 것과 다르다: " + t["name"])
    rows = load_rows([t["path"] for t in v["train"]["files"]])
    F = Fit(rows); d4 = F.d4; ev, ob = v["evaluator"], v["objective"]
    import objective_resource as orr
    rc = orr.load()
    bad = [k for k, ok in dict(
        feature_names=F.names == ev["feature_names"] and sha_b("\n".join(F.names).encode()) == ev["feature_names_sha256"],
        rows=len(F.train) == v["train"]["rows"], files=files_digest(F.train)[0] == v["train"]["observation_and_plan_files_sha256"],
        hyperparameters=d4.evaluator.HP == ev["hyperparameters"], selection=d4.selector.VERSION == v["selection"]["rule"],
        objective=d4.evaluator.objective.objective_hash() == ob["objective_hash"] and orr.variant_hash() == ob["resource_variant_hash"],
        resource_cost=(float(rc["c_battery_swap"]), float(rc["c_robot_replace"])) == (ob["c_swap_judgement"], ob["c_robot_replace"]),
        thresholds=all(abs(F.thr[k]["threshold"] - v["handoff_thresholds"][k]["threshold"]) < 1e-9 for k in F.thr),
        train_prediction=F.pred_digest == ev["train_prediction_sha256"]).items() if not ok]
    if bad:
        raise RuntimeError("버전 파일과 다시 맞춘 평가기가 다르다: %s" % bad)
    return v, F


def regress(out, version, datasets):
    """버전의 평가기를 이미 라벨이 있는 held 상태들(validation·holdout)에 적용: 선택, regret, 고장 대상의 배터리 교체 채점."""
    v, F = open_version(version); d4 = F.d4
    cfg = d4.evaluator.objective.load(); w = d4.evaluator.w_E(cfg)
    res = {}
    for ds in datasets:
        test = d4.pool(attach([json.loads(l) for l in open(rel(ds))]), True)
        e = d4.evaluate(F.train, test, [("abs", REP)], ("abs", REP)); P = e.pop("_primary")
        j = e["combos"]["%s|abs" % REP]["objectives"][d4.ev.oname(d4.JUDGE)]
        # 고장 대상에 배터리 교체가 후보로 들어오면: 그 관측에 배터리 교체 틀을 채워 같은 모델로 잰다(집행 가능 여부는 안 본다)
        swap = json.load(open(rel("src/decision/recovery/tools/swap_battery_reference.json")))
        st = d4.ev.group(test); fs = []
        for s, rows in sorted(st.items()):
            if not d4.ev.event(rows[0]).startswith("fault"):
                continue
            plans = {r["plan"]: r["plan_doc"] for r in rows}
            plans.setdefault("SwapBattery", F.fv.fill_from_observation(swap, rows[0]["obs"]))
            names = sorted(plans)
            raw, p, dist = F.predict([F.fv.encode(rows[0], plans[n])[1] for n in names])
            cost = {"NOOP": 0.0, "SwapBattery": v["objective"]["c_swap_judgement"], "Replace": v["objective"]["c_robot_replace"]}
            sel = d4.selector.select([dict(name=n, feasible=True, cost=cost[n], p=float(p[i]), **{h: float(raw[h][i]) for h in ("Ts", "Es", "Uf", "Tf")})
                                      for i, n in enumerate(names)], cfg, w, delta_p=0.0)
            fs.append(dict(state=s, chosen_if_all_allowed=sel["chosen"], jhat={n: sel["raw_jhat"][n] for n in names},
                           p={n: float(p[i]) for i, n in enumerate(names)}, distance={n: float(dist[i]) for i, n in enumerate(names)}))
        res[ds] = dict(n_states=e["n_test_states"], chosen=j and e["combos"]["%s|abs" % REP]["chosen"][d4.ev.oname(d4.JUDGE)],
                       regret=j["regret"], fault_replace_picked=j["fault_replace_picked"], picks=j["picks"],
                       battery_vs_fixed=j.get("battery_vs_fixed"), handoff={k: x for k, x in e["handoff"]["test"].items() if k != "per_state"},
                       fault_states_with_swap_as_candidate=dict(
                           n=len(fs), swap_chosen=sum(x["chosen_if_all_allowed"] == "SwapBattery" for x in fs),
                           swap_out_of_range=sum(x["distance"]["SwapBattery"] > F.thr["out_of_range"]["threshold"] for x in fs), per_state=fs))
    json.dump(dict(version=v["name"], version_sha256=sha(version), datasets=res), open(out, "w"), ensure_ascii=False, indent=1)
    for ds, r in res.items():
        print(ds.split("/")[-3], "battery", r["regret"].get("battery"), "fault Replace", r["fault_replace_picked"], "handoff", r["handoff"],
              "fault+swap", {k: x for k, x in r["fault_states_with_swap_as_candidate"].items() if k != "per_state"})
    return res


if __name__ == "__main__":
    a = sys.argv[1:]
    def opt(k):                    # `--train a b --tool c` : 깃발 뒤의 값 전부(다음 깃발 전까지)
        out = []
        for i, x in enumerate(a):
            if x == k:
                j = i + 1
                while j < len(a) and not a[j].startswith("--"):
                    out.append(a[j]); j += 1
        return out
    if a[:1] == ["build"]:
        build(a[1], opt("--name")[0], opt("--train"), (opt("--parent") or [None])[0], opt("--tool"))
    elif a[:1] == ["check"]:
        v, F = open_version(a[1]); print("ok", v["name"], len(F.train), "rows", F.pred_digest[:16])
    elif a[:1] == ["regress"]:
        regress(a[1], a[2], a[3:])
    else:
        raise SystemExit(__doc__)
