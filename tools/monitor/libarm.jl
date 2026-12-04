# =============================================================================
# selfimprove 라이브러리 팔 (spec §9.1, §5.4, §0.0 R4·R8).
#
# 🔴 LLM 을 부르는 경로를 타지 않는다 — 합성 레인의 경계 함수가 아니라 CB.enact_minted! 를 직접
#    부른다(경계 함수 안에는 유료 왕복이 있다). 등록은 라이브 body 와 **같은**
#    CB.register_minted_primitive! 이고, 집행 봉투도 같다 → 재생 동등성이 구조적이다.
# 🔴 검증이 등록보다 먼저다: 실제로 등록할 바이트의 sha256 을 manifest(또는 SELFIMPROVE_ARM_SHA)
#    와 대조한 뒤에만 등록한다. 한 바이트라도 다르면 **등록 전에** 죽는다.
# 🔴 성공 판정은 `execution_ok` 하나다(R4). `handled` 는 폴백 제어용 — 둘을 섞지 말 것.
#
# 의존: CB, JSON3, HTTP, ActionRegistry, router_drives, DSPY_URL, routing_kind_of(policy.jl), minted_handled(enact.jl).
# =============================================================================
using SHA
using LinearAlgebra: norm

const LIBARMS = Dict{Int,Dict{String,Any}}()
const FORCED_ARM = Ref{Union{Nothing,Dict{String,Any}}}(nothing)
"마지막 라이브러리 팔 집행 시점 `(closed, sim_t)` — 불변식 I4(`invariants.jl`)의 기준점."
const LIBARM_ENACTED_AT = Ref{Union{Nothing,Tuple{Int,Float64}}}(nothing)

_sha(bytes) = bytes2hex(sha256(bytes))

function _manifest()
    vdir = get(ENV, "SELFIMPROVE_VERSION_DIR", "")
    isempty(vdir) && return nothing, ""
    raw = read(joinpath(vdir, "manifest.json"))
    return JSON3.read(String(copy(raw)), Dict{String,Any}), _sha(raw)
end

"""
    assert_selfimprove_version()

판이 고정된 버전(`SELFIMPROVE_VERSION_DIR` + `SELFIMPROVE_MANIFEST_SHA`)이 디스크의 manifest·레지스트리와,
라우터가 돌면 서비스 `/health` 의 `agent_version`·`manifest_sha256` 와 같은지 확인한다. 다르면 죽는다.
버전 없이 뜬 판(환경변수 없음)은 아무것도 안 한다.
"""
function assert_selfimprove_version()
    m, msha = _manifest()
    m === nothing && return
    want = get(ENV, "SELFIMPROVE_MANIFEST_SHA", "")
    msha == want || error("[selfimprove] manifest bytes sha $(msha) != pinned $(want)")
    strip(read(joinpath(ENV["SELFIMPROVE_VERSION_DIR"], "manifest.sha256"), String)) == msha ||
        error("[selfimprove] manifest.sha256 file disagrees with manifest bytes")
    _sha(read(ENV["ACTION_REGISTRY"])) == m["registry_sha256"] ||
        error("[selfimprove] ACTION_REGISTRY bytes differ from manifest registry_sha256")
    if router_drives()
        h = JSON3.read(String(HTTP.get(DSPY_URL * "/health").body))
        (get(h, :manifest_sha256, nothing) == want &&
         get(h, :agent_version, nothing) == m["version"]) ||
            error("[selfimprove] service $(DSPY_URL) serves $(get(h, :agent_version, nothing))/" *
                  "$(get(h, :manifest_sha256, nothing)); run pinned to $(m["version"])/$(want)")
    end
end

function _register_arm!(a)
    why = CB.register_minted_primitive!(; name = a["impl_name"], code = a["impl_code"],
                                        params = a["params"], surface = a["surface"],
                                        reversible = Bool(a["reversible"]))
    why === nothing || error("[libarm] arm $(a["arm_id"]) ($(a["impl_name"])) rejected: $(why)")
end

