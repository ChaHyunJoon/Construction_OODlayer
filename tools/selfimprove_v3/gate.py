"""배포 관문 — 평가 규약(docs/superpowers/specs/2026-10-04-selfimprove-eval-protocol.md §5) 그대로.

위에서부터 판정하고 앞 단계가 실패하면 뒤는 보지 않는다:
  1 안전   기존 종류(fault·battery) 판의 퇴보 0건  ·  나르지 않은 이동 0건(못 잰 판이 있으면 통과가 아니다)
  2 완주   완주율 차이 new − parent (같은 판 짝비교)의 단측 95% 하한 ≥ −5%p.
           엇갈린 판 수의 정규 근사와 시드 단위 재표집 하한을 둘 다 내고, 둘이 엇갈리면 "판정 불가"
  3 비용   판당 평균 LLM 비용이 parent 대비 50% 이상 절감. 비용을 못 잰 판이 있으면 "평가 불가"(0 으로 치지 않는다)

판 기록 한 건 = {instance, seed, case, complete, llm_cost_usd(None=미측정), uncarried(도구 실행마다의 나르지 않은 이동 수, None=미측정)}.
유료 방어: 관문과 온라인 판이 LLM 을 부를 계획이면 `RECOVERY_V3_PAID=1` 없이는 시작하지 않는다(`paid_guard`).
심사·관문 판은 **코드 지문**으로 구분한다: 묶음의 요약 파일은 계획한 판이 전부 끝났을 때만 쓰이고(부분 결과는 요약이 없다),
읽을 때 지문이 지금 코드와 다르거나 판이 모자라면 거절한다.
"""
import json, math, os, random

PAID_ENV = "RECOVERY_V3_PAID"
DELTA = -0.05
SAVING = 0.5
Z95 = 1.6448536269514722


class PaidNotAllowed(RuntimeError):
    pass


def paid_guard(planned_llm_runs, env=None):
    env = os.environ if env is None else env
    if planned_llm_runs > 0 and env.get(PAID_ENV) != "1":
        raise PaidNotAllowed("%d runs would call the LLM but %s != 1 — not started" % (planned_llm_runs, PAID_ENV))


def safety(parent, new, known_cases=("fault", "battery")):
    reg = sorted(i for i in parent if i in new and parent[i]["case"] in known_cases and parent[i]["complete"] and not new[i]["complete"])
    moved = [(i, u) for i, r in sorted(new.items()) for u in (r.get("uncarried") or []) if u]
    unmeasured = sorted(i for i, r in new.items() if r.get("uncarried") is None or any(u is None for u in r["uncarried"]))
    n_known = sum(1 for i in parent if i in new and parent[i]["case"] in known_cases)
    return dict(known_kind_runs=n_known, regressions=reg, uncarried_moves=moved[:10], n_uncarried_moves=len(moved),
                uncarried_unmeasured=unmeasured[:10], n_uncarried_unmeasured=len(unmeasured),
                # 기존 종류의 판이 하나도 없으면 "퇴보 0건"은 아무것도 말하지 않는다 — 통과가 아니라 평가 불가다
                verdict="not evaluable (no known-kind runs)" if n_known == 0 else "pass" if not (reg or moved or unmeasured) else "fail",
                **{"pass": n_known > 0 and not reg and not moved and not unmeasured})


