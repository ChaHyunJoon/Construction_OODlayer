# recovery_v3 — 운용 경로 (설계 2026-10-06 §5). opt-in: `RECOVERY_V3=1` (+ `RECOVERY_OBS=2`, `RECOVERY_PLAN=1`).
#
#   사고 → 관측(2판) → 등록된 틀마다 + NOOP 을 읽기 전용으로 채우기 → 미리보기(거짓이면 후보에서 뺌)
#        → 동결된 평가기가 모든 후보를 채점 → 고르거나, 이유를 적고 넘김 → 해석기로 실행 → 결정 기록 한 건(§6.2)
#
# 등록된 틀은 `plan.jl` 의 `REFERENCE_TOOL_OF_MACRO` 둘(배터리 교체·로봇 교체)과 NOOP 뿐이다(v0). 구역 틀은 없다.
# 채점은 독립 프로세스(`tools/recovery/v3_scorer.py`)가 한다 — 해시·문턱·관측 계약이 어긋나면 그 프로세스가 죽고,
# 그러면 이 판도 죽는다(`v3_fatal`). 재명세 층이 producer 의 예외를 삼키므로 던지지 않고 프로세스를 끝낸다.
# 넘김 자리: 기본은 LLM 을 부르지 않고 NOOP 을 집행한다(`defer_mode=noop_control`). `RECOVERY_V3_DEFER=llm` 이면 기존 LLM 레인
# (`decide_all(force_dspy=…)` → 서비스 `/decide` → `enact_minted_decision!`)에 그 사건을 넘긴다(`recovery_v3_handoff`).
# `plan.jl`(과 observation 둘)이 먼저 include 돼 있어야 한다.
const V3_ROOT = normpath(joinpath(@__DIR__, "..", "..", ".."))
const V3_FREEZE = abspath(get(ENV, "RECOVERY_V3_FREEZE", ""))
const V3_SCORER = joinpath(V3_ROOT, "tools", "recovery", "v3_scorer.py")
const V3_PYTHON = joinpath(V3_ROOT, ".venv", "bin", "python")
"등록된 틀: (surrogate 의 행동 이름, 틀). 이름순 — 후보 순서가 판마다 같다."
const V3_TOOLS = [(mac, load_recovery_doc(joinpath(@__DIR__, "tools", name * ".json")))
                  for (mac, name) in sort!(collect(REFERENCE_TOOL_OF_MACRO))]
"버전 파일(`recovery-v3-version/1`, self-improve 가 만든다)이 등록한 틀: (버전의 등록 행, 틀). day4 의 freeze.json 에는 없다."
const V3_REGISTERED = let v = isfile(V3_FREEZE) ? _plain(JSON3.read(read(V3_FREEZE, String))) : Dict{String,Any}()
    [(t, load_recovery_doc(joinpath(V3_ROOT, t["path"]))) for t in get(v, "tools", Any[])]
end
# 등록된 틀은 surrogate 의 매크로가 아니다 — 옛 어휘에서 그 결정의 이름은 NOOP 으로 남고, 집행은 아래 `V3_TOOL_ARMS` 가 한다.
append!(V3_TOOLS, [("NOOP", tl) for (_, tl) in V3_REGISTERED])
"등록된 틀 이름 => 그 틀의 집행 팔(`recovery_v3_register_arms!` 이 채운다)."
const V3_TOOL_ARMS = Dict{String,Dict{String,Any}}()
"결정 번호 => 결정 기록(파일 `v3/decision_<k>.json` 과 같은 내용)."
const V3_DECISIONS = Dict{Int,Dict{String,Any}}()
"방금 고른 것: 매크로 팔의 몸통(`recovery_v3_enact!`)이 집어 간다."
const V3_PENDING = Ref{Any}(nothing)