"버전의 팔 전부와 (있으면) 강제 팔 하나를 **바이트 검증 뒤** 등록한다."
function load_library_arms!()
    m, _ = _manifest()
    if m !== nothing
        vdir = ENV["SELFIMPROVE_VERSION_DIR"]
        for meta in m["arms"]
            raw = read(joinpath(vdir, "arms", "m$(meta["arm_id"]).json"))
            _sha(raw) == meta["arm_json_sha256"] ||
                error("[libarm] arms/m$(meta["arm_id"]).json bytes differ from manifest — refusing to register")
            a = JSON3.read(String(raw), Dict{String,Any})
            _register_arm!(a); LIBARMS[Int(a["arm_id"])] = a
        end
    end
    p = get(ENV, "SELFIMPROVE_ARM", "")
    if !isempty(p)
        raw = read(p)
        want = get(ENV, "SELFIMPROVE_ARM_SHA", "")
        _sha(raw) == want || error("[libarm] SELFIMPROVE_ARM bytes sha != SELFIMPROVE_ARM_SHA")
        a = JSON3.read(String(raw), Dict{String,Any})
        _register_arm!(a); FORCED_ARM[] = a
        # recovery-v3 배선 시험(2026-10-07, opt-in `RECOVERY_PLAN=1` + `RECOVERY_PLAN_FORCED_TOOL=<틀 JSON>`): 강제 팔의 이름·등록·
        # 집행 봉투는 그대로 두고 몸통만 바꾼다 — 틀을 채우고(0~k개) 미리보기를 단 뒤 통과한 첫 계획을 해석기가 옮긴다.
        local tp = get(ENV, "RECOVERY_PLAN_FORCED_TOOL", "")
        if (@isdefined RECOVERY_PLAN) && RECOVERY_PLAN && !isempty(tp)
            local tl = load_recovery_doc(tp)
            local bad = validate_tool(tl)
            isempty(bad) || error("[recovery-plan] forced tool $(tp) is invalid: " * join(bad, "; "))
            local body = env -> enact_fixture_tool!(env, tl)
            Core.eval(CB, :($(Symbol(a["impl_name"]))(env) = $(body)(env)))
            println("[recovery-plan] forced arm ", a["impl_name"], " runs through fill + preview + interpreter: tool=", tl["name"],
                    " artifact=", tool_artifact(tl))
        end
    end
    println("[libarm] loaded version_arms=", sort(collect(keys(LIBARMS))),
            " forced=", FORCED_ARM[] === nothing ? "none" : FORCED_ARM[]["role"])
end

# ---- surrogate 매크로의 basis 구현 (2026-10-03 사용자 결정) --------------------------------------
# surrogate 는 fault·battery 로 학습돼 있고 `Replace`·`SwapBattery` 를 고른다. B1 이 그 둘의 사람 작성 구현을
# 지워 집행이 `:unsupported` 였다(all3 0/60). 구현을 basis 로 쓴 기준 해법(`tools/fixtures/b4_ref_*.jl`,
# B4 에서 생성 코드와 같은 경로로 완주 확인)으로 잇는다 — 등록·집행 경로는 라이브러리 팔과 같다.
# 이름을 바꿔 등록한다: 같은 이름이면 `DEMO_SYNTH_FIXTURE` 로 그 픽스처를 넣는 판이 `already_minted` 로 거절된다.
const MACRO_BASIS = ("Replace" => ("b4_ref_fault", "surrogate_replace!"),
                     "SwapBattery" => ("b4_ref_battery", "surrogate_swap_battery!"))
const MACRO_ARMS = Dict{String,Dict{String,Any}}()

