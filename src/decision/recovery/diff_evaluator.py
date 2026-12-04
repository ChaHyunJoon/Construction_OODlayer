"""차이 학습을 얹은 평가기 (recovery-v3 day4, 결정 1 의 (a)).

  목표  d(x, a) = (Ts + w_E*Es)(a) - (Ts + w_E*Es)(NOOP)   같은 상태, 두 후보가 모두 완주한 쌍에서만.
        라벨의 차이를 직접 맞춘다(출력에서 NOOP 점수를 빼는 것이 아니다). 손실은 squared_error(평균).
  조합  완주 분기 비용(a) = 기존 head 의 NOOP 예측 + dhat(x, a).   NOOP 은 차이 0.
        p·미완주 분기(Uf, Tf)·자원 비용·선택 규칙은 그대로다 -> 고르는 것은 여전히 argmin Jhat(+알려진 비용).

읽는 것: 후보의 특징 벡터(상태 + 그 행동의 ψ)와 연산 종류(plan). 사건 이름·시드·ID 는 안 읽는다.
차이 자료가 없는 연산(학습 쌍이 한 건도 없던 것 — 지금 자료에서는 Replace)은 기존 head 로 떨어지고
`cold` 에 "diff:<연산>" 으로 남는다. 0 으로 조용히 채우지 않는다.
🔴 "둘 다 완주한 상태"로만 학습하므로 선택 편향이 있다: 한쪽이 미완주하는 상태의 완주 분기 차이는 외삽이다.
🔴 기준이 되는 NOOP 의 Ts 는 중앙값(absolute_error)이라 완주 분기는 여전히 기대비용의 근사다.
"""
import os, sys
import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import evaluator   # noqa: E402

REF = "NOOP"
VERSION = "diff-head/1"


class DiffEvaluator:
    def __init__(self, cfg=None):
        self.base = evaluator.MultiHead(cfg)
        self.cfg, self.w_E = self.base.cfg, self.base.w_E

    def _pairs(self, rows):
        by = {}
        for i, r in enumerate(rows):
            by.setdefault(r["state"], {})[r["plan"]] = i
        return [(i, a[REF]) for a in by.values() if REF in a for p, i in sorted(a.items()) if p != REF]

    def fit(self, X, rows):
        """rows: MultiHead.fit 의 칸 + state, plan."""
        X = np.asarray(X, float)
        self.base.fit(X, rows)
        S = np.array([float(r["makespan"]) + self.w_E * float(r["energy_J"]) for r in rows])
        pr = [(i, n) for i, n in self._pairs(rows) if rows[i]["complete"] and rows[n]["complete"]]
        self.ops = sorted({rows[i]["plan"] for i, _ in pr})
        self.n_pairs = len(pr)
        self.cold = list(self.base.cold)
        if len(pr) < 2 * evaluator.HP["min_samples_leaf"]:
            self.diff, self.ops = None, []
            self.cold.append("diff")
        else:
            self.diff = HistGradientBoostingRegressor(loss="squared_error", **evaluator.HP).fit(
                X[[i for i, _ in pr]], [S[i] - S[n] for i, n in pr])
        return self

    def predict(self, X, rows):
        """rows: state, plan (X 와 같은 순서). 같은 상태의 NOOP 행이 함께 있어야 차이를 얹는다."""
        X = np.asarray(X, float)
        out = self.base.predict(X)
        out["d"] = np.full(len(X), np.nan)
        cold = set()
        for i, n in self._pairs(rows):
            if self.diff is None or rows[i]["plan"] not in self.ops:
                cold.add("diff:" + rows[i]["plan"]); continue
            out["d"][i] = self.diff.predict(X[[i]])[0]
            out["Ts"][i] = out["Ts"][n] + out["d"][i]; out["Es"][i] = out["Es"][n]
        self.cold = sorted(set(self.cold) | cold)
        s = np.where((out["p"] == 0) & np.isnan(out["Ts"]), 0.0, out["Ts"] + self.w_E * out["Es"])
        f = np.where((out["p"] == 1) & np.isnan(out["Uf"]), 0.0,
                     self.cfg["C_fail"] + self.cfg["C_unclosed"] * out["Uf"] + self.cfg["tie_eps"] * out["Tf"])
        out["Jhat"] = out["p"] * s + (1.0 - out["p"]) * f
        return out


if __name__ == "__main__":
    # 두 후보에 같은 큰 상태 효과(특징에 안 보이는 것)를 더한 합성 자료: 차이 학습의 부호 일치가 기존 방식보다 높다.
    def make(n, seed):
        rng = np.random.default_rng(seed); X, rows = [], []
        for s in range(n):
            x = rng.uniform(size=3); u = rng.normal(0, 15)          # u = 두 후보가 공유하는, 안 보이는 상태 효과
            for plan, a in ((REF, 0.0), ("op", 1.0)):
                X.append(list(x) + [a])
                rows.append(dict(state=s, plan=plan, complete=True, closed=10, total=10, energy_J=1e5,
                                 makespan=60 + u + a * 4 * (x[0] - 0.5) + rng.normal(0, 0.2)))
        return np.array(X), rows
    Xtr, tr = make(70, 0); Xte, te = make(400, 1)
    m = DiffEvaluator().fit(Xtr, tr); o = m.predict(Xte, te); b = evaluator.MultiHead().fit(Xtr, tr).predict(Xte)
    true = np.array([te[i]["makespan"] - te[i - 1]["makespan"] for i in range(1, len(te), 2)])
    S = lambda o: o["Ts"] + m.w_E * o["Es"]
    agree = lambda o: float(np.mean(np.sign(S(o)[1::2] - S(o)[0::2]) == np.sign(true)))
    assert m.n_pairs == 70 and m.ops == ["op"] and "diff" not in " ".join(m.cold)
    assert np.allclose(S(o)[1::2] - S(o)[0::2], o["d"][1::2]) and np.isnan(o["d"][0::2]).all()
    assert agree(o) > agree(b) + 0.05, (agree(o), agree(b))
    # 차이 자료가 없는 연산은 기존 head 로 떨어지고 cold 에 남는다
    te2 = [dict(r, plan="other" if r["plan"] == "op" else r["plan"]) for r in te]
    o2 = m.predict(Xte, te2)
    assert "diff:other" in m.cold and np.allclose(o2["Ts"], b["Ts"]) and np.isnan(o2["d"]).all()
    print("diff_evaluator ok  sign agreement diff %.3f vs base %.3f" % (agree(o), agree(b)))