"넘김 자리에서 하는 일: `noop`(기본 — 무료 실험, 아무것도 안 함) | `llm`(LLM 레인을 부른다 — 서비스와 유료 호출이 필요하다)."
const V3_DEFER_MODE = get(ENV, "RECOVERY_V3_DEFER", "noop")
V3_DEFER_MODE in ("noop", "llm") || error("RECOVERY_V3_DEFER must be noop or llm, got $(V3_DEFER_MODE)")
"""
누가 고르는가 (`RECOVERY_V3_MODE`). 관측·후보 채우기·미리보기·채점·집행 경로는 셋이 같고 **고르는 자리만** 다르다(비교 실험용).
  `evaluator`  기본. 채점기의 선택과 넘김 판정을 그대로 쓴다.
  `rule`       사건 종류로 고른다(`V3_RULE`). 그 계획이 집행 불가면 NOOP. 넘기지 않는다.
  `llm_only`   모든 결정을 LLM 레인에 넘긴다(`RECOVERY_V3_DEFER=llm` 필수 — 유료). 평가기의 넘김 안내 글은 붙이지 않는다.
채점기가 낸 선택은 `selection["evaluator"]` 에 남는다.
"""
const V3_MODE = get(ENV, "RECOVERY_V3_MODE", "evaluator")
V3_MODE in ("evaluator", "rule", "llm_only") || error("RECOVERY_V3_MODE must be evaluator, rule or llm_only, got $(V3_MODE)")
(V3_MODE == "llm_only" && V3_DEFER_MODE != "llm") && error("RECOVERY_V3_MODE=llm_only needs RECOVERY_V3_DEFER=llm")
"rule-based 정책: 사건 종류 => 행동. 여기 없는 종류(구역)는 NOOP."
const V3_RULE = Dict("fault" => "Replace", "battery" => "SwapBattery")

function v3_override!(rec, cands, ood, mode)
    mode == "evaluator" && return rec
    sel = rec["selection"]
    noop = findfirst(c -> c["tool"] == "noop", cands)
    sel["mode"] = mode
    sel["evaluator"] = Dict{String,Any}("enact" => rec["enact"], "defer" => sel["defer"], "defer_reasons" => sel["defer_reasons"])
    if mode == "rule"
        want = get(V3_RULE, string(get(ood, "kind", "")), "NOOP")
        i = want == "NOOP" ? noop : something(findfirst(c -> c["macro"] == want && c["applicable"], cands), noop)
        sel["rule_based"] = Dict{String,Any}("kind" => get(ood, "kind", nothing), "want" => want, "applicable" => cands[i]["macro"] == want)
        rec["enact"] = i - 1; sel["defer"] = nothing; sel["defer_reasons"] = Any[]; rec["defer_mode"] = nothing; rec["handoff_note"] = nothing
    else
        rec["enact"] = noop - 1; sel["defer"] = "llm_only"; sel["defer_reasons"] = Any[Dict{String,Any}("reason" => "llm_only")]
        rec["defer_mode"] = "noop_control"; rec["handoff_note"] = ""
    end
    return rec
end

"""
라벨 판의 강제 (`RECOVERY_V3_FORCE_AT="<결정 번호>:<후보 번호(0부터)>:<틀 이름>"`). 그 결정의 첫 시도에서만 그 후보를 집행하고 넘기지 않는다.
앞뒤 결정은 평소대로다. 후보 목록이 기록과 다르면(그 번호의 틀 이름이 다르거나 집행 불가) 아무것도 안 바꾸고 `matched=false` 만 남긴다 —
접두가 재현되지 않은 판이고, 라벨 수집(`selfimprove_v3/label.py`)이 그 판을 버린다.
"""
const V3_FORCE_AT = let s = get(ENV, "RECOVERY_V3_FORCE_AT", "")
    if isempty(s)
        nothing
    else
        p = split(s, ":")
        length(p) == 3 || error("RECOVERY_V3_FORCE_AT must be <decision>:<candidate>:<tool>, got $(s)")
        (didx = parse(Int, p[1]), cand = parse(Int, p[2]), tool = String(p[3]))
    end
end
(V3_FORCE_AT !== nothing && (V3_MODE != "evaluator" || V3_DEFER_MODE != "noop")) &&
    error("RECOVERY_V3_FORCE_AT needs RECOVERY_V3_MODE=evaluator and RECOVERY_V3_DEFER=noop (label runs are free)")

