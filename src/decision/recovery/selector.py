"""deadband_Jbar_v3 — 선택 규칙 (계획 2026-10-05 §6).

기준은 raw argmin Jhat 다. 이 규칙이 그것과 달라지는 자리는 둘이고 둘 다 영수증에 남는다:
  1. feasible 집합 A: 실제 전제조건이 참인 후보만 남긴다 = argmin 을 **집행 가능한 행동으로 제한**한 것.
  2. 확률 deadband: pmax - p(a) <= delta_p 인 후보끼리는 완주확률을 pmax 하나로 놓고 비교한다
     = 완주확률 head 의 잡음이 C_fail(10000) 로 증폭돼 비용 순위를 뒤집는 것을 막는 **운용 근사**.
     delta_p = 0 이면 K 는 p 가 최대인 후보들뿐이다.
행동의 알려진 자원 비용 c(a) (objective_resource) 는 Jhat·Jdb 양쪽에 그대로 더한다.
사건 이름·plan 이름으로 고르는 분기는 없다. 동점은 후보 이름 정렬로 깬다(후보 순서 불변).
"""
VERSION = "deadband_Jbar_v3"
DELTA_P_GRID = (0.0, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2)


def jhat(p, Ts, Es, Uf, Tf, cfg, w_E):
    return p * (Ts + w_E * Es) + (1.0 - p) * (cfg["C_fail"] + cfg["C_unclosed"] * Uf + cfg["tie_eps"] * Tf)


def select(cands, cfg, w_E, delta_p=0.0):
    """cands: [{name, p, Ts, Es, Uf, Tf, feasible(bool), cost(float, 기본 0)}] -> 영수증 dict."""
    cands = sorted(cands, key=lambda c: c["name"])
    raw = {c["name"]: jhat(c["p"], c["Ts"], c["Es"], c["Uf"], c["Tf"], cfg, w_E) + c.get("cost", 0.0)
           for c in cands}
    raw_argmin = min(raw, key=lambda n: (raw[n], n))
    A = [c for c in cands if c.get("feasible", True)]
    if not A:
        return dict(version=VERSION, chosen=None, defer="no feasible candidate", raw_jhat=raw,
                    raw_argmin=raw_argmin, removed_infeasible=[c["name"] for c in cands])
    pmax = max(c["p"] for c in A)
    K = [c for c in A if pmax - c["p"] <= delta_p]
    jdb = {c["name"]: jhat(pmax, c["Ts"], c["Es"], c["Uf"], c["Tf"], cfg, w_E) + c.get("cost", 0.0) for c in K}
    chosen = min(jdb, key=lambda n: (jdb[n], n))
    feas_raw = {c["name"]: raw[c["name"]] for c in A}
    feas_argmin = min(feas_raw, key=lambda n: (feas_raw[n], n))
    return dict(version=VERSION, delta_p=delta_p, chosen=chosen, jdb=jdb, deadband=[c["name"] for c in K],
                pbar=pmax, raw_jhat=raw, raw_argmin=raw_argmin,
                removed_infeasible=[c["name"] for c in cands if not c.get("feasible", True)],
                differs_from_raw_argmin=chosen != raw_argmin,
                differs_by_feasibility=feas_argmin != raw_argmin,
                differs_by_deadband=chosen != feas_argmin, defer=None)


if __name__ == "__main__":
    cfg = dict(C_fail=10000.0, C_unclosed=100.0, tie_eps=0.001); w = 2.56e-6
    c = lambda n, p, Ts, Uf=10.0, **k: dict(name=n, p=p, Ts=Ts, Es=1e5, Uf=Uf, Tf=40.0, **k)
    # 잡음 수준의 p 차이(0.004)가 비용 순위를 뒤집지 않는다: raw 는 느린 a 를, deadband 는 빠른 b 를 고른다
    r = select([c("a", 0.999, 30.0), c("b", 0.995, 22.0)], cfg, w, delta_p=0.01)
    assert r["raw_argmin"] == "a" and r["chosen"] == "b" and r["differs_by_deadband"], r
    # p 우위가 크면 유지된다
    r = select([c("a", 0.99, 30.0), c("b", 0.60, 22.0)], cfg, w, delta_p=0.01)
    assert r["chosen"] == "a" and r["deadband"] == ["a"], r
    # 전부 실패해도 남은 작업(Uf)으로 고른다 — NOOP 로 무너지지 않는다
    r = select([c("NOOP", 0.0, 30.0, Uf=120.0), c("x", 0.0, 30.0, Uf=20.0)], cfg, w, delta_p=0.01)
    assert r["chosen"] == "x", r
    # 전제 거짓 후보는 빠지고 그 사실이 남는다; 후보 순서를 바꿔도 같다
    cs = [c("a", 0.9, 20.0, feasible=False), c("b", 0.9, 25.0)]
    r1, r2 = select(cs, cfg, w), select(cs[::-1], cfg, w)
    assert r1["chosen"] == "b" and r1["differs_by_feasibility"] and r1 == r2, r1
    # 알려진 자원 비용이 근소한 이득을 뒤집는다
    r = select([c("NOOP", 0.99, 22.5), c("swap", 0.99, 22.0, cost=1.0)], cfg, w)
    assert r["chosen"] == "NOOP", r
    print("selector ok")
