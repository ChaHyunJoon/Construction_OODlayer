"""P0-probe analysis: per-state candidate table, same-start check, winner changes, replicate agreement.

    .venv/bin/python tools/recovery/probe_analyze.py <run-dir> [<run-dir> ...]   # writes probe_table.json, prints a table
    .venv/bin/python tools/recovery/probe_analyze.py --selftest

    .venv/bin/python tools/recovery/probe_analyze.py --cost <c_swap>,<c_replace> <run-dir> ...   # resource-cost J
    .venv/bin/python tools/recovery/probe_analyze.py --sweep <run-dir> ...                       # c_swap sweep, no sims

Two objectives are always kept side by side: `J_base` (src/decision/core/objective.json, unchanged) and `J`
(= J_base + resource cost of the recoveries the run actually dispatched; equal to J_base when the cost is 0).
The winner of a state is argmin J over its feasible candidates A(s): candidates that actually acted and whose
state premise holds (Replace: the hit robot is faulted — read from the world, not from the event name).

A state's config may carry `group` (states that are replicates of one contrast cell: same knobs, the event
fired a few steps apart, i.e. independent continuations) and `family` (event family + board). Winner changes
are only looked for inside one family.
"""
import collections, itertools, json, os, sys

SAME_START_KEYS = ("fired", "prefire")


def jsonl(path):
    return [json.loads(l) for l in open(path, encoding="utf-8") if l.strip()] if os.path.exists(path) else []


def enacted(arm, res):
    """Did the candidate actually act on the world? NOOP acts by doing nothing."""
    if arm == "NOOP":
        return not res["libarm"]
    return any(x.get("verdict") == "admit" and (x.get("n_applied") or 0) > 0 and not x.get("partial")
               for x in res["libarm"])


sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src", "decision", "recovery"))
import objective_resource  # noqa: E402

SOC_BINS = ((0.05, "soc<0.05"), (0.12, "0.05<=soc<0.12"), (0.25, "0.12<=soc<0.25"), (9.0, "soc>=0.25"))


def resources(res):
    """Recoveries this run actually dispatched: (battery swaps, robot replacements)."""
    ok = [x for x in res.get("libarm") or [] if x.get("verdict") == "admit" and (x.get("n_applied") or 0) > 0]
    return (sum("swap_battery" in (x.get("impl") or "") for x in ok),
            sum("replace" in (x.get("impl") or "") for x in ok))


def with_cost(jobs, c_swap, c_replace):
    """Copies of the jobs with J = J_base + c_swap*swaps + c_replace*replacements (both branches of J)."""
    out = []
    for j in jobs:
        j = json.loads(json.dumps(j))
        r = j.get("result") or {}
        if "J" in r:
            r["J_base"] = r.get("J_base", r["J"])
            ns, nr = resources(r)
            r["J"] = objective_resource.J_resource(r["J_base"], ns, nr, {"c_battery_swap": c_swap, "c_robot_replace": c_replace})
        out.append(j)
    return out


def target_mode_after_event(res):
    """Mode of the hit robot at the first stream frame at/after the event step (frames are 50 steps apart)."""
    tgt, fired = (res.get("decision") or {}).get("target"), res.get("fired")
    path = os.path.join(ROOT, res.get("stream") or "")
    if not tgt or not fired or not os.path.isfile(path):
        return None
    for line in open(path, encoding="utf-8"):
        f = json.loads(line)
        if f["t"] >= fired["step"]:
            me = next((q for q in f["robots"] if q["id"].endswith("(%s)" % tgt[1:])), None)
            return None if me is None else me["mode"]
    return None


def soc_bin(res):
    soc = ((res.get("decision") or {}).get("ood_features") or {}).get("soc")
    return None if soc is None else next(name for hi, name in SOC_BINS if soc < hi)


ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))


