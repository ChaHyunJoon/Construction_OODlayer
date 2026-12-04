# tools/monitor/decline.jl
# =============================================================================
# 등록 도구가 세계를 그대로 두고 돌아온 사건을 LLM 레인으로 넘긴다 (selfimprove spec §0.2 R18 ①).
# 그 사건은 여전히 OOD 다 — LLM 이 1회용으로 처리하고, 그 판이 큐에 쌓여 다음 일반화·갱신의 입력이 된다.
# 의존성(판정·기록·집행)은 전부 키워드로 주입한다: 이 파일은 그것만으로 단위 시험된다.
# 🔴 libarm.jl 에 두지 않는 이유: 그 파일은 LLM 경로를 갖지 않는다(test/selfimprove_libarm.jl (e)).
# =============================================================================

"""
    escalate_declined!(env, truth, la, lrec, nl; drives, decide, record, enact, delta) -> Bool

`lrec`(= `enact_libarm!` 의 기록)이 깨끗한 거절이고 라우터가 켜진 판이면 LLM 레인으로 다시 결정·기록·집행한다.
넘겨서 처리됐으면 `true`. 심사 패널(강제 팔, canonical 레인)은 `drives()` 가 거짓이라 LLM 을 부르지 않는다.
"""
function escalate_declined!(env, truth, la, lrec, nl;
                            drives = router_drives, decide = decide_all, record = record_decision!,
                            enact = enact_minted_decision!, delta = record_world_delta!)
    (libarm_declined(lrec) && drives()) || return false
    println("[libarm] arm $(la["arm_id"]) declined (world unchanged) → escalating to the LLM lane")
    local d = decide(env, truth; nl = nl, force_dspy = "DEFER:tool_declined:$(la["arm_id"])")
    record(env, truth, d, nl)
    local m = enact(env, truth, d)
    delta(m)
    return m.handled === true
end