function v3_force!(rec, cands, didx, attempt, force)
    (force === nothing || didx != force.didx || attempt != 1) && return rec
    i = force.cand + 1
    ok = 1 <= i <= length(cands) && cands[i]["tool"] == force.tool && cands[i]["applicable"]
    sel = rec["selection"]
    sel["forced"] = Dict{String,Any}("candidate" => force.cand, "tool" => force.tool, "matched" => ok,
        "evaluator" => Dict{String,Any}("enact" => rec["enact"], "defer" => sel["defer"], "defer_reasons" => sel["defer_reasons"]))
    ok || return rec
    rec["enact"] = force.cand; sel["defer"] = nothing; sel["defer_reasons"] = Any[]; rec["defer_mode"] = nothing; rec["handoff_note"] = nothing
    return rec
end

"이번 결정을 LLM 레인이 맡았는가(넘김). 매크로 팔의 몸통이 읽는다 — LLM 이 고른 매크로는 정책의 계획이 아니라 기준 틀로 집행한다."
const V3_LLM_ACTIVE = Ref(false)

"다시 결정할 때 특징을 새로 재려면 사건이 필요하다 — 결정마다 호출자가 건다."
const V3_TRUTH = Ref{Any}(nothing)

v3_fatal(msg) = (println("[recovery-v3] FATAL: ", msg); flush(stdout); exit(3))

function v3_check_config()
    isfile(V3_FREEZE) || error("RECOVERY_V3=1 needs RECOVERY_V3_FREEZE=<freeze.json>")
    bytes2hex(sha256(read(V3_FREEZE))) == get(ENV, "RECOVERY_V3_FREEZE_SHA", "") ||
        error("RECOVERY_V3_FREEZE bytes sha256 != RECOVERY_V3_FREEZE_SHA")
    for (mac, tl) in V3_TOOLS
        bad = validate_tool(tl)
        isempty(bad) || error("[recovery-v3] registered tool $(tl["name"]) is invalid: " * join(bad, "; "))
    end
    for (t, tl) in V3_REGISTERED
        bytes2hex(sha256(read(joinpath(V3_ROOT, t["path"])))) == t["sha256"] || error("[recovery-v3] registered tool $(t["name"]): file bytes differ from the version file")
        tool_artifact(tl) == t["artifact"] || error("[recovery-v3] registered tool $(t["name"]): artifact $(tool_artifact(tl)) != version $(t["artifact"])")
        tl["surface"] == "atomic" || error("[recovery-v3] registered tool $(t["name"]) is not on the atomic surface")
    end
    println("[recovery-v3] policy on: tools=", join(["$(tl["name"])@$(tool_artifact(tl))" for (_, tl) in V3_TOOLS], ","),
            " freeze=", get(ENV, "RECOVERY_V3_FREEZE_SHA", "")[1:16])
end

"""
    recovery_v3_register_arms!()

등록된 틀마다 집행 팔 하나를 엔진에 올린다(매크로 팔과 같은 등록·같은 집행 봉투). 몸통은 그 결정이 고른 계획을 해석기로 옮기는
`recovery_v3_enact!` 이다 — 틀을 다시 채우지 않는다. `libarm.jl` 이 먼저 include 돼 있어야 한다.
"""
function recovery_v3_register_arms!()
    for (t, tl) in V3_REGISTERED
        name = "v3_" * replace(tl["name"], r"[^A-Za-z0-9_]" => "_") * "!"
        a = Dict{String,Any}("arm_id" => -1, "role" => "v3_tool", "impl_name" => name,
            "impl_code" => "function $(name)(env)\n    return nothing\nend\n", "params" => Dict{String,Any}(), "surface" => "basis",
            "reversible" => false, "body_names" => [name], "artifact_sha256" => t["artifact"],
            "calls" => [Dict{String,Any}("primitive" => name, "args" => Dict{String,Any}())])
        _register_arm!(a)
        local body = env -> recovery_v3_enact!(env, tl)
        Core.eval(CB, :($(Symbol(name))(env) = $(body)(env)))
        V3_TOOL_ARMS[tl["name"]] = a
        println("[recovery-v3] registered tool ", tl["name"], "@", t["artifact"], " runs as arm ", name)
    end