def effect(res):
    """What the recovery did to the hit robot, read from the run's own stream (not from the plan's claim):
    charge at the first frame after the event, charge at the end, when it first came back, any replacement."""
    tgt, fired = (res.get("decision") or {}).get("target"), res.get("fired")
    path = os.path.join(ROOT, res.get("stream") or "")
    if not tgt or not fired or not os.path.isfile(path):
        return None
    soc0 = soc = restored_at = fault_cleared_at = None
    replaced = was_fault = False
    for line in open(path, encoding="utf-8"):
        f = json.loads(line)
        if f["t"] < fired["step"]:
            continue
        me = next((q for q in f["robots"] if q["id"].endswith("(%s)" % tgt[1:])), None)
        replaced = replaced or any(q.get("replacement_for") or q.get("retired") for q in f["robots"])
        if me is None:
            continue
        soc = me["soc"]
        soc0 = soc if soc0 is None else soc0
        if me["mode"] == "FAULT":
            was_fault = True
        elif was_fault and fault_cleared_at is None:
            fault_cleared_at = f["t"]
        if restored_at is None and soc > soc0 + 0.2:
            restored_at = f["t"]
    return {"soc_after_event": soc0, "soc_end": soc, "charge_restored_at_step": restored_at, "replaced": replaced,
            "fault_cleared_at_step": fault_cleared_at,
            "observed": restored_at is not None or replaced or fault_cleared_at is not None}


def tables(jobs):
    """{state_id: {"state": .., "arms": {arm: result}, "same_start": bool, "winner": arm|None, "margin": float}}"""
    out = collections.OrderedDict()
    for j in jobs:
        if j["status"] != "done":
            continue
        s = out.setdefault(j["state"]["id"], {"state": j["state"], "arms": {}})
        s["arms"][j["arm"]] = j["result"]
    for s in out.values():
        arms = s["arms"]
        ref = [json.dumps([r.get(k) for k in SAME_START_KEYS] + [(r["decision"] or {}).get("ood_features")],
                          sort_keys=True) for r in arms.values()]
        s["same_start"] = len(arms) > 1 and len(set(ref)) == 1 and all(r.get("prefire") for r in arms.values())
        s["enacted"] = {a: enacted(a, r) for a, r in arms.items()}
        s["effect"] = {a: (None if a == "NOOP" else effect(r)) for a, r in arms.items()}
        # State premise, read from the NOOP continuation of the same start (the untouched world after the event).
        s["target_mode"] = target_mode_after_event(arms["NOOP"]) if "NOOP" in arms else None
        s["target_faulted"] = s.get("state", {}).get("_test_faulted", s["target_mode"] == "FAULT")
        s["premise"] = {a: (s["target_faulted"] if a == "Replace" else True) for a in arms}
        some = next(iter(arms.values()))
        if s["state"].get("group_by") == "soc_bin":
            s["state"] = dict(s["state"], group=soc_bin(some) or s["state"].get("group", "no_soc"))
        acted = sorted((r["J"], a) for a, r in arms.items() if "J" in r and s["enacted"][a])
        scored = [x for x in acted if s["premise"][x[1]]]
        s["premise_changed_winner"] = len(scored) > 1 and acted[0][1] != scored[0][1]
        b = sorted((r.get("J_base", r["J"]), a) for a, r in arms.items() if "J" in r and s["enacted"][a] and s["premise"][a])
        s["winner_base"] = b[0][1] if len(b) > 1 else None
        s["winner"], s["margin"] = (scored[0][1], scored[1][0] - scored[0][0]) if len(scored) > 1 else (None, None)
        # The winner is argmin of the measured objective J, restricted to candidates that actually acted.
        # `raw_argmin` drops that restriction; a state where the two differ is counted, never hidden.
        allj = sorted((r["J"], a) for a, r in arms.items() if "J" in r)
        s["raw_argmin"] = allj[0][1] if allj else None
        s["raw_argmin_differs"] = bool(scored) and len(scored) > 1 and s["raw_argmin"] != s["winner"]
    return out


def groups(tabs):
    """Replicate agreement per contrast cell. For each ordered arm pair the sign of J(a)-J(b) over the replicates."""
    g = collections.OrderedDict()
    for sid, s in tabs.items():
        g.setdefault((s["state"].get("family"), s["state"].get("group", sid)), []).append(s)
    out = []
    for (family, group), ss in g.items():
        arms = sorted(set.intersection(*[{a for a in s["arms"] if "J" in s["arms"][a] and s["enacted"][a]}
                                         for s in ss]))
        pairs = {}
        for a, b in itertools.combinations(arms, 2):
            d = [s["arms"][a]["J"] - s["arms"][b]["J"] for s in ss]
            pairs["%s-%s" % (a, b)] = {"diffs": d, "all_negative": all(x < 0 for x in d),
                                       "all_positive": all(x > 0 for x in d), "min_abs": min(abs(x) for x in d)}
        winners = [s["winner"] for s in ss]
        out.append({"family": family, "group": group, "n_replicates": len(ss), "states": [s["state"]["id"] for s in ss],
                    "same_start_all": all(s["same_start"] for s in ss), "winners": winners,
                    "stable_winner": winners[0] if len(set(winners)) == 1 and winners[0] else None,
                    "complete": {a: [s["arms"][a]["complete"] for s in ss] for a in arms}, "pairs": pairs})
    return out


