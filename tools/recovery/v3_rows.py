"""감독 스크립트(probe_supervisor)의 끝난 판 → 평가기 학습 행 (결정 단위. 설계 2026-10-06 §6.1 "재학습 자료").

    v3_rows.py <out.jsonl> <family> <plan-name-of-arm>=<jobs.jsonl 의 state id 접미사> [...] -- <run-dir> [...]

행 하나 = 판의 **첫 결정**(구역 판은 결정이 하나다. 둘 이상인 판은 싣지 않고 센다). 행마다 관측 2판 파일과, 틀을 집행한 판이면
그 계획 파일(미리보기 효과 포함)이 있어야 한다 — 없으면 오류다. 상태 이름은 state id 에서 팔 접미사를 뗀 것이다.
"""
import glob, json, os, sys
ROOT = os.environ.get("CB_ROOT") or os.getcwd()


def rows_of(run_dirs, family, arms):
    out, skipped = [], []
    for d in run_dirs:
        for l in open(os.path.join(d, "jobs.jsonl")):
            j = json.loads(l)
            suf = next((s for s in arms if j["state"]["id"].endswith(s)), None)
            if suf is None or j["status"] != "done":
                continue
            r, g = j["result"], os.path.join(ROOT, j["grid"])
            if r["n_decisions"] != 1 or r.get("J") is None:
                skipped.append((j["job"], "n_decisions=%s" % r["n_decisions"])); continue
            obs = os.path.join(g, "obs2", "decision_1.json")
            plans = sorted(p for p in glob.glob(os.path.join(g, "plans", "decision_1_*.json")))
            name = arms[suf]
            if not os.path.exists(obs) or (name != "NOOP") != (len(plans) == 1):
                raise RuntimeError("%s: 관측 2판 또는 계획 파일이 맞지 않는다 (obs=%s plans=%d)" % (j["job"], os.path.exists(obs), len(plans)))
            out.append(dict(
                state=j["state"]["id"][:-len(suf)], plan=name, run=os.path.relpath(d, ROOT), ood=r["decision"]["ood_features"],
                obs_path=os.path.relpath(obs, ROOT), plan_path=os.path.relpath(plans[0], ROOT) if plans else None,
                feasible=True, enacted=True, premise=True, complete=r["complete"], closed=r["closed"], total=r["n_total"],
                makespan=r["makespan"], energy_J=r["energy_J"], n_battery_swaps=0, n_robot_replacements=0, J_base=r["J"],
                fail_mode=r.get("fail_mode"), meta=dict(family=family + "|" + j["state"]["group"], board=j["state"]["model"], seed=j["state"]["seed"])))
    return out, skipped


if __name__ == "__main__":
    a = sys.argv[1:]; k = a.index("--")
    arms = {s.split("=")[1]: s.split("=")[0] for s in a[2:k]}
    rows, skipped = rows_of(a[k + 1:], a[1], arms)
    with open(a[0], "w") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print("rows", len(rows), "states", len({r["state"] for r in rows}), "skipped", skipped)
