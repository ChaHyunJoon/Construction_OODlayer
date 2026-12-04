# recovery-tool/1 의 형식 검증과 지문 — 엔진을 띄우지 않는다(self-improve v3 의 "정적 검사", 설계 2026-10-06 §6.1).
#   julia +lts --project=. tools/recovery/tool_check.jl <tool.json> [...]
# 틀마다 한 줄: {"path", "problems"(비면 통과), "artifact"(틀 지문), "name"}. 검사는 `plan.jl` 의 `validate_tool` 하나다
# (어휘 안의 연산·술어·부품만, 타입 일치, 상한). 금지 토큰 목록이 아니다. 읽을 수 없는 파일도 문제로 적는다.
const SRC = get(ENV, "RECOVERY_SRC", joinpath(@__DIR__, "..", "..", "src", "decision", "recovery"))
include(joinpath(SRC, "plan.jl"))
# `--vocabulary`: LLM 에게 광고할 어휘를 **같은 표에서** 뽑는다(원자 표면만 — 묶음 연산은 기준 틀 둘의 것이다).
if ARGS == ["--vocabulary"]
    println(JSON3.write(Dict{String,Any}(
        "tool_schema" => RECOVERY_TOOL_SCHEMA,
        "operations" => Dict(k => string.(collect(v.args)) for (k, v) in PLAN_OPS if v.surface == "atomic"),
        "predicates" => merge(Dict{String,Any}(k => string.(collect(v)) for (k, v) in PLAN_PREDS), Dict{String,Any}("all" => ["list"], "any" => ["list"], "not" => ["predicate"])),
        "errand_outcomes" => collect(PLAN_OUTCOMES), "select_sources" => Dict(k => string(v) for (k, v) in SELECT_SOURCES),
        "where_operators" => vcat(sort!(collect(keys(WHERE_OPS))), ["in_refs"]),
        "grounders" => Dict(k => Dict(string(a) => collect(b) for (a, b) in pairs(v)) for (k, v) in PLAN_GROUNDERS),
        "limits" => Dict(string(k) => v for (k, v) in pairs(PLAN_LIMITS)))))
    exit(0)
end
for p in ARGS
    out = try
        t = load_recovery_doc(p)
        Dict{String,Any}("path" => p, "problems" => validate_tool(t), "artifact" => tool_artifact(t), "name" => get(t, "name", nothing))
    catch e
        Dict{String,Any}("path" => p, "problems" => ["unreadable: " * first(split(sprint(showerror, e), "\n"))], "artifact" => nothing, "name" => nothing)
    end
    println(JSON3.write(out))
end