end
"이번 결정이 등록된 틀의 계획을 골랐으면 그 틀의 팔, 아니면 받은 것 그대로."
recovery_v3_arm(la) = (pd = V3_PENDING[]; pd === nothing ? la : get(V3_TOOL_ARMS, pd.plan["tool"]["name"], la))

"아무것도 바꾸지 않는 계획. NOOP 도 후보이고 지문이 있다."
function v3_noop_plan()
    p = Dict{String,Any}("schema" => RECOVERY_PLAN_SCHEMA,
        "tool" => Dict{String,Any}("name" => "noop", "artifact" => nothing, "surface" => "atomic"),
        "bindings" => Dict{String,Any}(), "requirements" => Any[], "changes" => Any[], "errands" => Any[],
        "resource_use" => Dict{String,Any}("battery_swaps" => 0, "robot_replacements" => 0), "write_set" => String[],
        "grounding" => nothing, "preview" => nothing)
    p["identity"] = Dict{String,Any}("plan_hash" => plan_hash(p), "observation_hash" => nothing, "interpreter" => RECOVERY_INTERPRETER)
    return p
end

"같은 틀이 같은 대상에게 이미 가고 있는가 → 사유 또는 nothing. 진행 중 심부름의 계획 사본을 읽는다(상태 전제)."
function v3_duplicate(plan)
    tgt = get(get(plan["bindings"], "target", Dict{String,Any}()), "id", nothing)
    tgt === nothing && return nothing
    # ponytail: 대상은 `target` 이라는 이름의 묶음으로 본다(등록된 틀 둘이 그렇다). 틀이 늘면 서명으로 견줄 것.
    for (_, e) in sort!(collect(CB.ERRANDS[]); by = p -> string(first(p)))
        e.status === :running || continue
        pc = get(RECOVERY_PLAN_COPIES, e.id, nothing)
        pc === nothing && continue
        pc["tool"] == plan["tool"]["name"] && get(pc, "target", nothing) == tgt &&
            return "duplicate_of_pending: decision $(pc["decision_index"]) errand $(e.id) already runs $(pc["tool"]) for $(tgt)"
    end
    return nothing
end

function _v3_preview_reasons(plan, pv)
    R = String[]
    for (q, v) in zip(plan["requirements"], pv["requirements"])
        v == "false" && push!(R, "requirement_false: " * _canon(q))
        v == "unknown" && push!(R, "requirement_unknown: " * _canon(q))
    end
    for (o, c) in zip(plan["changes"], pv["op_checks"]); c === nothing || push!(R, "op_check: $(o["op"]): $(c)"); end
    for s in pv["site_checks"]; s["ok"] || push!(R, "site_check: $(s["site"]): $(s["why"])"); end
    haskey(pv, "error") && push!(R, "preview_error: " * pv["error"])
    return R
end

