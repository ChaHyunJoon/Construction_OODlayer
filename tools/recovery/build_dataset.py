"""반사실 판 -> 학습 행 + 라벨 요약 (recovery-v3, day2b).

    .venv/bin/python tools/recovery/build_dataset.py <out-dir> <run-dir> [<run-dir> ...]

쓰는 것: <out-dir>/dataset.jsonl (상태 × 후보 한 행), <out-dir>/label_summary.json.
행마다 기존 J(`J_base`, objective.json) 와 자원 비용 J(`J_resource`, c_swap 0.5/1.0/2.0 + 작업값) 를 둘 다 싣는다.
사건 이름(`family`)·시드는 `meta` 아래에만 있다 — 표현 인코더는 `ood`·`obs` 만 읽는다.
"""
import glob, json, os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("CB_ROOT") or os.path.normpath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools", "recovery"))
sys.path.insert(0, os.path.join(ROOT, "src", "decision", "recovery"))
import probe_analyze as pa          # noqa: E402
import objective_resource as orr    # noqa: E402

C_SWAP_GRID = (0.0, 0.5, 1.0, 2.0, 3.0)          # 0.5·1.0·2.0 은 언제나 나란히 (day2b 결정 1)
C_REPLACE_GRID = (0.0, 6.0, 20.0, 100.0)
SOC_BINS = ((0.05, "<5%"), (0.10, "5-10%"), (0.20, "10-20%"), (9.0, ">=20%"))


def load_obs(grid):
    fs = sorted(glob.glob(os.path.join(ROOT, grid, "obs", "decision_*.json")),
                key=lambda p: int(p.rsplit("_", 1)[1][:-5]))
    return (json.load(open(fs[0])), os.path.relpath(fs[0], ROOT)) if fs else (None, None)


def rows_of(run_dir):
    cfg = orr.load()
    jobs = pa.jsonl(os.path.join(run_dir, "jobs.jsonl"))
    grid = {(j["state"]["id"], j["arm"]): j["grid"] for j in jobs if j["status"] == "done"}
    out = []
    for sid, t in pa.tables(jobs).items():
        if t["state"].get("family") == "regression":
            continue
        obs_seen = []
        for arm, res in t["arms"].items():
            if "J" not in res:
                continue
            ns, nr = pa.resources(res)
            d = res.get("decision") or {}
            ood = d.get("ood_features") or {}
            obs, obs_path = load_obs(grid[(sid, arm)])
            if obs is not None:
                obs_seen.append(json.dumps({k: v for k, v in obs.items() if k != "metadata"}, sort_keys=True))
            foc = None if obs is None else next((r for r in obs["resources"] if r["id"] == obs.get("focus")), None)
            out.append(dict(
                state=sid, plan=arm, run=os.path.relpath(run_dir, ROOT) if os.path.isabs(run_dir) else run_dir,
                ood=ood, obs_path=obs_path,
                feasible=bool(t["enacted"][arm] and t["premise"][arm]), enacted=bool(t["enacted"][arm]),
                premise=bool(t["premise"][arm]), same_start=bool(t["same_start"]),
                focus_faulted=None if foc is None else bool(foc["faulted"]),
                focus_soc=None if foc is None else foc["soc"],
                focus_pending_work=None if foc is None else foc["pending_work"],
                target_faulted_stream=bool(t["target_faulted"]),
                complete=bool(res["complete"]), closed=res["closed"], total=res["n_total"],
                makespan=res["makespan"], energy_J=res["energy_J"],
                n_battery_swaps=ns, n_robot_replacements=nr, J_base=res["J"],
                J_resource=orr.J_resource(res["J"], ns, nr, cfg), resource_variant=orr.variant_hash(cfg),
                J_resource_by_c_swap={str(c): orr.J_resource(res["J"], ns, nr, dict(cfg, c_battery_swap=c))
                                      for c in C_SWAP_GRID},
                meta=dict(family=t["state"].get("family"), board=t["state"]["model"], seed=t["state"]["seed"],
                          event_step=(res.get("fired") or {}).get("step"), target=d.get("target"))))
        for r in out[-len(t["arms"]):] if t["arms"] else []:
            if r["state"] == sid:
                r["obs_same_across_plans"] = None if not obs_seen else len(set(obs_seen)) == 1
    return out