function load_macro_arms!()
    for (mac, (src, name)) in MACRO_BASIS
        code = replace(read(joinpath(@__DIR__, "..", "fixtures", src * ".jl"), String), src * "!" => name)
        a = Dict{String,Any}("arm_id" => something(findfirst(==(mac), ActionRegistry.NAME), -1), "role" => "macro_basis",
                             "impl_name" => name, "impl_code" => code, "params" => Dict{String,Any}(),
                             "surface" => "basis", "reversible" => false, "body_names" => [name],
                             "calls" => [Dict{String,Any}("primitive" => name, "args" => Dict{String,Any}())])
        _register_arm!(a); MACRO_ARMS[mac] = a
        # recovery-v3 (2026-10-07, opt-in `RECOVERY_PLAN=1`): 이름·등록·집행 봉투는 그대로 두고 몸통만 바꾼다 —
        # 사람이 쓴 함수 대신 틀(JSON)을 채운 계획을 해석기가 `apply!` 한 번으로 옮긴다(`src/decision/recovery/plan.jl`).
        if (@isdefined RECOVERY_PLAN) && RECOVERY_PLAN
            local tl = load_recovery_doc(joinpath(@__DIR__, "..", "..", "src", "decision", "recovery", "tools",
                                                  REFERENCE_TOOL_OF_MACRO[mac] * ".json"))
            local bad = validate_tool(tl)
            isempty(bad) || error("[recovery-plan] reference tool $(tl["name"]) is invalid: " * join(bad, "; "))
            # 정책 `recovery_v3`(opt-in): 틀을 다시 채우지 않고 그 결정이 고른 계획을 그대로 옮긴다(`policy_v3.jl`).
            local body = ((@isdefined RECOVERY_V3) && RECOVERY_V3) ? (env -> (V3_LLM_ACTIVE[] ? enact_reference_tool!(env, tl) : recovery_v3_enact!(env, tl))) : (env -> enact_reference_tool!(env, tl))
            Core.eval(CB, :($(Symbol(name))(env) = $(body)(env)))
            println("[recovery-plan] ", mac, " runs through the plan interpreter: tool=", tl["name"], " artifact=", tool_artifact(tl))
        end
    end
    println("[libarm] macro arms on basis: ", join(sort(collect(keys(MACRO_ARMS))), ","))
end

"사건의 종류(라우팅 라벨에서 `unknown:` 을 뗀 값). 팔의 `kind` 와 견준다 (spec §0.2 R15)."
_event_kind(truth) = replace(routing_kind_of(truth), r"^unknown:" => "")

"""
    libarm_for(truth, macro_name) -> arm dict | nothing

팔의 `kind` 와 사건의 종류가 같을 때만: 강제 팔(S1·S3)이 있으면 그것, 아니면 결정된 매크로가 id ≥ 100 인 버전 팔이면 그 팔.
레지스트리가 그 팔을 부르는데 검증된 arm 파일이 없으면 죽는다(조용히 NOOP 으로 무너지지 않게).
"""
function libarm_for(truth, macro_name)
    haskey(MACRO_ARMS, String(macro_name)) && return MACRO_ARMS[String(macro_name)]   # surrogate 매크로의 basis 구현
    local k = _event_kind(truth)
    FORCED_ARM[] !== nothing && get(FORCED_ARM[], "kind", "zone") == k && return FORCED_ARM[]
    id = findfirst(==(String(macro_name)), ActionRegistry.NAME)
    (id === nothing || id < 100) && return nothing
    haskey(LIBARMS, id) || error("[libarm] registry names arm $(id) but no verified arms/m$(id).json was loaded")
    get(LIBARMS[id], "kind", "zone") == k || return nothing
    return LIBARMS[id]
end

_sim_t(env) = try Float64(CB.sim_time(env.dt)) catch; NaN end

# ---- R2 기계 게이트 (spec §0.0 R14) -----------------------------------------------------------
# 도구 호출 동안 시뮬 시계는 멈춰 있다(D-10). 그러니 그 사이 **물리 객체**의 자세가 바뀌었다면 로봇이 나른 것이
# 아니다 — 전부 순간이동이다. 계획 쪽(start/goal config·적치원·배정)은 보지 않는다: 그것은 이동이 아니라 계획이다.
# 물리 객체 = 부품 · 로봇 · 무언가를 태운 운반 유닛 · 무언가가 놓인 조립체. 아무것도 안 붙은 조립체·운반 유닛은
# 질량 없는 틀이라 뺀다(아직 시작 안 한 조립체의 적치를 옮기는 것은 계획 변경이다).
# RVO 에이전트는 RVO 위치가 권위라 그것도 따로 잰다(씬만 바뀐 것은 다음 스텝에 되돌려진다 — 둘 다 재야 안다).

# 측정 함수는 엔진으로 옮겼다: `CB.physical_poses` · `CB.uncarried_motion`(src/safety/teleport_log.jl).