"""
    v3_candidates(env, focus, out_dir, tag) -> (cands, plans)

NOOP + 등록된 틀마다 채우고 미리 본다. 읽기 전용이다(미리보기가 세계를 건드렸으면 판을 끝낸다).
못 채운 틀도 사유와 함께 목록에 남는다(분모). 채워졌지만 전제가 거짓인 계획은 점수는 받되 고를 수 없다.
"""
function v3_candidates(env, focus, out_dir, tag)
    noop = v3_noop_plan()
    cands = Any[Dict{String,Any}("tool" => "noop", "macro" => "NOOP", "applicable" => true, "filled" => true,
                                 "plan_hash" => noop["identity"]["plan_hash"], "resource_use" => noop["resource_use"])]
    plans = Any[noop]
    mkpath(joinpath(out_dir, "plans"))
    for (mac, tl) in V3_TOOLS
        f = fill_plans(env, tl; focus = focus)
        base = Dict{String,Any}("tool" => tl["name"], "artifact" => tool_artifact(tl), "macro" => mac, "fill_wall_s" => f.wall_s)
        if isempty(f.plans)
            push!(cands, merge(base, Dict{String,Any}("applicable" => false, "filled" => false, "reasons" => f.reasons)))
            push!(plans, nothing)
            continue
        end
        for p in f.plans
            pv = p["preview"] = preview_plan(env, p)
            pv["world_unchanged"] || v3_fatal("preview of $(tl["name"]) changed the world: $(pv["world_diff"])")
            reasons = _v3_preview_reasons(p, pv)
            dup = v3_duplicate(p)
            dup === nothing || push!(reasons, dup)
            path = joinpath("plans", "$(tag)_c$(length(cands)).json")
            write(joinpath(out_dir, path), JSON3.write(p))
            push!(cands, merge(base, Dict{String,Any}(
                "applicable" => isempty(reasons) && pv["verdict"] == "ok", "filled" => true, "reasons" => reasons,
                "plan_hash" => p["identity"]["plan_hash"], "plan_path" => path, "resource_use" => p["resource_use"],
                "bindings" => Dict{String,Any}(k => v["id"] for (k, v) in p["bindings"]),
                "preview_verdict" => pv["verdict"], "preview_effects" => pv["effect"], "preview_wall_s" => pv["wall_s"])))
            push!(plans, _plain(JSON3.read(JSON3.write(p))))      # 실행하는 것은 글자로 적었다 다시 읽은 계획이다
        end
    end
    return cands, plans
end

"""
    v3_decide(env, focus, ood, didx, out_dir, observe; attempt = 1, at_step = nothing) -> 결정 기록(Dict)

`observe(tag)` 는 관측 2판을 쓰고 `out_dir` 기준 경로를 돌려준다. 채점기가 죽으면 판을 끝낸다.
기록은 `v3/<tag>.json` 에 쓰고 `V3_PENDING` 에 고른 계획을 건다. 실행 칸은 비어 있다 — 집행 뒤에 닫는다.
"""
function v3_decide(env, focus, ood, didx, out_dir, observe; attempt = 1, at_step = nothing)
    t0 = time()
    tag = attempt == 1 ? "decision_$(didx)" : "decision_$(didx)_a$(attempt)"
    obs_path = observe(tag)
    cands, plans = v3_candidates(env, focus, out_dir, tag)
    mkpath(joinpath(out_dir, "v3"))
    reqf = joinpath(out_dir, "v3", tag * ".request.json"); respf = joinpath(out_dir, "v3", tag * ".json")
    req = Dict{String,Any}("decision_index" => didx, "attempt" => attempt, "at_step" => at_step, "out_dir" => out_dir,
        "run_id" => get(ENV, "DEMO_SEED", nothing), "ood" => ood,
        "observation" => Dict{String,Any}("path" => obs_path, "sha256" => bytes2hex(sha256(read(joinpath(out_dir, obs_path))))),
        "candidates" => cands)
    write(reqf, JSON3.write(req))
    ts = time()
    cmd = addenv(Cmd(`$(V3_PYTHON) $(V3_SCORER) decide $(V3_FREEZE) $(reqf) $(respf)`; dir = V3_ROOT),
                 "CB_ROOT" => V3_ROOT, "OMP_NUM_THREADS" => "1", "OPENBLAS_NUM_THREADS" => "1", "MKL_NUM_THREADS" => "1")
    success(pipeline(cmd; stdout = stdout, stderr = stderr)) || v3_fatal("scorer failed for $(tag) (see the traceback above) — no fallback")
    rec = _plain(JSON3.read(read(respf, String)))
    rec["wall_s"] = Dict{String,Any}("total" => time() - t0, "scorer" => time() - ts)
    v3_override!(rec, cands, ood, V3_MODE)
    v3_force!(rec, cands, didx, attempt, V3_FORCE_AT)
    i = rec["enact"] + 1
    V3_PENDING[] = (plan = plans[i], cand = cands[i], didx = didx, attempt = attempt, focus = focus, out_dir = out_dir,
                    observe = observe, at_step = at_step, tag = tag)
    v3_write(out_dir, tag, rec)
    sel = rec["selection"]
    println("[recovery-v3] ", JSON3.write(Dict{String,Any}("decision_index" => didx, "attempt" => attempt, "decision_id" => rec["decision_id"],
        "candidates" => [Dict("tool" => c["tool"], "applicable" => c["applicable"], "Jhat" => get(c, "Jhat", nothing),
                              "p" => haskey(c, "pred") ? c["pred"]["p"] : nothing, "reasons" => get(c, "reasons", nothing)) for c in rec["candidates"]],
        "selected" => rec["candidates"][sel["selected"] + 1]["tool"], "raw_argmin" => rec["candidates"][sel["raw_argmin"] + 1]["tool"],
        "defer" => sel["defer"], "defer_mode" => rec["defer_mode"], "enact" => cands[i]["tool"], "wall_s" => rec["wall_s"])))
    return rec
