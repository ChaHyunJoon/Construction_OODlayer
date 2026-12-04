"""두 번째 학습 경로 — "학습 범위 밖"(uncertain)으로 넘긴 결정을 평가기의 학습 행으로 만든다.

    CB_ROOT=$PWD PYTHONPATH=tools .venv/bin/python -B -m selfimprove_v3.label probe <run-dir> [상태 수=2]   # 무료 배선 확인(묶음을 안 연다)
    CB_ROOT=$PWD PYTHONPATH=tools .venv/bin/python -B -m selfimprove_v3.label probe-judge <run-dir>

경험   큐 행 가운데 그 판의 **첫 넘김**이 uncertain 인 것. 그 앞의 결정에는 LLM 이 없었으므로 그 버전의 정책만으로 같은 상태가 무료로
       다시 만들어진다. (같은 판의 뒤쪽 넘김은 앞에 LLM 의 행동이 끼어 있다 — 다음 버전이 앞의 것을 스스로 풀면 그때 첫 넘김이 된다.)
라벨   그 결정의 집행 가능한 후보마다 판 하나: 같은 버전·같은 시드, 그 결정에서만 그 후보를 강제(`RECOVERY_V3_FORCE_AT`),
       그 뒤는 정책대로(넘김 자리에서는 아무것도 안 한다 — 무료).
행     강제가 걸렸고(`selection.forced.matched`) 그 결정의 관측 내용(`obs_key` — 벽시계 칸 제외)이 경험의 것과 같은 판만 학습 행이 된다. 아니면 버리고 사유를 센다.
관문   무료. 개발 자료(day3 validation · day4 holdout)에서 파국 선택 0건, 고장 판의 로봇 교체 선택이 부모보다 줄지 않음.
       유료 증거는 다음 블록의 배포다(`stream.py`).
상태   <D>/labels/l<n>/label.json : OPEN → LABELLED | TOO_FEW → VERSION_BUILT → ACTIVE | REJECTED
"""
import collections, hashlib, json, os, sys

ROOT = os.environ.get("CB_ROOT") or os.getcwd()
for d in ("tools", os.path.join("tools", "recovery")):
    sys.path.insert(0, os.path.join(ROOT, d))
from . import auto, cycle, online, panel, queue                     # noqa: E402

MACRO = {"noop": "NOOP", "swap_battery_reference": "SwapBattery", "replace_robot_reference": "Replace"}     # 기존 학습 행의 행동 이름
DECLARED = {"SwapBattery": (1, 0), "Replace": (0, 1)}               # (배터리 교체 수, 로봇 교체 수) — 자원 비용 항이 읽는다
DATASETS = ("results/recovery-v3/day3-20261006T1940/dataset/dataset.jsonl",
            "results/recovery-v3/day4-20261007T1326/holdout_dataset/dataset.jsonl")
ldir = lambda D, n: os.path.join(D, "labels", "l%d" % n)
batch = lambda D, n: cycle._load(os.path.join(ldir(D, n), "label.json"))
key = lambda r: (r["origin"]["version"],) + auto._origin(r) + (r["origin"]["decision_index"],)     # 같은 열쇠 = 같은 상태


def batches(D):
    d = os.path.join(D, "labels")
    return [batch(D, n) for n in sorted(int(x[1:]) for x in os.listdir(d))] if os.path.isdir(d) else []


def used(D):
    return {q for b in batches(D) for q in b["members"]}


def _advance(D, n, state, **note):
    b = batch(D, n)
    b["state"] = state; b.update(note); b.setdefault("history", []).append(dict(state=state, at=cycle.now()))
    cycle._dump(os.path.join(ldir(D, n), "label.json"), b)
    return b


def eligible(rows, used_q):
    """판마다 첫 넘김이 uncertain 인 행(관측이 있고 출처 버전이 적힌 것). 큐에는 넘긴 결정만 있으므로 판의 가장 이른 행이 첫 넘김이다."""
    first = {}
    for r in rows:
        if r["source"] not in first or r["origin"]["decision_index"] < first[r["source"]]["origin"]["decision_index"]:
            first[r["source"]] = r
    return sorted((r for r in first.values() if r["defer_reason"] == "uncertain" and not r["observation_missing"]
                   and r["origin"].get("version") and r["q_id"] not in used_q), key=lambda r: r["q_id"])