"""
    enact_libarm!(env, truth, arm) -> (handled, execution_ok, rec)

`execution_ok` = verdict 가 집행 계열 ∧ 던진 단계 없음 ∧ ¬partial ∧ 재개 성공 ∧ 재풀이 실패 아님.
body 예외는 `enact_minted!` 가 `steps[].status=:threw`·`partial=true` 로 **돌려준다** — 바깥 try 로는 못 잡는다.
"""
function enact_libarm!(env, truth, a)
    synth = Dict{String,Any}(k => a[k] for k in
        ("impl_name", "body_names", "calls", "params", "surface", "reversible"))
    synth["tool_minted"] = true; synth["synthesis_ran"] = true; synth["wrote"] = true
    before = CB.physical_poses(env)                 # 스냅샷은 시간 측정 밖(wall_s 에 안 섞인다)
    # spec §0.2 R18 ①: "확정한 변경 0건" 은 "세계가 그대로" 의 증거가 아니다 — 집행 봉투(재개·재풀이)도 세계를
    # 바꿀 수 있다. apply! 가 자기 롤백을 검증할 때 쓰는 것과 같은 지문으로 호출 전후를 직접 견준다. 못 재면 nothing.
    fp0 = try CB._world_fp(env) catch; nothing end
    t0 = time()
    r = CB.enact_minted!(env, truth, synth)
    wall = time() - t0
    # 엔진(`enact_minted!` B4)과 같은 예외: 확정된 apply! 가 스스로 놓은 객체(현장 이동의 빈 몸체·운반 유닛)는 세지 않는다.
    placed = Set{String}(id for c in r.apply if c.status === :applied for id in c.placed)
    n_moved, max_moved, by_kind = CB.uncarried_motion(before, CB.physical_poses(env); sanctioned = placed)
    world_diff = fp0 === nothing ? nothing :
                 (try String.(string.(CB._fp_diff(fp0, CB._world_fp(env)))) catch; nothing end)
    steps = [(name = String(s.name), status = String(s.status)) for s in r.steps]
    ok = CB.minted_handled_verdict_ok(r.verdict) && !any(s.status == "threw" for s in steps) &&
         !r.partial && r.resume !== :failed &&
         !(r.resolve === :infeasible || r.resolve === :commit_failed || r.resolve === :threw)
    h = minted_handled(r)
    closed = length(env.cache.closed_set)
    simt = _sim_t(env)
    rec = Dict{String,Any}("arm_id" => a["arm_id"], "role" => a["role"], "impl" => a["impl_name"],
               "artifact" => get(a, "artifact_sha256", ""), "verdict" => string(r.verdict),
               "steps" => steps, "partial" => r.partial, "resume" => string(r.resume),
               "resolve" => string(r.resolve), "reason" => String(r.reason),
               "n_applied" => count(c -> c.status === :applied, r.apply),
               "off_apply" => (hasproperty(r, :off_apply) ? r.off_apply : nothing),
               "world_diff" => world_diff,
               "handled" => h, "execution_ok" => ok,
               "wall_s" => round(wall; digits = 2), "closed_at" => closed, "sim_t" => simt,
               "uncarried_moved" => n_moved, "uncarried_max" => max_moved, "uncarried_by_kind" => by_kind)
    println("[libarm] ", JSON3.write(rec))
    LIBARM_ENACTED_AT[] = (closed, simt)
    return (handled = h, execution_ok = ok, rec = rec)
end

"""
    libarm_declined(rec) -> Bool

도구가 세계를 **그대로 두고** 돌아왔다 = 이 상태는 그 도구의 범위 밖이다 (spec §0.2 R18 ①).
참이 되려면 호출 전후 세계 지문의 차이가 **측정됐고 비어 있어야** 한다. 못 쟀거나(`nothing`), apply! 밖 쓰기가
잡혔거나 못 쟀거나, 반쯤 바꿨거나 던졌거나 나르지 않은 이동이 있으면 거절이 아니라 실패다 — 그 세계를 다른 레인에
넘기지 않는다.
"""
libarm_declined(rec) =
    rec["role"] != "macro_basis" && rec["n_applied"] == 0 && !rec["partial"] && rec["uncarried_moved"] == 0 &&
    rec["off_apply"] === false && rec["world_diff"] !== nothing && isempty(rec["world_diff"]) &&
    !any(s -> s.status == "threw", rec["steps"])