def summary(rows):
    by = {}
    for r in rows:
        by.setdefault(r["state"], {})[r["plan"]] = r
    batt = {s: a for s, a in by.items() if {"NOOP", "SwapBattery"} <= set(a) and all(x["feasible"] for x in a.values())}
    fault = {s: a for s, a in by.items() if {"NOOP", "Replace"} <= set(a)}
    binof = lambda a: next(n for hi, n in SOC_BINS if a["NOOP"]["ood"]["soc"] < hi)
    table, exc = {}, []
    for c in C_SWAP_GRID:
        row = {n: [0, 0] for _, n in SOC_BINS}
        for s, a in batt.items():
            d = a["SwapBattery"]["J_resource_by_c_swap"][str(c)] - a["NOOP"]["J_resource_by_c_swap"][str(c)]
            b = binof(a); row[b][1] += 1; row[b][0] += d < 0
            below = a["NOOP"]["ood"]["soc"] < 0.10
            if c == 1.0 and (d < 0) != below:
                n = a["NOOP"]
                exc.append(dict(state=s, soc=round(n["ood"]["soc"], 4), swap_minus_noop=round(d, 3),
                                winner="SwapBattery" if d < 0 else "NOOP", event_step=n["meta"]["event_step"],
                                progress=round(n["ood"].get("progress", float("nan")), 3),
                                target_pending=n["ood"].get("agent_pending"),
                                noop_complete=n["complete"], swap_complete=a["SwapBattery"]["complete"]))
        table[str(c)] = {b: "%d/%d" % tuple(v) for b, v in row.items()}
    ftab = {}
    for c in C_REPLACE_GRID:
        w = sum(a["Replace"]["feasible"] and a["Replace"]["J_base"] + c * a["Replace"]["n_robot_replacements"]
                < a["NOOP"]["J_base"] for a in fault.values())
        ftab[str(c)] = "%d/%d" % (w, len(fault))
    fdet = [dict(state=s, target=a["NOOP"]["meta"]["target"], event_step=a["NOOP"]["meta"]["event_step"],
                 target_pending=a["NOOP"]["ood"].get("agent_pending"),
                 noop_complete=a["NOOP"]["complete"], replace_complete=a["Replace"]["complete"],
                 replace_feasible=a["Replace"]["feasible"], premise=a["Replace"]["premise"],
                 J_noop=round(a["NOOP"]["J_base"], 3), J_replace=round(a["Replace"]["J_base"], 3))
            for s, a in sorted(fault.items())]
    socs = sorted(a["NOOP"]["ood"]["soc"] for a in batt.values())
    return dict(n_rows=len(rows), n_states=len(by), battery_states=len(batt), fault_states=len(fault),
                not_same_start=sorted({r["state"] for r in rows if not r["same_start"]}),
                infeasible_rows=[(r["state"], r["plan"]) for r in rows if not r["feasible"]],
                obs_missing=sum(r["obs_path"] is None for r in rows),
                obs_differs_across_plans=sorted({r["state"] for r in rows if r.get("obs_same_across_plans") is False}),
                soc_range=[socs[0], socs[-1]] if socs else None,
                swap_wins_by_c_swap_and_soc=table, exceptions_at_c1=sorted(exc, key=lambda e: e["soc"]),
                replace_wins_by_c_replace=ftab, fault_states_detail=fdet)


if __name__ == "__main__":
    out, runs = sys.argv[1], sys.argv[2:]
    rows = [r for d in runs for r in rows_of(d)]
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "dataset.jsonl"), "w") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    s = summary(rows); s["runs"] = runs
    json.dump(s, open(os.path.join(out, "label_summary.json"), "w"), ensure_ascii=False, indent=1)
    print(json.dumps(s, ensure_ascii=False, indent=1))