end
v3_write(out_dir, tag, rec) = write(joinpath(out_dir, "v3", tag * ".json"), JSON3.write(rec))

"""
    recovery_v3_decision(env, truth, decision, out_dir, observe) -> decision (집행할 행동 이름을 바꾼 것)

`decide_all` 이 낸 결정의 **집행할 행동**을 이 정책이 고른 것으로 바꾼다. 옛 라우터의 선택은 `router["v3_from"]` 에 남는다.
대상은 사건 이름이 아니라 그 사건이 가리키는 로봇(없으면 nothing)이다.
"""
function recovery_v3_decision(env, truth, decision, out_dir, observe)
    rt = decision.router
    didx = get(rt, "decision_index", 0)
    focus = hasproperty(truth, :robot) ? truth.robot : nothing
    V3_TRUTH[] = truth
    # `decide_all` 은 특징을 못 재면 빈 Dict 를 싣는다 — 그 위에서 채점하면 전부 기본값으로 조용히 무너진다.
    isempty(get(rt, "ood_features", Dict())) && v3_fatal("decision $(didx): ood_features is empty — the evaluator has no input")
    # 여기서 던지면 재명세 층이 삼키고 판이 조용히 이어진다 — 어떤 실패든 판을 끝낸다.
    rec = try
        v3_decide(env, focus, rt["ood_features"], didx, out_dir, observe; at_step = Int(CB.SIM_STEP[]))
    catch e
        v3_fatal("decision $(didx) failed: " * first(split(sprint(showerror, e), "\n")))
    end
    V3_DECISIONS[didx] = rec
    mac = V3_PENDING[].cand["macro"]
    rt["v3_from"] = decision.macro_name
    rt["recovery_v3"] = Dict{String,Any}("decision_id" => rec["decision_id"], "enact" => V3_PENDING[].cand["tool"],
        "defer" => rec["selection"]["defer"], "defer_mode" => rec["defer_mode"], "record" => joinpath("v3", "decision_$(didx).json"))
    return merge(decision, (macro_name = mac, policy = "recovery_v3",
        verdict = "recovery_v3: $(mac)" * (rec["selection"]["defer"] === nothing ? "" : " (deferred: $(rec["selection"]["defer"]), noop_control)")))
end