def reversals(grps, min_replicates=2):
    """Pairs of contrast cells in one family whose stable winners differ, both with >= min_replicates replicates
    that all agree in sign for that arm pair. `candidate` = winners differ but replication is missing/mixed."""
    out = []
    for g1, g2 in itertools.combinations(grps, 2):
        if g1["family"] != g2["family"]:
            continue
        w1 = g1["stable_winner"] or (g1["winners"][0] if g1["n_replicates"] == 1 else None)
        w2 = g2["stable_winner"] or (g2["winners"][0] if g2["n_replicates"] == 1 else None)
        if not w1 or not w2 or w1 == w2:
            continue
        key = "-".join(sorted((w1, w2)))
        p1, p2 = g1["pairs"].get(key), g2["pairs"].get(key)
        if not p1 or not p2:
            continue
        opposite = (p1["all_negative"] and p2["all_positive"]) or (p1["all_positive"] and p2["all_negative"])
        confirmed = opposite and min(g1["n_replicates"], g2["n_replicates"]) >= min_replicates and \
            g1["same_start_all"] and g2["same_start_all"]
        # a winner change that only reflects one arm failing to complete is counted apart (plan §7)
        by_completion = any(not all(g["complete"][a]) for g in (g1, g2) for a in (w1, w2))
        out.append({"family": g1["family"], "cells": [g1["group"], g2["group"]], "winners": [w1, w2],
                    "pair": key, "diffs": [p1["diffs"], p2["diffs"]], "confirmed": bool(confirmed),
                    "involves_incomplete_arm": by_completion})
    return out


