"""공유 multi-head 행동 평가기 (계획 2026-10-05 §6). 모든 후보가 같은 θ 로 점수를 받는다.

  p = P(complete | x)        Ts, Es = E[makespan], E[energy | complete]
  Uf, Tf = E[total-closed], E[makespan | incomplete]
  Jhat = p*(Ts + wE*Es) + (1-p)*(C_fail + C_unclosed*Uf + tie_eps*Tf)      (selector.jhat)

상수는 objective.json 에서 읽는다. 회귀 loss 는 평균(squared_error) — Jhat 가 기대비용이어야 하므로.
예외 하나: Ts 는 absolute_error(조건부 중앙값)다 (2026-10-07 사용자 결정). 완주 판 소요시간의 꼬리가 길어
(X-wing 중앙 44.5 / 최대 452.2) 평균을 맞추면 몇 판에 끌려 후보 간 차이가 묻힌다. 그래서 Jhat 의 완주 분기는
기대비용이 아니라 **중앙값 비용을 쓴 근사**다 — raw argmin E[J] 와 갈릴 수 있는 자리다.
HGB 의 random-row early stopping 은 끈다(그룹을 가로질러 검증행을 뽑기 때문). 한 분기에 자료가 없으면
그 head 는 cold-start 이고 `cold` 에 이름이 남는다(0 으로 조용히 채우지 않는다: 반대 분기 중앙값도 아니다 —
p head 가 그 분기의 가중을 0 으로 만들 때만 무해하므로, 호출자가 `cold` 를 보고 판단한다).
"""
import os, sys
import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier, HistGradientBoostingRegressor

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.environ.get("CB_ROOT", os.path.join(_HERE, "..", "..", "..")), "src", "decision", "core"))
import objective  # noqa: E402
import selector   # noqa: E402

HP = dict(max_depth=3, max_iter=200, learning_rate=0.05, min_samples_leaf=5, l2_regularization=1.0,
          early_stopping=False, random_state=0)
HEADS = ("Ts", "Es", "Uf", "Tf")
LOSS = dict(Ts="absolute_error", Es="squared_error", Uf="squared_error", Tf="squared_error")


def w_E(cfg):
    return float(cfg["kappa"]) * float(cfg["M_ref"]) / float(cfg["E_ref"])


class MultiHead:
    def __init__(self, cfg=None):
        self.cfg = cfg or objective.load()
        self.w_E = w_E(self.cfg)
        self.cold = []

    def fit(self, X, rows):
        """rows: complete, makespan, energy_J, closed, total (X 와 같은 순서)."""
        X = np.asarray(X, float)
        comp = np.array([bool(r["complete"]) for r in rows])
        y = dict(Ts=[float(r["makespan"]) for r in rows], Es=[float(r["energy_J"]) for r in rows],
                 Uf=[float(r["total"]) - float(r["closed"]) for r in rows],
                 Tf=[float(r["makespan"]) for r in rows])
        self.cold, self.heads = [], {}
        if comp.all() or not comp.any():
            self.cold.append("p"); self.p_const = float(comp[0])
        else:
            self.heads["p"] = HistGradientBoostingClassifier(**HP).fit(X, comp.astype(int))
        for h in HEADS:
            m = comp if h in ("Ts", "Es") else ~comp
            if m.sum() == 0:
                self.cold.append(h); continue
            yy = np.asarray(y[h])[m]
            # 자료가 leaf 최소치의 두 배도 안 되면 나무가 못 쪼갠다 -> 상수(평균). 그 사실도 남긴다.
            if m.sum() < 2 * HP["min_samples_leaf"]:
                self.cold.append(h + ":const"); self.heads[h] = float(yy.mean())
            else:
                self.heads[h] = HistGradientBoostingRegressor(loss=LOSS[h], **HP).fit(X[m], yy)
        return self

    def predict(self, X):
        X = np.asarray(X, float); n = len(X); out = {}
        out["p"] = self.heads["p"].predict_proba(X)[:, 1] if "p" in self.heads else np.full(n, self.p_const)
        for h in HEADS:
            m = self.heads.get(h)
            out[h] = np.full(n, np.nan) if m is None else np.full(n, m) if isinstance(m, float) else m.predict(X)
        out["Uf"] = np.clip(out["Uf"], 0.0, None)
        # cold 분기는 p 가 그 분기의 가중을 정확히 0 으로 줄 때만 Jhat 에 안 들어간다; nan*0 을 피하려고 0 을 넣되
        # 가중이 0 이 아니면 nan 을 그대로 흘려 호출자가 보게 한다.
        s = np.where((out["p"] == 0) & np.isnan(out["Ts"]), 0.0, out["Ts"] + self.w_E * out["Es"])
        f = np.where((out["p"] == 1) & np.isnan(out["Uf"]), 0.0,
                     self.cfg["C_fail"] + self.cfg["C_unclosed"] * out["Uf"] + self.cfg["tie_eps"] * out["Tf"])
        out["Jhat"] = out["p"] * s + (1.0 - out["p"]) * f
        return out


if __name__ == "__main__":
    # 조합 수식 == objective.J (성공·실패 양 끝에서), 그리고 selector.jhat 와 일치
    cfg = objective.load(); w = w_E(cfg)
    a = selector.jhat(1.0, 25.0, 1.2e5, 0.0, 0.0, cfg, w)
    assert abs(a - objective.J(complete=True, closed=305, total=305, makespan=25.0, energy_J=1.2e5)) < 1e-9
    b = selector.jhat(0.0, 0.0, 0.0, 120.0, 40.0, cfg, w)
    assert abs(b - objective.J(complete=False, closed=185, total=305, makespan=40.0, energy_J=9e4)) < 1e-9
    rng = np.random.default_rng(0); X = rng.normal(size=(80, 3)); comp = X[:, 0] > -0.5
    rows = [dict(complete=bool(c), makespan=20 + x[1], energy_J=1e5, closed=305 if c else 200, total=305)
            for x, c in zip(X, comp)]
    m = MultiHead(cfg).fit(X, rows); o = m.predict(X)
    assert not m.cold and np.isfinite(o["Jhat"]).all() and (o["p"][comp].mean() > o["p"][~comp].mean())
    m1 = MultiHead(cfg).fit(X[comp], [r for r, c in zip(rows, comp) if c])
    assert "p" in m1.cold and "Uf" in m1.cold and np.isfinite(m1.predict(X)["Jhat"]).all()
    print("evaluator ok", m1.cold)