"""
    recovery_v3_handoff(env, truth, decision, nl, out_dir; decide) -> decision

넘긴 결정(`defer` 가 있다)을 LLM 레인에 맡긴다(`RECOVERY_V3_DEFER=llm` 일 때만). `decide` 는 `decide_all` 이다 —
`force_dspy` 로 라우터 판정 없이 LLM 레인을 부른다(등록 도구가 거절한 사건을 넘기는 `escalate_declined!` 와 같은 길).
돌려준 결정이 그 뒤의 기록·집행(주조 도구 또는 LLM 이 고른 매크로)을 그대로 탄다. 결정 기록에는 `defer_mode=llm` 과
`llm` 칸(원장 행을 찾는 id 둘)이 남고, 비용은 수확이 원장에서 결정 단위로 채운다.
"""
function recovery_v3_handoff(env, truth, decision, nl, out_dir; decide)
    V3_LLM_ACTIVE[] = false
    v = get(decision.router, "recovery_v3", nothing)
    (V3_DEFER_MODE == "llm" && v !== nothing && v["defer"] !== nothing) || return decision
    pd = V3_PENDING[]; rec = V3_DECISIONS[pd.didx]
    # LLM 이 읽는 관찰 글 뒤에 넘김 사유와 state 18칸을 붙인다(채점기가 만든 글 — 설계 §5.3). 없으면 판을 끝낸다(조용히 빼지 않는다).
    note = get(rec, "handoff_note", nothing)
    note isa AbstractString || v3_fatal("decision $(pd.didx) was deferred but the scorer gave no handoff_note")
    d = decide(env, truth; nl = nl * note, force_dspy = "DEFER:recovery_v3:" * v["defer"])
    V3_LLM_ACTIVE[] = true
    rt = d.router
    rec["defer_mode"] = "llm"
    rec["llm"] = Dict{String,Any}("decision_index" => get(rt, "decision_index", nothing), "macro" => d.macro_name,
        "record_id" => get(rt, "record_id", nothing), "response_id" => get(rt, "response_id", nothing),
        "handled" => nothing, "verdict" => nothing, "cost_usd" => nothing)
    rt["recovery_v3"] = merge(v, Dict{String,Any}("defer_mode" => "llm")); rt["v3_from"] = get(decision.router, "v3_from", nothing)
    v3_write(pd.out_dir, "decision_$(pd.didx)", rec)
    println("[recovery-v3] decision $(pd.didx) deferred ($(v["defer"])) → LLM lane chose $(d.macro_name)")
    return d
end
"넘긴 결정의 주조 도구 집행 결과를 `llm` 칸에 적고 실행 칸을 닫는다(정책 자신의 집행은 NOOP 이다)."
function recovery_v3_llm_executed!(didx, m, out_dir)
    V3_LLM_ACTIVE[] || return
    rec = V3_DECISIONS[didx]
    rec["llm"]["handled"] = m.handled; rec["llm"]["verdict"] = string(m.verdict)
    recovery_v3_executed!(didx, nothing, out_dir)
end

_v3_exec(r, plan) = Dict{String,Any}("status" => r.status, "why" => r.why, "errand_ids" => r.errand_ids,
    "interpreter" => RECOVERY_INTERPRETER, "plan_hash" => plan["identity"]["plan_hash"], "world_diff" => nothing, "wall_s" => nothing)

"""
    recovery_v3_enact!(env, tool; redecide = nothing) -> apply! 의 결과 기록

매크로 팔의 몸통. 방금 고른 계획을 **다시 채우지 않고** 그대로 해석기로 옮긴다. 전제가 그사이 깨졌으면(`stale`)
한 번 다시 관측·결정해서 그것을 실행하고, 또 깨지면 `stale×2` 로 넘긴다(아무것도 실행하지 않는다).
`redecide(env, pd)` 는 자체 시험이 다시 결정하는 자리를 바꿔 끼울 때만 준다.
"""
function recovery_v3_enact!(env, tool; redecide = nothing)
    pd = V3_PENDING[]
    (pd !== nothing && pd.plan["tool"]["name"] == tool["name"]) ||
        v3_fatal("the arm for $(tool["name"]) was called but the decision chose $(pd === nothing ? "nothing" : pd.plan["tool"]["name"])")
    rec = V3_DECISIONS[pd.didx]
    ctx = RECOVERY_PLAN_CTX[]
    res = _enact_plan!(env, tool, pd.plan, ctx, pd.didx)
    r = RECOVERY_LAST_ENACT[]
    rec["execution"] = _v3_exec(r, pd.plan)
    if r.status == "stale"
        rec2 = redecide === nothing ? v3_decide(env, pd.focus, Base.invokelatest(getfield(Main, :ood_features), env, V3_TRUTH[]), pd.didx,
                                                pd.out_dir, pd.observe; attempt = 2, at_step = pd.at_step) : redecide(env, pd)
        rec["retry"] = rec2
        pd2 = V3_PENDING[]
        if pd2.plan["tool"]["name"] == "noop"
            rec2["execution"] = Dict{String,Any}("status" => "noop", "world_diff" => String[], "errand_ids" => Int[],
                                                 "interpreter" => RECOVERY_INTERPRETER, "wall_s" => 0.0)
        else
            tl2 = only(tl for (_, tl) in V3_TOOLS if tl["name"] == pd2.plan["tool"]["name"])
            res = _enact_plan!(env, tl2, pd2.plan, ctx, pd.didx)
            r2 = RECOVERY_LAST_ENACT[]
            rec2["execution"] = _v3_exec(r2, pd2.plan)
            if r2.status == "stale"                      # 다시 관측해도 전제가 또 깨졌다 → 넘김(무료 실험: 아무것도 안 함)
                rec["selection"]["defer"] = "stale×2"; rec["defer_mode"] = "noop_control"
                rec["enact"] = findfirst(c -> c["tool"] == "noop", rec["candidates"]) - 1
                push!(rec["selection"]["defer_reasons"], Dict{String,Any}("reason" => "stale×2", "why" => r2.why))
            end
        end
    end
    v3_write(pd.out_dir, "decision_$(pd.didx)", rec)
    return res