def placebo_noise(tabs):
    """Noise floor per family: |J(arm) - J(NOOP)| over runs where the arm was registered and applied but no
    physical effect on the hit robot was observed, and both runs completed. Such a run differs from NOOP only
    by the disturbance an effect-less errand causes to the schedule."""
    d = collections.defaultdict(list)
    for s in tabs.values():
        n = s["arms"].get("NOOP")
        for a, e in s["effect"].items():
            r = s["arms"][a]
            if n and e and not e["observed"] and s["enacted"][a] and n["complete"] and r["complete"]:
                d[s["state"].get("family")].append(r.get("J_base", r["J"]) - n.get("J_base", n["J"]))
    return {f: {"n": len(v), "max_abs": max(abs(x) for x in v), "median_abs": sorted(abs(x) for x in v)[len(v) // 2],
                "min": min(v), "max": max(v)} for f, v in d.items()}


def constant_policies(tabs, noise):
    """Regret of always playing one arm, per family: J(arm) - min_a J(a) per state, over states where it ran."""
    out = collections.defaultdict(dict)
    fam = collections.defaultdict(list)
    for s in tabs.values():
        fam[s["state"].get("family")].append(s)
    for f, ss in fam.items():
        floor = (noise.get(f) or {}).get("max_abs")
        for arm in sorted({a for s in ss for a in s["arms"]}):
            reg = [s["arms"][arm]["J"] - min(s["arms"][a]["J"] for a in s["arms"] if s["premise"][a])
                   for s in ss if arm in s["arms"] and s["premise"][arm]]
            if not reg:
                continue
            out[f][arm] = {"n_states": len(reg), "max_regret": max(reg), "mean_regret": sum(reg) / len(reg),
                           "n_regret_above_noise": None if floor is None else sum(x > floor for x in reg)}
    return out


def probe_status(grps, rev, noise):
    """tradeoff_found: two cells of one family with opposite, replicate-consistent winners whose smallest margin on
    BOTH sides exceeds the family noise floor. inconclusive_noise: such a pair exists but a side is inside the
    floor (or no floor could be measured). no_tradeoff_observed: no replicate-consistent pair at all."""
    seen = False
    for r in rev:
        if not r["confirmed"]:
            continue
        seen = True
        floor = (noise.get(r["family"]) or {}).get("max_abs")
        r["min_margins"] = [min(abs(x) for x in d) for d in r["diffs"]]
        r["noise_floor"] = floor
        r["above_noise"] = floor is not None and all(m > floor for m in r["min_margins"])
        if r["above_noise"]:
            return "tradeoff_found"
    return "inconclusive_noise" if seen else "no_tradeoff_observed"


def analyze(run_dirs, c_swap=0.0, c_replace=0.0):
    jobs = with_cost([j for d in run_dirs for j in jsonl(os.path.join(d, "jobs.jsonl"))], c_swap, c_replace)
    tabs = tables(jobs)
    grps = groups(tabs)
    rev = reversals(grps)
    noise = placebo_noise(tabs)
    status = probe_status(grps, rev, noise)
    el = sorted(j["elapsed_s"] for j in jobs if j.get("elapsed_s"))
    return {"n_jobs": len(jobs), "n_done": sum(j["status"] == "done" for j in jobs),
            "n_error": sum(j["status"] != "done" for j in jobs), "n_states": len(tabs),
            "runtime_s": None if not el else {"n": len(el), "min": el[0], "median": el[len(el) // 2], "max": el[-1],
                                              "sum": round(sum(el), 1)},
            "cost": {"c_swap": c_swap, "c_replace": c_replace},
            "n_raw_argmin_differs": sum(s["raw_argmin_differs"] for s in tabs.values()),
            "n_premise_changed_winner": sum(s["premise_changed_winner"] for s in tabs.values()),
            "n_winner_differs_from_base_J": sum(bool(s["winner"]) and s["winner"] != s["winner_base"] for s in tabs.values()),
            "n_not_same_start": sum(not s["same_start"] for s in tabs.values()),
            "probe_status": status, "noise_floor": noise, "constant_policies": constant_policies(tabs, noise),
            "states": tabs, "groups": grps, "reversals": rev}


def show(a):
    for sid, s in a["states"].items():
        print("%-34s same_start=%-5s winner=%-12s margin=%s" % (sid, s["same_start"], s["winner"],
                                                               None if s["margin"] is None else round(s["margin"], 3)))
        for arm, r in s["arms"].items():
            f = (r["decision"] or {}).get("ood_features") or {}
            print("    %-12s enacted=%-5s complete=%-5s closed=%s/%s T=%-8s E=%-9s J=%-10s soc=%s closed_at_fire=%s" % (
                arm, s["enacted"][arm], r["complete"], r["closed"], r["n_total"], round(r["makespan"], 2),
                round(r["energy_J"]), round(r.get("J", float("nan")), 3), f.get("soc"), f.get("closed_at_fire")))
    for r in a["reversals"]:
        if r["confirmed"]:
            print("REVERSAL %s" % json.dumps(r))
    print("status", a["probe_status"], "noise", json.dumps(a["noise_floor"]))
    print("constant", json.dumps(a["constant_policies"]))
    print("runtime", a["runtime_s"], "jobs", a["n_done"], "errors", a["n_error"],
          "raw_argmin_differs", a["n_raw_argmin_differs"], "not_same_start", a["n_not_same_start"],
          "premise_changed_winner", a["n_premise_changed_winner"],
          "winner_differs_from_base_J", a["n_winner_differs_from_base_J"], "cost", a["cost"])
    for g in a["groups"]:
        print("GROUP %-22s %-16s n=%-2d winners=%s" % (g["family"], g["group"], g["n_replicates"],
                                                    dict(collections.Counter(map(str, g["winners"])))))


def _res(J, complete=True, applied=True):
    return {"J": J, "complete": complete, "fired": {"step": 1}, "prefire": {"sha256": "x"}, "decision": {}, "stream": "",
            "libarm": [{"verdict": "admit", "n_applied": 1, "partial": False}] if applied else []}


def selftest():
    def job(sid, group, arm, J, **kw):
        return {"status": "done", "state": {"id": sid, "group": group, "family": "f"}, "arm": arm,
                "result": _res(J, applied=arm != "NOOP", **kw)}
    # two cells, two replicates each, opposite stable winners -> confirmed reversal
    jobs = [job("a1", "A", "NOOP", 10), job("a1", "A", "Swap", 12), job("a2", "A", "NOOP", 10), job("a2", "A", "Swap", 11),
            job("b1", "B", "NOOP", 20), job("b1", "B", "Swap", 12), job("b2", "B", "NOOP", 21), job("b2", "B", "Swap", 12)]
    r = reversals(groups(tables(jobs)))
    assert len(r) == 1 and r[0]["confirmed"] and not r[0]["involves_incomplete_arm"], r
    # status: both sides must clear the noise floor
    assert probe_status(groups(tables(jobs)), [dict(x) for x in r], {"f": {"max_abs": 0.5}}) == "tradeoff_found"
    assert probe_status(groups(tables(jobs)), [dict(x) for x in r], {"f": {"max_abs": 1.5}}) == "inconclusive_noise"
    assert probe_status(groups(tables(jobs)), [dict(x) for x in r], {}) == "inconclusive_noise"
    assert probe_status([], [], {}) == "no_tradeoff_observed"
    # one replicate disagrees in sign -> not confirmed, and no stable winner
    jobs[3]["result"]["J"] = 9
    assert not [x for x in reversals(groups(tables(jobs))) if x["confirmed"]]
    # single replicate per cell -> candidate only
    r = reversals(groups(tables([jobs[0], jobs[1], jobs[4], jobs[5]])))
    assert len(r) == 1 and not r[0]["confirmed"], r
    # an arm that never acted is not a feasible candidate: no winner from it
    j = [job("c1", "C", "NOOP", 10), job("c1", "C", "Swap", 5)]
    j[1]["result"]["libarm"] = []
    t = tables(j + [job("c1", "C", "Other", 7)])["c1"]
    assert t["winner"] == "Other" and t["raw_argmin"] == "Swap" and t["raw_argmin_differs"], t
    assert tables(j)["c1"]["winner"] is None
    # different pre-event trace -> not the same start
    j = [job("d1", "D", "NOOP", 10), job("d1", "D", "Swap", 5)]
    j[1]["result"]["prefire"] = {"sha256": "y"}
    assert tables(j)["d1"]["same_start"] is False
    # resource cost: a dispatched swap pays c_swap, NOOP pays nothing; the base objective is kept
    jj = with_cost([job("e1", "E", "NOOP", 10), job("e1", "E", "Swap", 9)], 3.0, 6.0)
    jj[1]["result"]["libarm"][0]["impl"] = "surrogate_swap_battery!"
    jj = with_cost(jj, 3.0, 6.0)
    t = tables(jj)["e1"]
    assert t["winner"] == "NOOP" and t["winner_base"] == "Swap" and jj[1]["result"]["J_base"] == 9, t
    # premise: Replace is outside A(s) unless the hit robot is faulted, whatever its J
    j = [job("p1", "P", "NOOP", 10), job("p1", "P", "Swap", 9), job("p1", "P", "Replace", 1)]
    t = tables(j)["p1"]
    assert t["winner"] == "Swap" and t["premise_changed_winner"] and t["raw_argmin"] == "Replace", t
    for x in j:
        x["state"]["_test_faulted"] = True
    assert tables(j)["p1"]["winner"] == "Replace"
    print("selftest ok")


if __name__ == "__main__":
    if sys.argv[1:] == ["--selftest"]:
        selftest()
    elif sys.argv[1] == "--sweep":
        for c in (0, 0.25, 0.5, 1, 1.25, 1.5, 2, 2.5, 3, 3.5, 4, 4.5, 5, 5.5, 6, 8, 10):
            a = analyze(sys.argv[2:], c, 2 * c)
            print("c_swap=%-5s status=%-22s winner!=base_J in %2d states  %s" % (
                c, a["probe_status"], a["n_winner_differs_from_base_J"],
                "  ".join("%s:%s" % (g["group"], "/".join("%s%d" % (str(w)[:4], n) for w, n in sorted(
                    collections.Counter(map(str, g["winners"])).items()))) for g in a["groups"])))
    else:
        args, cs, cr, name = sys.argv[1:], 0.0, 0.0, "probe_table.json"
        if args[0] == "--cost":
            v = objective_resource.load()               # `--cost variant` = the values in objective_resource.json
            cs, cr = (v["c_battery_swap"], v["c_robot_replace"]) if args[1] == "variant" else map(float, args[1].split(","))
            args, name = args[2:], "probe_table.cost.json"
        a = analyze(args, cs, cr)                  # several run dirs are pooled; the table goes to the last one
        tmp = os.path.join(args[-1], name + ".tmp")
        json.dump(a, open(tmp, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
        os.replace(tmp, os.path.join(args[-1], name))
        show(a)
