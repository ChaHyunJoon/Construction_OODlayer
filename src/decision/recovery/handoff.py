"""넘긴 결정을 받는 LLM 에게 주는 안내 글: 넘김 사유와 결정 state 18칸(칸의 뜻 포함) — 설계 2026-10-06 §5.3.
틀 생성 프롬프트(`selfimprove_v3.generalize`)와 같은 칸·같은 설명(`state_v3.DOC`)을 쓴다."""
import state_v3

REASON = {
    "coverage": "the observation has something the plan format cannot read (an unknown section or an unmeasured goal)",
    "no_arm": "no registered recovery applies here except doing nothing, and doing nothing is predicted not to finish the build",
    "uncertain": "the chosen recovery lies outside the range the evaluator was trained on",
    "stale×2": "the chosen plan's premises broke twice between deciding and executing",
}


def note(reasons, state):
    """reasons: 결정 기록의 `selection.defer_reasons`. state: `state_v3.state(...)` (18칸). -> 글."""
    L = ["", "[handoff from the learned evaluator]",
         "The evaluator that normally picks a registered recovery handed this decision to you."]
    for r in reasons:
        extra = ", ".join("%s=%s" % (k, v) for k, v in sorted(r.items()) if k != "reason" and not isinstance(v, (list, dict)))
        L.append("Reason: %s — %s%s" % (r["reason"], REASON.get(r["reason"], "(no description)"), (" (%s)" % extra) if extra else ""))
    L.append("Decision state (18 numbers, mostly 0..1; null = not measured or not applicable):")
    for k in state_v3.STATE:
        v = state.get(k)
        L.append("  %s = %s — %s" % (k, "null" if v is None else ("%.4g" % v), state_v3.DOC.get(k, "")))
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    st = {k: (None if i % 5 == 4 else i / 20.0) for i, k in enumerate(state_v3.STATE)}
    t = note([dict(reason="no_arm", p_noop=0.05, threshold=0.33)], st)
    assert all(("  %s = " % k) in t for k in state_v3.STATE) and len(state_v3.STATE) == 18, t
    assert "Reason: no_arm" in t and "p_noop=0.05" in t and "= null" in t and t.count("\n  ") == 18, t
    print("handoff selftest ok")