end
"집행이 끝난 뒤 실행 칸을 닫는다. `envelope` = 집행 봉투의 기록(`enact_libarm!` 의 rec) 또는 nothing(NOOP)."
function recovery_v3_executed!(didx, envelope, out_dir)
    rec = get(V3_DECISIONS, didx, nothing)
    rec === nothing && return
    if rec["execution"] === nothing          # 팔이 안 불렸다 = NOOP 을 집행했다
        rec["candidates"][rec["enact"] + 1]["tool"] == "noop" || v3_fatal("decision $(didx) chose a tool but no arm ran")
        rec["execution"] = Dict{String,Any}("status" => "noop", "world_diff" => String[], "errand_ids" => Int[],
                                            "interpreter" => RECOVERY_INTERPRETER, "wall_s" => 0.0)
    elseif envelope !== nothing && rec["execution"]["world_diff"] === nothing
        rec["execution"]["world_diff"] = envelope["world_diff"]; rec["execution"]["wall_s"] = envelope["wall_s"]
        rec["execution"]["envelope"] = Dict{String,Any}(k => get(envelope, k, nothing) for k in
            ("verdict", "n_applied", "partial", "resume", "resolve", "execution_ok", "uncarried_moved", "uncarried_max"))
    end
    v3_write(out_dir, "decision_$(didx)", rec)
end

"판이 끝날 때: 심부름 결과를 같은 결정에 이어 붙이고(§6.2 followups) 건수 한 줄을 찍는다."
function recovery_v3_close!(env, out_dir)
    done = Dict(x.id => x for x in CB.errand_results(env))
    for (id, pc) in sort!(collect(RECOVERY_PLAN_COPIES); by = first)
        rec = get(V3_DECISIONS, pc["decision_index"], nothing)
        rec === nothing && continue
        x = get(done, id, nothing)
        push!(rec["followups"], Dict{String,Any}("errand_id" => id, "plan_errand_no" => pc["plan_errand_no"], "plan_hash" => pc["plan_hash"],
            "outcome" => x === nothing ? "unfinished_at_end" : string(x.outcome), "why" => x === nothing ? "" : x.why,
            "ended_step" => x === nothing ? nothing : x.ended))
    end
    n = Dict{String,Int}()
    bump(k) = (n[k] = get(n, k, 0) + 1)
    for (k, rec) in V3_DECISIONS
        v3_write(out_dir, "decision_$(k)", rec)
        s = rec["selection"]
        bump("decisions"); bump("enact:" * rec["candidates"][rec["enact"] + 1]["tool"])
        s["defer"] === nothing || bump("defer:" * s["defer"])
        s["differs_from_raw_argmin"] && bump("differs_from_raw_argmin")
        s["differs_by_feasibility"] && bump("differs_by_feasibility")
        haskey(rec, "retry") && bump("stale_retry")
    end
    println("[recovery-v3] summary ", JSON3.write(n))
end