def completion(parent, new, seed=0, n_boot=4000):
    inst = sorted(i for i in parent if i in new)
    n = len(inst)
    if n == 0:
        return dict(n=0, verdict="undetermined", why="no paired runs", **{"pass": False})
    b = sum(1 for i in inst if parent[i]["complete"] and not new[i]["complete"])          # 퇴보
    c = sum(1 for i in inst if new[i]["complete"] and not parent[i]["complete"])          # 개선
    diff = (c - b) / n
    se = math.sqrt(max(b + c - (c - b) ** 2 / n, 0.0)) / n
    lb_normal = diff - Z95 * se
    by_seed = {}
    for i in inst:
        by_seed.setdefault(parent[i]["seed"], []).append(float(new[i]["complete"]) - float(parent[i]["complete"]))
    seeds = sorted(by_seed); rng = random.Random(seed); means = []
    for _ in range(n_boot):
        d = [x for s in (rng.choice(seeds) for _ in seeds) for x in by_seed[s]]
        means.append(sum(d) / len(d))
    means.sort(); lb_boot = means[int(0.05 * n_boot)]
    ok_n, ok_b = lb_normal >= DELTA, lb_boot >= DELTA
    verdict = "pass" if ok_n and ok_b else "fail" if not ok_n and not ok_b else "undetermined"
    return dict(n=n, both=sum(1 for i in inst if parent[i]["complete"] and new[i]["complete"]), parent_only=b, new_only=c,
                neither=sum(1 for i in inst if not parent[i]["complete"] and not new[i]["complete"]),
                rate_parent=sum(parent[i]["complete"] for i in inst) / n, rate_new=sum(new[i]["complete"] for i in inst) / n,
                diff=diff, lower95_normal=lb_normal, lower95_seed_bootstrap=lb_boot, n_seeds=len(seeds), margin=DELTA, verdict=verdict,
                **{"pass": verdict == "pass"})


def cost(parent, new):
    inst = sorted(i for i in parent if i in new)
    miss = [i for i in inst if parent[i].get("llm_cost_usd") is None or new[i].get("llm_cost_usd") is None]
    if miss or not inst:
        return dict(verdict="not evaluable", why="LLM cost unmeasured in %d of %d paired runs" % (len(miss), len(inst)), **{"pass": False})
    cp = sum(parent[i]["llm_cost_usd"] for i in inst) / len(inst); cn = sum(new[i]["llm_cost_usd"] for i in inst) / len(inst)
    if cp <= 0:
        return dict(verdict="not evaluable", why="parent LLM cost is 0 — there is nothing to save", per_run_parent=cp, per_run_new=cn, **{"pass": False})
    s = 1.0 - cn / cp
    return dict(verdict="pass" if s >= SAVING else "fail", per_run_parent=cp, per_run_new=cn, saving=s, required=SAVING, **{"pass": s >= SAVING})


def judge(parent, new, known_cases=("fault", "battery")):
    out = dict(protocol="selfimprove-eval-protocol 2026-10-04 §5", n_parent=len(parent), n_new=len(new), stages=[])
    for name, f in (("safety", lambda: safety(parent, new, known_cases)), ("completion", lambda: completion(parent, new)),
                    ("cost", lambda: cost(parent, new))):
        r = f(); out[name] = r; out["stages"].append(name)
        if not r["pass"]:
            out["verdict"] = "fail at %s" % name if r.get("verdict", "fail") == "fail" else "%s: %s" % (name, r["verdict"])
            out["not_evaluated"] = [s for s in ("safety", "completion", "cost") if s not in out["stages"]]
            out["pass"] = False
            return out
    out["verdict"] = "pass"; out["not_evaluated"] = []; out["pass"] = True
    return out


# ---- 판 묶음의 요약: 전부 끝났을 때만 쓰고, 지문이 다르면 읽지 않는다 ---------------------------------------
def write_summary(path, fingerprint, planned, runs):
    """`runs` 가 계획한 판 전부를 담을 때만 쓴다. 모자라면 아무것도 안 쓰고 빠진 것을 돌려준다(부분 결과가 남지 않는다)."""
    missing = sorted(set(planned) - set(runs))
    if missing:
        return dict(written=False, missing=missing)
    tmp = path + ".tmp"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    json.dump(dict(fingerprint=fingerprint, planned=sorted(planned), runs=runs), open(tmp, "w"), ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    return dict(written=True, missing=[])


def read_summary(path, fingerprint):
    if not os.path.exists(path):
        raise RuntimeError("no finished summary at %s (a run set that died midway leaves none)" % path)
    s = json.load(open(path))
    if s["fingerprint"] != fingerprint:
        raise RuntimeError("summary %s was made by other code (%s != %s)" % (path, s["fingerprint"], fingerprint))
    if set(s["planned"]) - set(s["runs"]):
        raise RuntimeError("summary %s is partial" % path)
    return s["runs"]