def open_batch(D, m):
    """서로 다른 상태가 m 건 이상이면 라벨 묶음을 연다. 같은 상태의 경험(같은 버전·보드·사건·시드·결정)은 하나만 라벨하고 전부 쓰인 것으로 적는다."""
    rows = eligible(queue.read(D), used(D)); seen = {}
    for r in rows:
        seen.setdefault(key(r), r)
    if len(seen) < m:
        return None
    n = len(batches(D))
    b = dict(id="l%d" % n, n=n, state="OPEN", members=[r["q_id"] for r in rows], labelled=sorted(r["q_id"] for r in seen.values()),
             history=[dict(state="OPEN", at=cycle.now())])
    cycle._dump(os.path.join(ldir(D, n), "label.json"), b)
    return b


def members(D, b):
    by = {r["q_id"]: r for r in queue.read(D)}
    return [by[q] for q in b["labelled"]]


def record_of(r):
    """그 경험의 결정 기록(후보 목록이 여기 있다)."""
    g = os.path.dirname(os.path.dirname(r["observation"]["path"]))
    return json.load(open(os.path.join(g, "v3", "decision_%d.json" % r["origin"]["decision_index"])))


def states(D, prefix, rows):
    """경험마다, 그 결정의 집행 가능한 후보마다 라벨 판 하나. 상태 이름 = <prefix><버전>_<보드>_<사건>_s<시드>__k<결정>_c<후보>."""
    out = []
    for r in rows:
        b, case, seed = auto._origin(r); k = r["origin"]["decision_index"]; v = r["origin"]["version"]
        env = dict(panel.policy_env(cycle.vpath(D, v)), RECOVERY_V3_DEFER="noop")
        arms = {"k%d_c%d" % (k, i): (dict(env, RECOVERY_V3_FORCE_AT="%d:%d:%s" % (k, i, c["tool"])), "POLICY")
                for i, c in enumerate(record_of(r)["candidates"]) if c["applicable"]}
        # 잠금 시드도 연다: 이미 배포돼 열린 경험의 재생이지 새 평가가 아니다
        out += [dict(s, q_id=r["q_id"]) for s in panel.states(prefix + v, case, [seed], [b], arms, allow_locked=True)]
    return out


def obs_key(path):
    """관측의 내용 지문. 벽시계 칸(`wall_s`)은 뺀다 — 판마다 다르고 세계의 상태가 아니다.
    (관측 파일에 경로 검사에 걸린 초가 들어 있어, 파일 지문은 같은 상태에서도 판마다 다르다. 2026-10-12 실측)"""
    def strip(x):
        if isinstance(x, dict):
            return {k: strip(v) for k, v in x.items() if k != "wall_s"}
        return [strip(v) for v in x] if isinstance(x, list) else x
    return hashlib.sha256(json.dumps(strip(json.load(open(path))), sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def not_run(skipped):
    return [n for n, w in skipped if w == "not run"]


def _why(rec, forced, same_obs, J):
    """라벨 판 하나가 학습 행이 못 되는 사유(되면 None). same_obs = 그 결정의 관측 내용이 경험의 것과 같다(`obs_key`)."""
    if rec is None:
        return "decision not reached"
    if not forced.get("matched"):
        return "candidates differ"
    if not same_obs:
        return "observation differs"
    if J is None:
        return "no score"
    st = (rec.get("execution") or {}).get("status")
    if st != ("noop" if forced["tool"] == "noop" else "applied"):
        return "not enacted (%s)" % st
    return None


def name_plans(rows, skipped):
    """같은 상태에서 같은 틀의 계획이 여럿이면 후보 번호를 붙인다. NOOP 행이 없거나 행이 하나뿐인 상태는 비교가 안 되므로 뺀다."""
    st = collections.defaultdict(list)
    for r in rows:
        st[r["state"]].append(r)
    keep = []
    for s, v in sorted(st.items()):
        if len(v) < 2 or not any(r["plan"] == "NOOP" for r in v):
            skipped += [("%s/%s" % (r["state"], r["plan"]), "state has no comparison") for r in v]
            continue
        n = collections.Counter(r["plan"] for r in v)
        for r in v:
            if n[r["plan"]] > 1:
                r["plan"] = "%s#c%d" % (r["plan"], r["candidate"])
        keep += v
    return keep


def rows_of(rows, sts, js):
    """끝난 라벨 판 → (학습 행, 버린 것 [(이름, 사유)], 상태별 서로 다른 관측 지문 수 — 1 이 아니면 그 상태의 팔끼리 접두가 달랐다)."""
    by = {r["q_id"]: r for r in rows}; out, skipped, shas = [], [], collections.defaultdict(set)
    for s in sts:
        r = by[s["q_id"]]; k = r["origin"]["decision_index"]; j = js.get(s["id"])
        sid = "%s|%s|s%d|k%d" % (r["origin"]["version"], s["group"], s["seed"], k)
        if j is None or not j.get("grid"):
            skipped.append((s["id"], "not run")); continue
        g = os.path.join(ROOT, j["grid"]); rp = os.path.join(g, "v3", "decision_%d.json" % k)
        rec = json.load(open(rp)) if os.path.exists(rp) else None
        f = ((rec or {}).get("selection") or {}).get("forced") or {}
        ok = obs_key(os.path.join(g, rec["observation"]["path"])) if rec else None
        if rec:
            shas[sid].add(ok)
        why = _why(rec, f, ok == obs_key(r["observation"]["path"]), j["result"].get("J"))
        if why:
            skipped.append((s["id"], why)); continue
        c = rec["candidates"][f["candidate"]]; res = j["result"]; plan = MACRO.get(c["tool"], c["tool"])
        if plan != "NOOP" and not c.get("plan_path"):
            raise RuntimeError("%s: the forced candidate has no plan file" % s["id"])
        ns, nr = DECLARED.get(plan, (0, 0))
        out.append(dict(
            state=sid, plan=plan, candidate=f["candidate"], run=os.path.dirname(os.path.dirname(os.path.dirname(j["grid"]))),
            ood=json.load(open(rp[:-5] + ".request.json"))["ood"],
            obs_path=os.path.relpath(os.path.join(g, rec["observation"]["path"]), ROOT),
            plan_path=os.path.relpath(os.path.join(g, c["plan_path"]), ROOT) if plan != "NOOP" else None,
            feasible=True, enacted=True, premise=True, complete=res["complete"], closed=res["closed"], total=res["n_total"],
            makespan=res["makespan"], energy_J=res["energy_J"], n_battery_swaps=ns, n_robot_replacements=nr, J_base=res["J"],
            fail_mode=res.get("fail_mode"),
            meta=dict(family="label|" + s["group"], board=s["model"], seed=s["seed"], decision_index=k, q_id=r["q_id"])))
    return name_plans(out, skipped), skipped, {k: len(v) for k, v in shas.items()}


def finish(D, n, dirs, m):
    """라벨 판이 끝난 뒤: 학습 행을 쓰고, 다시 만들어진 상태가 m 건 이상이면 LABELLED, 아니면 TOO_FEW(버전을 안 만든다)."""
    b = batch(D, n); assert b["state"] == "OPEN", b["state"]
    rows = members(D, b)
    out, skipped, shas = rows_of(rows, states(D, "lab%d" % n, rows), online.all_jobs(dirs))
    if not_run(skipped):                                                 # 감독 스크립트가 중간에 멈췄다 — 판정하지 않는다(경험이 쓰인 채 버려지지 않게)
        raise SystemExit("label batch l%d is partial: %d runs did not run (%s …) — see runs/lab%d-*/supervisor.log; nothing was judged"
                         % (n, len(not_run(skipped)), not_run(skipped)[:3], n))
    with open(os.path.join(ldir(D, n), "train_rows.jsonl"), "w", encoding="utf-8") as f:
        for r in out:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    ns = len({r["state"] for r in out})
    return _advance(D, n, "LABELLED" if ns >= m else "TOO_FEW", n_states=ns, n_rows=len(out),
                    skipped=dict(collections.Counter(w for _, w in skipped)),
                    states_whose_arms_disagree=sorted(s for s, k in shas.items() if k > 1))


def refit(D, n):
    """현재 버전의 학습 행 + 이 묶음의 라벨 행으로 같은 평가기를 다시 맞춘다. 틀은 그대로다."""
    import v3_version
    b = batch(D, n); assert b["state"] == "LABELLED", b["state"]
    parent = cycle.current(D); pv = cycle._load(cycle.vpath(D, parent))
    name = cycle.next_version(D)
    train = [t["path"] for t in pv["train"]["files"]] + [os.path.relpath(os.path.join(ldir(D, n), "train_rows.jsonl"), ROOT)]
    out = cycle.vpath(D, name); os.makedirs(os.path.dirname(out), exist_ok=True)
    v = v3_version.build(out, name, train, cycle.vpath(D, parent), [os.path.join(ROOT, t["path"]) for t in pv["tools"]])
    v3_version.open_version(out)                                         # 다시 열어 결정적으로 같은 모델인지 본다
    return _advance(D, n, "VERSION_BUILT", version=name, parent=parent, train_rows=v["train"]["rows"],
                    thresholds={k: x["threshold"] for k, x in v["handoff_thresholds"].items()},
                    parent_thresholds={k: x["threshold"] for k, x in pv["handoff_thresholds"].items()})


def gate(D, n, datasets=DATASETS):
    """무료 관문. 통과하면 버전을 활성으로 바꾼다."""
    import v3_version
    b = batch(D, n); assert b["state"] == "VERSION_BUILT", b["state"]
    v, parent = b["version"], b["parent"]; g = os.path.join(D, "gate", v); os.makedirs(g, exist_ok=True)
    R = {x: v3_version.regress(os.path.join(g, "regress_%s.json" % x), cycle.vpath(D, x), list(datasets)) for x in (parent, v)}
    picked = lambda s: int(str(s).split("/")[0])
    checks = {ds: dict(n_catastrophic=R[v][ds]["regret"]["all"]["n_catastrophic"],
                       fault_replace=R[v][ds]["fault_replace_picked"], parent_fault_replace=R[parent][ds]["fault_replace_picked"],
                       battery_regret_mean=R[v][ds]["regret"]["battery"]["mean"],
                       parent_battery_regret_mean=R[parent][ds]["regret"]["battery"]["mean"]) for ds in datasets}
    ok = all(c["n_catastrophic"] == 0 and picked(c["fault_replace"]) >= picked(c["parent_fault_replace"]) for c in checks.values())
    cycle._dump(os.path.join(g, "gate.json"), {
        "pass": ok, "practice": False, "verdict": "pass" if ok else "fail", "kind": "label refit (free)",
        "rule": "on the development datasets: no catastrophic choice, and Replace is picked on fault states at least as often as under the parent",
        "checks": checks})
    if ok:
        cycle.activate(D, v)
    return _advance(D, n, "ACTIVE" if ok else "REJECTED", verdict="pass" if ok else "fail", checks=checks)


if __name__ == "__main__":
    a = sys.argv[1:]
    if len(a) < 2 or a[0] not in ("probe", "probe-judge"):
        raise SystemExit(__doc__)
    R = os.path.abspath(a[1]); D = os.path.join(R, "loop"); pp = os.path.join(R, "labprobe.json")
    if a[0] == "probe":
        rows = eligible(queue.read(D), used(D))[:int(a[2]) if a[2:] else 2]
        json.dump([r["q_id"] for r in rows], open(pp, "w"))
        sts = states(D, "labprobe", rows)
        print(len(sts), "label runs", panel.launch(os.path.join(R, "runs"), "labprobe", sts, min(4, len(sts)), auto._deadline(), timeout_s=1800))
    else:
        by = {r["q_id"]: r for r in queue.read(D)}; rows = [by[q] for q in json.load(open(pp))]
        out, skipped, shas = rows_of(rows, states(D, "labprobe", rows), online.all_jobs(auto._dirs(R, "labprobe")))
        print(json.dumps(dict(rows=[(r["state"], r["plan"], r["complete"], r["J_base"]) for r in out], skipped=skipped,
                              distinct_observations_per_state=shas), ensure_ascii=False, indent=1))
