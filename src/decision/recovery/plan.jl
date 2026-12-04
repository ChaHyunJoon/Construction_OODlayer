# recovery-tool/1 · recovery-plan/1 — 복구 행동을 코드가 아니라 **자료**로 적는다 (설계 2026-10-06 §3, A부).
#
#   도구 틀(tool)  대상이 비어 있는 규칙: 누구를 고를지(select) · 전제 · 지금 바꿀 것 · 시간이 걸리는 심부름
#   계획(plan)     이번 세계에 채운 것: 대상이 전부 정해져 있다. 평가·선택·실행의 단위다
#
# 해석기는 새 실행기가 아니다. 계획을 엔진의 변경 기록과 심부름 단계(goto / wait_until / act)로 옮겨
# `CB.apply!` 를 **한 번** 부른다. 닫힌 함수는 해석기가 계획에서 만든다.
# 어휘(연산·술어·점 식·고르기 원천)는 아래의 닫힌 표가 전부다. 표에 없는 것은 근사하지 않고 거절한다.
# `ConstructionBots` 를 `CB` 로 부르는 스크립트가 최상위에서 include 한다(observation.jl 과 같다).
using SHA
import JSON3

const RECOVERY_TOOL_SCHEMA = "recovery-tool/1"
const RECOVERY_PLAN_SCHEMA = "recovery-plan/1"
const RECOVERY_INTERPRETER = "1"
const PLAN_LIMITS = (select = 6, changes = 64, errands = 4, steps = 8, take = 5)
include(joinpath(@__DIR__, "site_placement.jl"))
"묶음 연산을 쓸 수 있는 틀(설계 §10 결정 1 기본값): 사람이 쓴 기준 복구 둘뿐이다."
const COMPOSITE_TOOLS = ("swap_battery_reference", "replace_robot_reference")
"surrogate 의 매크로 이름 => 그것을 옮겨 적은 기준 틀."
const REFERENCE_TOOL_OF_MACRO = Dict("SwapBattery" => "swap_battery_reference", "Replace" => "replace_robot_reference")

# 연산 이름 => (엔진의 변경 종류, 인자 타입, 표면). 검사·실행·쓰기 범위는 엔진의 `CB.CHANGE_SPECS[kind]` 가 갖는다.
const PLAN_OPS = Dict{String,NamedTuple}(
    "swap_battery"   => (kind = :swap_battery,      args = (:robot, :robot), surface = "composite"),
    "swap_body"      => (kind = :swap_body,         args = (:robot, :robot), surface = "composite"),
    "tow_robot"      => (kind = :tow_robot,         args = (:robot, :robot), surface = "composite"),
    "drop_tow"       => (kind = :drop_tow,          args = (:robot,),        surface = "composite"),
    "ban_robot"      => (kind = :ban_robot,         args = (:robot,),        surface = "composite"),
    "unban_robot"    => (kind = :unban_robot,       args = (:robot,),        surface = "composite"),
    "release_work"   => (kind = :release_work,      args = (:robot,),        surface = "composite"),
    "activate_spare" => (kind = :activate_spare,    args = (:robot,),        surface = "composite"),
    "cancel_errand"  => (kind = :cancel_errand,     args = (:robot,),        surface = "composite"),
    "set_site"       => (kind = :basis_set_site,    args = (:site, :point),  surface = "atomic"),
    "assign_task"    => (kind = :basis_assign,      args = (:robot, :int),   surface = "atomic"),
    "add_edge"       => (kind = :basis_add_edge,    args = (:int, :int),     surface = "atomic"),
    "remove_edge"    => (kind = :basis_remove_edge, args = (:int, :int),     surface = "atomic"),
)
# 술어 이름 => 인자 타입. 여기에 `all` · `any` · `not` 이 더해진다.
const PLAN_PREDS = Dict{String,Tuple}(
    "in_reach" => (:robot, :robot), "faulted" => (:robot,), "not_faulted" => (:robot,), "banned" => (:robot,),
    "not_busy" => (:robot,), "soc_below" => (:robot, :number), "stock_at_least" => (:robot, :int),
    "has_pending_work" => (:robot,), "site_movable" => (:site,), "path_clear" => (:point, :point, :number),
    "errand_outcome" => (:int, :outcome),
)
const PLAN_OUTCOMES = ("done", "failed", "timed_out", "cancelled")
# 고르기 원천 => 고른 것의 타입
const SELECT_SOURCES = Dict("focus" => :robot, "spares" => :robot, "robots" => :robot, "sites" => :site, "nav_goals" => :goal)
# 자리 찾기 부품(이름/판) => 인자 이름과 범위. 탐색 코드는 엔진 쪽 부품에 있고 틀은 이름과 인자로만 부른다.
const PLAN_GROUNDERS = Dict("site_placement/1" => (pattern = ("ring",), nested = ("same_offset",), objective = ("first_fit",)))
const WHERE_OPS = Dict{String,Function}("eq" => isequal, "ne" => !isequal, "lt" => <, "le" => <=, "gt" => >, "ge" => >=,
                                        "in" => (a, b) -> a in b)

"시작한 심부름마다의 계획 사본: 엔진의 심부름 번호 => (계획 지문, 계획 안 심부름 번호, 결정 번호, 틀 이름)."
const RECOVERY_PLAN_COPIES = Dict{Int,Dict{String,Any}}()
"이번 결정의 맥락 `(decision_index, out_dir)`. 호출자가 집행 직전에 건다(없으면 nothing)."
const RECOVERY_PLAN_CTX = Ref{Any}(nothing)
"`_enact_plan!` 이 마지막으로 받은 해석기 결과 `(status, why, result, errand_ids)`. 정책 `recovery_v3` 가 실행 칸에 옮겨 적는다."
const RECOVERY_LAST_ENACT = Ref{Any}(nothing)

# ---- 자료 다루기 --------------------------------------------------------------------------------
_plain(x::AbstractDict) = Dict{String,Any}(string(k) => _plain(v) for (k, v) in pairs(x))
_plain(x::Union{AbstractVector,Tuple}) = Any[_plain(v) for v in x]
_plain(x::Symbol) = string(x)
_plain(x) = x
"열쇠를 정렬한 한 줄 JSON — 지문은 이 글자열에서 나온다."
_canon(x::AbstractDict) = "{" * join((JSON3.write(k) * ":" * _canon(x[k]) for k in sort!(collect(keys(x)))), ",") * "}"
_canon(x::AbstractVector) = "[" * join((_canon(v) for v in x), ",") * "]"
_canon(x) = JSON3.write(x)
_sha16(s) = bytes2hex(sha256(s))[1:16]
load_recovery_doc(path) = _plain(JSON3.read(read(path, String)))
tool_artifact(tool) = _sha16(_canon(tool))
plan_hash(plan) = _sha16(_canon(Dict{String,Any}(k => plan[k] for k in ("tool", "bindings", "requirements", "changes", "errands"))))

# ---- 형식 검증 (틀과 계획이 같은 검사를 지난다) ----------------------------------------------------
_is_xy(p) = p isa AbstractVector && length(p) == 2 && all(x -> x isa Real && isfinite(x), p)
function _check_point!(P, p, types, at; literal::Bool)
    _is_xy(p) && return
    !literal && p isa AbstractString && get(types, p, nothing) === :each_point && return
    literal && return push!(P, "$(at): a plan carries points as [x, y] numbers, got $(repr(p))")
    (p isa AbstractDict && length(p) == 1) || return push!(P, "$(at): point expression not in vocabulary: $(repr(p))")
    k, v = first(p)
    if k in ("pos", "slot")
        get(types, v, nothing) === :robot || push!(P, "$(at): $(k) needs a bound robot, got $(repr(v))")
    elseif k == "site"
        get(types, v, nothing) === :site || push!(P, "$(at): site needs a bound site, got $(repr(v))")
    elseif k == "toward"
        (v isa AbstractVector && length(v) == 3 && v[3] isa Real) || return push!(P, "$(at): toward takes [from, to, distance]")
        _check_point!(P, v[1], types, at; literal = false); _check_point!(P, v[2], types, at; literal = false)
    else
        push!(P, "$(at): point expression not in vocabulary: $(k)")
    end
end
function _check_arg!(P, a, t, types, at; literal::Bool)
    if t in (:robot, :site)
        (a isa AbstractString && get(types, a, nothing) === t) || push!(P, "$(at): $(repr(a)) is not a bound $(t)")
    elseif t === :int
        a isa Integer || push!(P, "$(at): expected an integer, got $(repr(a))")
    elseif t === :number
        (a isa Real && !(a isa Bool)) || push!(P, "$(at): expected a number, got $(repr(a))")
    elseif t === :outcome
        a in PLAN_OUTCOMES || push!(P, "$(at): outcome must be one of $(PLAN_OUTCOMES)")
    else
        _check_point!(P, a, types, at; literal = literal)
    end
end
function _check_pred!(P, q, types)
    q isa AbstractDict || return push!(P, "predicate must be an object, got $(repr(q))")
    for k in ("all", "any")
        haskey(q, k) && return (q[k] isa AbstractVector ? foreach(x -> _check_pred!(P, x, types), q[k]) : push!(P, "$(k) takes a list"))
    end
    haskey(q, "not") && return _check_pred!(P, q["not"], types)
    sig = get(PLAN_PREDS, get(q, "pred", nothing), nothing)
    sig === nothing && return push!(P, "predicate not in vocabulary: $(repr(get(q, "pred", nothing)))")
    args = get(q, "args", Any[])
    length(args) == length(sig) || return push!(P, "$(q["pred"]) takes $(length(sig)) arguments, got $(length(args))")
    for (a, t) in zip(args, sig); _check_arg!(P, a, t, types, q["pred"]; literal = false); end     # 술어의 점은 그때의 세계에서 읽는다
end
function _check_op!(P, o, types, composite; literal)
    o isa AbstractDict || return push!(P, "operation must be an object, got $(repr(o))")
    sp = get(PLAN_OPS, get(o, "op", nothing), nothing)
    sp === nothing && return push!(P, "operation not in vocabulary: $(repr(get(o, "op", nothing)))")
    sp.surface == "composite" && !composite && push!(P, "$(o["op"]) is a composite operation — only the reference tools may use it")
    args = get(o, "args", Any[])
    length(args) == length(sp.args) || return push!(P, "$(o["op"]) takes $(length(sp.args)) arguments, got $(length(args))")
    for (a, t) in zip(args, sp.args); _check_arg!(P, a, t, types, o["op"]; literal = literal); end
end
"전제·변경·심부름 세 칸의 검사. `literal` = 계획인가(점이 숫자로 정해져 있어야 한다)."
function _check_body!(P, d, types; literal::Bool)
    composite = get(d, "surface", get(get(d, "tool", Dict()), "surface", "atomic")) == "composite"
    for k in ("requirements", "changes", "errands")
        get(d, k, nothing) isa AbstractVector || return push!(P, "missing list: $(k)")
    end
    foreach(q -> _check_pred!(P, q, types), d["requirements"])
    length(d["changes"]) <= PLAN_LIMITS.changes || push!(P, "more than $(PLAN_LIMITS.changes) changes")
    foreach(o -> _check_op!(P, o, types, composite; literal = literal), d["changes"])
    length(d["errands"]) <= PLAN_LIMITS.errands || push!(P, "more than $(PLAN_LIMITS.errands) errands")
    for (i, e) in enumerate(d["errands"])
        at = "errand $(i)"
        (e isa AbstractDict && get(types, get(e, "actor", nothing), nothing) === :robot) || (push!(P, "$(at): actor is not a bound robot"); continue)
        (get(e, "budget_steps", nothing) isa Integer && e["budget_steps"] >= 1) || push!(P, "$(at): budget_steps must be a positive integer")
        st = get(e, "steps", nothing)
        (st isa AbstractVector && 1 <= length(st) <= PLAN_LIMITS.steps) || (push!(P, "$(at): needs 1 to $(PLAN_LIMITS.steps) steps"); continue)
        for s in st
            (s isa AbstractDict && get(s, "max_steps", nothing) isa Integer && s["max_steps"] >= 1) ||
                (push!(P, "$(at): every step is an object with a positive integer max_steps"); continue)
            kind = get(s, "kind", nothing)
            if kind == "goto"
                t = get(s, "target", nothing)
                if t isa AbstractDict && haskey(t, "robot")
                    get(types, t["robot"], nothing) === :robot || push!(P, "$(at): goto robot $(repr(t["robot"])) is not bound")
                elseif t isa AbstractDict && haskey(t, "point")
                    _check_point!(P, t["point"], types, "$(at) goto"; literal = literal)
                else
                    push!(P, "$(at): goto target is {\"robot\": name} or {\"point\": …}")
                end
            elseif kind == "wait"
                _check_pred!(P, get(s, "until", nothing), types)
            elseif kind == "act"
                get(s, "guard", nothing) === nothing || _check_pred!(P, s["guard"], types)
                ops = get(s, "ops", nothing)
                ops isa AbstractVector ? foreach(o -> _check_op!(P, o, types, composite; literal = literal), ops) : push!(P, "$(at): act needs ops")
            else
                push!(P, "$(at): step kind not in vocabulary: $(repr(kind))")
            end
        end
    end
end

_list_ref_ok(ref, lists) = ref isa AbstractString && count(==('.'), ref) == 1 && haskey(lists, first(split(ref, ".")))
"틀이 형식을 지키는가 → 문제 목록(비면 통과)."
function validate_tool(tool)
    P = String[]
    tool isa AbstractDict || return ["tool must be an object"]
    get(tool, "schema", nothing) == RECOVERY_TOOL_SCHEMA || push!(P, "schema must be $(RECOVERY_TOOL_SCHEMA)")
    get(tool, "name", nothing) isa AbstractString || push!(P, "missing name")
    sf = get(tool, "surface", nothing)
    sf in ("atomic", "composite") || push!(P, "surface must be atomic or composite")
    sf == "composite" && !(get(tool, "name", "") in COMPOSITE_TOOLS) && push!(P, "the composite surface is open only to $(join(COMPOSITE_TOOLS, ", "))")
    sel = get(tool, "select", nothing)
    (sel isa AbstractVector && length(sel) <= PLAN_LIMITS.select) || return push!(P, "select must be a list of at most $(PLAN_LIMITS.select) entries")
    types = Dict{String,Symbol}(); lists = Dict{String,Symbol}()
    for s in sel
        (s isa AbstractDict && get(s, "bind", nothing) isa AbstractString) || (push!(P, "select entry needs bind"); continue)
        src = get(s, "from", nothing)
        haskey(SELECT_SOURCES, src) || (push!(P, "select source not in vocabulary: $(repr(src))"); continue)
        haskey(types, s["bind"]) && push!(P, "binding $(s["bind"]) is selected twice")
        for w in get(s, "where", Any[])
            (w isa AbstractDict && haskey(w, "field") && count(k -> haskey(WHERE_OPS, k) || k == "in_refs", keys(w)) == 1) ||
                push!(P, "select $(s["bind"]): where is {\"field\": …, one of $(join(sort!(collect(keys(WHERE_OPS))), "|"))|in_refs: value}")
            w isa AbstractDict && haskey(w, "in_refs") && (_list_ref_ok(w["in_refs"], lists) ||
                push!(P, "select $(s["bind"]): in_refs needs \"<list binding selected earlier>.<field>\""))
        end
        for o in get(s, "order", Any[])
            if o isa AbstractDict && haskey(o, "dist_to")
                get(types, o["dist_to"], nothing) === :robot || push!(P, "select $(s["bind"]): dist_to needs a robot bound earlier")
            elseif !(o isa AbstractDict && haskey(o, "field"))
                push!(P, "select $(s["bind"]): order is {\"dist_to\": name} or {\"field\": name}")
            end
        end
        (get(s, "nth", 1) isa Integer && 1 <= get(s, "nth", 1) <= 5) || push!(P, "select $(s["bind"]): nth must be 1 to 5")
        ra = get(s, "require_all_of", nothing)
        ra === nothing || _list_ref_ok(ra, lists) || push!(P, "select $(s["bind"]): require_all_of needs \"<list binding selected earlier>.<field>\"")
        if get(s, "all", false) === true          # 걸러진 것 전부를 묶는다 — 연산의 인자로는 못 쓰고 다른 고르기·자리 찾기가 참조한다
            src == "focus" && push!(P, "select $(s["bind"]): focus is a single target")
            lists[s["bind"]] = SELECT_SOURCES[src]; types[s["bind"]] = :list
        else
            ra === nothing || push!(P, "select $(s["bind"]): require_all_of needs all: true")
            src == "nav_goals" && push!(P, "select $(s["bind"]): nav_goals can only be selected with all: true")
            types[s["bind"]] = SELECT_SOURCES[src]
        end
    end
    pl = get(tool, "place", Dict{String,Any}())
    (pl isa AbstractDict && length(pl) <= 1) || return push!(P, "place is an object with at most one entry")
    for (name, g) in pl
        spec = g isa AbstractDict ? get(PLAN_GROUNDERS, get(g, "grounder", nothing), nothing) : nothing
        spec === nothing && (push!(P, "place $(name): grounder not in vocabulary"); continue)
        get(lists, get(g, "sites", nothing), nothing) === :site || push!(P, "place $(name): sites must name a list of sites selected with all: true")
        for k in keys(spec); get(g, string(k), nothing) in spec[k] || push!(P, "place $(name): $(k) must be one of $(spec[k])"); end
        (get(g, "step_site_radii", nothing) isa Real && 0 < g["step_site_radii"] <= 4) || push!(P, "place $(name): step_site_radii must be in (0, 4]")
        (get(g, "ring_points", nothing) isa Integer && 1 <= g["ring_points"] <= 64) || push!(P, "place $(name): ring_points must be 1 to 64")
        (get(g, "max_rings", nothing) isa Integer && 1 <= g["max_rings"] <= 300) || push!(P, "place $(name): max_rings must be 1 to 300")
        (get(g, "take", 1) isa Integer && 1 <= get(g, "take", 1) <= PLAN_LIMITS.take) || push!(P, "place $(name): take must be 1 to $(PLAN_LIMITS.take)")
        haskey(types, name) && push!(P, "place $(name): the name is already a binding")
        types["each:$(name).site"] = :site; types["each:$(name).position"] = :each_point     # `changes` 안에서만 쓴다
    end
    each = [k for k in keys(types) if startswith(k, "each:")]
    (_mentions(get(tool, "requirements", Any[]), each) || _mentions(get(tool, "errands", Any[]), each)) &&
        push!(P, "each:… may only be used in changes")
    _check_body!(P, tool, types; literal = false)
    return P
end

"계획이 형식을 지키는가 → 문제 목록(비면 통과). 지문이 본문과 맞는지도 본다."
function validate_plan(plan)
    P = String[]
    plan isa AbstractDict || return ["plan must be an object"]
    get(plan, "schema", nothing) == RECOVERY_PLAN_SCHEMA || push!(P, "schema must be $(RECOVERY_PLAN_SCHEMA)")
    b = get(plan, "bindings", nothing)
    (b isa AbstractDict && get(plan, "tool", nothing) isa AbstractDict) || return push!(P, "missing tool or bindings")
    types = Dict{String,Symbol}()
    for (k, v) in b
        (v isa AbstractDict && get(v, "type", nothing) in ("robot", "site") && get(v, "id", nothing) isa AbstractString) ||
            (push!(P, "binding $(k) must be {type: robot|site, id: string}"); continue)
        types[k] = Symbol(v["type"])
    end
    n0 = length(P)
    _check_body!(P, plan, types; literal = true)
    length(P) == n0 && get(get(plan, "identity", Dict()), "plan_hash", nothing) != plan_hash(plan) &&
        push!(P, "identity.plan_hash does not match the plan body")
    return P
end

# ---- 채우기 (읽기 전용): 틀 + 지금의 세계 → 계획 ---------------------------------------------------
function _select_rows(env, src)
    if src == "spares"
        return [Dict{String,Any}("id" => id, "pos" => CB.robot_pos(env, id), "busy" => haskey(CB.ERRANDS[], id),
                                 "has_slot" => s.slot[i] !== nothing, "batteries" => s.batteries[i],
                                 "faulted" => id in CB.FAULTED_ROBOTS[], "banned" => id in CB.ROBOT_BANS[])
                for s in CB.spares(env) for (i, id) in enumerate(s.ids)]
    elseif src == "robots"
        return [Dict{String,Any}("id" => r.id, "pos" => r.pos, "busy" => haskey(CB.ERRANDS[], r.id), "role" => string(r.role),
                                 "stage" => string(r.stage), "soc" => r.soc, "faulted" => r.faulted, "banned" => r.banned)
                for r in CB.robots(env)]
    elseif src == "nav_goals"     # 가야 하는 목표마다: 어느 현장 것인가, 구역에 막혔는가(clear · engulfed · disconnected)
        st = Dict(x.vtx => string(x.status) for x in CB.zone_blockage(env).blocked)
        return [Dict{String,Any}("id" => g.vtx, "pos" => g.goal, "kind" => string(g.kind), "radius" => g.radius,
                                 "site" => g.site, "status" => get(st, g.vtx, "clear")) for g in CB.nav_goals(env)]
    else   # sites
        return [Dict{String,Any}("id" => a.id, "pos" => a.site, "radius" => a.radius, "movable" => a.movable,
                                 "started" => a.started, "done" => a.done, "root" => a.is_root) for a in CB.assemblies(env)]
    end
end
function _where_ok(row, w)
    op = only(k for k in keys(w) if haskey(WHERE_OPS, k))
    haskey(row, w["field"]) || error("select: unknown field $(w["field"])")
    return WHERE_OPS[op](row[w["field"]], w[op])
end
# 거리 열쇠는 제곱거리다(순서는 같고, 기준 복구가 쓰는 식과 글자까지 같다).
_order_key(env, row, o, b) = haskey(o, "dist_to") ? sum(abs2, row["pos"] .- CB.robot_pos(env, b[o["dist_to"]])) :
                             o["field"] == "id" ? string(row["id"]) : row[o["field"]]
function _point(env, p, b)
    _is_xy(p) && return Float64[p[1], p[2]]
    k, v = first(p)
    k == "pos" && return CB.robot_pos(env, b[v])
    k == "slot" && return Vector{Float64}(CB.SPARE_SLOTS[][b[v]])
    k == "site" && return Vector{Float64}(CB.get_center(CB.world_staging_disc(env, b[v]))[1:2])
    from, to = _point(env, v[1], b), _point(env, v[2], b)          # toward: from 에서 to 쪽으로 distance 만큼
    d = from .- to
    return from .- Float64(v[3]) .* d ./ sqrt(sum(abs2, d))
end
_mentions(x::AbstractDict, names) = any(v -> _mentions(v, names), values(x))
_mentions(x::AbstractVector, names) = any(v -> _mentions(v, names), x)
_mentions(x, names) = x isa AbstractString && x in names
function _fill_ops(env, ops, b)
    return Any[Dict{String,Any}("op" => o["op"], "args" => Any[t === :point ? _point(env, a, b) : a
                                                             for (a, t) in zip(o["args"], PLAN_OPS[o["op"]].args)]) for o in ops]
end

"""
    fill_plans(env, tool; focus = CB.event_target()) -> (plans, reasons, wall_s)

틀을 지금 세계에 채워 계획 0 ~ k 개를 낸다. 세계를 바꾸지 않는다. 0개이면 `reasons` 에 사유가 있다 — 그 틀은 이번
결정의 후보가 아니다. 후보가 여럿이 되는 자리는 자리 찾기(`place` 의 `take`)다. 채운 계획은 형식만 맞은 것이고
전제·엔진 검사·직접 효과는 `preview_plan` 이 잰다.
사유: `invalid_tool` · `no_grounding:<이름>`(고를 것이 없다) · `require_all_of:<참조>`(다 골라야 하는데 못 고른 것이 있다) ·
`place:<이름>:no_site`(상한까지 통과한 자리가 없다) · `place:<이름>:budget_exceeded`(시간 상한) · `limit:changes`.
"""
function fill_plans(env, tool; focus = CB.event_target())
    t0 = time()
    out(plans, reasons) = (plans = plans, reasons = reasons, wall_s = time() - t0)
    probs = validate_tool(tool)
    isempty(probs) || return out(Any[], ["invalid_tool: " * join(probs, "; ")])
    b = Dict{String,Any}(); types = Dict{String,Symbol}(); unbound = Set{String}(); lists = Dict{String,Vector}()
    refs(ref) = ((l, f) = split(ref, "."); Set(string(r[f]) for r in lists[l]))
    for s in tool["select"]
        name = s["bind"]
        rows = s["from"] == "focus" ? (focus === nothing ? Dict{String,Any}[] : [Dict{String,Any}("id" => focus)]) :
               _select_rows(env, s["from"])
        for w in get(s, "where", Any[])
            rows = haskey(w, "in_refs") ? (vs = refs(w["in_refs"]); filter(r -> string(r[w["field"]]) in vs, rows)) :
                                          filter(r -> _where_ok(r, w), rows)
        end
        ord = get(s, "order", Any[])
        isempty(ord) || sort!(rows; by = r -> Tuple(_order_key(env, r, o, b) for o in ord))
        if get(s, "all", false) === true
            ra = get(s, "require_all_of", nothing)
            if ra !== nothing
                got = Set(string(r["id"]) for r in rows); l, f = split(ra, ".")
                miss = count(r -> !(string(r[f]) in got), lists[l])
                miss == 0 || return out(Any[], ["require_all_of:$(ra) — $(miss) of $(length(lists[l])) in $(l) have a $(f) that $(name) could not select"])
            end
            isempty(rows) && !get(s, "optional", false) && return out(Any[], ["no_grounding:$(name)"])
            lists[name] = rows
            continue
        end
        types[name] = SELECT_SOURCES[s["from"]]
        n = get(s, "nth", 1)
        if length(rows) >= n
            b[name] = rows[n]["id"]
        elseif get(s, "optional", false)
            push!(unbound, name)
        else
            return out(Any[], ["no_grounding:$(name)"])
        end
    end
    errands = [e for e in tool["errands"] if !(e["actor"] in unbound)]       # 안 골라진 선택 대상의 심부름은 빠진다
    (_mentions(tool["requirements"], unbound) || _mentions(tool["changes"], unbound) || _mentions(errands, unbound)) &&
        return out(Any[], ["no_grounding:" * join(sort!(collect(unbound)), ",")])
    # 자리 찾기: 엔진 쪽 부품을 이름과 인자로 부른다. 후보마다 계획 하나.
    alts = Any[nothing]; pname = nothing; pinfo = nothing
    for (name, g) in get(tool, "place", Dict{String,Any}())
        r = site_placement_1(env, [x["id"] for x in lists[g["sites"]]]; step_site_radii = g["step_site_radii"],
                             ring_points = g["ring_points"], max_rings = g["max_rings"], take = get(g, "take", 1))
        r.status === :found || return out(Any[], ["place:$(name):$(r.status)"])
        pname = name; alts = r.alternatives
        pinfo = Dict{String,Any}("grounder" => g["grounder"], "wall_s" => r.wall_s, "candidates_checked" => r.candidates_checked)
    end
    plans = Any[]
    for moves in alts
        pb = copy(b); pt = copy(types); each = Dict{String,Any}()
        if moves !== nothing
            for (i, m) in enumerate(moves); pb["$(pname).$(i)"] = m.site; pt["$(pname).$(i)"] = :site; end
            each["each:$(pname).site"] = ["$(pname).$(i)" for i in eachindex(moves)]
            each["each:$(pname).position"] = [Float64[m.position[1], m.position[2]] for m in moves]
        end
        changes = Any[]
        for o in tool["changes"]             # each:… 인자가 있는 연산은 자리마다 하나씩 편다
            ks = [a for a in o["args"] if a isa AbstractString && haskey(each, a)]
            if isempty(ks)
                push!(changes, o)
            else
                for i in eachindex(each[first(ks)])
                    push!(changes, Dict{String,Any}("op" => o["op"], "args" => Any[a isa AbstractString && haskey(each, a) ? each[a][i] : a for a in o["args"]]))
                end
            end
        end
        length(changes) <= PLAN_LIMITS.changes || return out(Any[], ["limit:changes ($(length(changes)) > $(PLAN_LIMITS.changes))"])
        plan = Dict{String,Any}(
            "schema" => RECOVERY_PLAN_SCHEMA,
            "tool" => Dict{String,Any}("name" => tool["name"], "artifact" => tool_artifact(tool), "surface" => tool["surface"]),
            "bindings" => Dict{String,Any}(k => Dict{String,Any}("type" => string(pt[k]), "id" => string(v)) for (k, v) in pb),
            "requirements" => tool["requirements"],
            "changes" => _fill_ops(env, changes, pb),
            "errands" => Any[Dict{String,Any}("actor" => e["actor"], "budget_steps" => e["budget_steps"], "steps" => Any[
                s["kind"] == "goto" && haskey(s["target"], "point") ?
                    merge(s, Dict{String,Any}("target" => Dict{String,Any}("point" => _point(env, s["target"]["point"], pb)))) :
                s["kind"] == "act" ? merge(s, Dict{String,Any}("ops" => _fill_ops(env, s["ops"], pb))) : s
                for s in e["steps"]]) for e in errands])
        ops = vcat(plan["changes"], [o for e in plan["errands"] for s in e["steps"] if s["kind"] == "act" for o in s["ops"]])
        # 자원 사용은 선언이 아니라 연산에서 센다. 쓰기 범위는 엔진의 연산별 선언을 모은 것이다.
        plan["resource_use"] = Dict{String,Any}("battery_swaps" => count(o -> o["op"] == "swap_battery", ops),
                                                "robot_replacements" => count(o -> o["op"] == "swap_body", ops))
        ws = Set{Symbol}(isempty(plan["errands"]) ? Symbol[] : collect(CB.CHANGE_SPECS[:start_errand].writes))
        for o in ops; union!(ws, CB.CHANGE_SPECS[PLAN_OPS[o["op"]].kind].writes); end
        plan["write_set"] = sort!(string.(collect(ws)))
        # 묶음으로 고른 것(계획의 대상은 아니다 — 왜 이 계획이 나왔는지의 기록)과 자리 찾기에 든 것
        plan["grounding"] = Dict{String,Any}("lists" => Dict{String,Any}(k => Any[string(r["id"]) for r in v] for (k, v) in lists),
                                             "place" => pinfo)
        plan["preview"] = nothing                                   # `preview_plan` 이 채운다
        plan = _plain(plan)
        plan["identity"] = Dict{String,Any}("plan_hash" => plan_hash(plan), "observation_hash" => nothing,
                                            "interpreter" => RECOVERY_INTERPRETER)
        push!(plans, plan)
    end
    return out(plans, String[])
end
"`fill_plans` 의 첫 계획 하나(없으면 `nothing` 과 사유)."
fill_plan(env, tool; kw...) = (f = fill_plans(env, tool; kw...); (plan = isempty(f.plans) ? nothing : f.plans[1], reasons = f.reasons))

# ---- 미리보기 (읽기 전용): 계획을 실행하지 않고 전제 · 엔진 검사 · 직접 효과를 잰다 ------------------------
"""
    preview_plan(env, plan) -> Dict

실행하지 않는다. 앞뒤 세계 지문이 같아야 하고(`world_unchanged`), 다르면 호출자는 그 계획을 실행하면 안 된다.
- `requirements`: 전제마다 `"true"` · `"false"` · `"unknown"`(평가가 던짐).
- `op_checks`: `changes` 의 연산마다 엔진의 그 연산 검사 함수만 부른 결과(통과면 `null`, 아니면 사유).
- `site_checks`: 현장을 옮기는 계획이면 옮긴 현장마다 `CB.site_clear`(같이 옮기는 것들을 그 자리에 둔 것으로 보고).
- `effect`: 현장을 옮기는 계획이면 "옮긴 목표를 가정하고 막힘을 다시 잰" 앞뒤 — 막힌 목표, 그 뒤에 걸린 작업, 막힌 완주 정점.
  예측이다. 실제 효과는 실행 뒤의 세계에서 따로 잰다.
- `verdict`: `"ok"` · `"rejected"`(전제 거짓 또는 검사 실패) · `"unknown"`. `wall_s` 는 보고만 한다.
심부름 단계 안의 연산은 그 시점의 세계에서 검사되므로 여기서 재지 않는다.
"""
function preview_plan(env, plan)
    t0 = time(); fp0 = CB._world_fp(env)
    pv = Dict{String,Any}("requirements" => Any[], "op_checks" => Any[], "site_checks" => Any[], "effect" => nothing)
    try
        b = _resolve_bindings(env, plan["bindings"]); ids = Ref(Int[])
        pv["requirements"] = Any[try _pred(env, q, b, ids) ? "true" : "false" catch; "unknown" end for q in plan["requirements"]]
        moved = Dict{CB.AbstractID,Vector{Float64}}()
        for o in plan["changes"]
            c = _op(env, o, b)
            push!(pv["op_checks"], try CB.CHANGE_SPECS[c.kind].check(env, c.args) catch e; "check threw: " * first(split(sprint(showerror, e), "\n")) end)
            o["op"] == "set_site" && (moved[c.args.assembly] = c.args.site)
        end
        if !isempty(moved)
            for (aid, xy) in sort!(collect(moved); by = q -> string(first(q)))
                r = CB.site_clear(env, aid, xy; with = moved)
                push!(pv["site_checks"], Dict{String,Any}("site" => string(aid), "ok" => r.ok, "why" => r.why))
            end
            off = Dict(aid => xy .- Vector{Float64}(CB.get_center(CB.world_staging_disc(env, aid))[1:2]) for (aid, xy) in moved)
            navs = CB._nav_goal_targets(env)
            shifted = [begin
                           site = CB._cfg_site(env, CB.goal_config(CB.get_node(env.sched, t.vtx).node))
                           haskey(off, site) ? merge(t, (goal = (g = Vector{Float64}(collect(t.goal)); g[1:2] .+= off[site]; g),)) : t
                       end for t in navs]
            z0 = CB.zone_blockage(env; navs = navs); z1 = CB.zone_blockage(env; navs = shifted)
            side(z) = Dict{String,Any}("blocked_goals" => z.n_blocked, "downstream_tasks" => z.n_downstream < 0 ? nothing : z.n_downstream,
                                       "completion_blocked" => z.n_completion_blocked)
            pv["effect"] = Dict{String,Any}("before" => side(z0), "after" => side(z1), "goals_freed" => z0.n_blocked - z1.n_blocked,
                                            "sites_moved" => length(moved))
        end
    catch e
        pv["error"] = first(split(sprint(showerror, e), "\n"))
    end
    bad = any(==("false"), pv["requirements"]) || any(x -> x !== nothing, pv["op_checks"]) || any(x -> !x["ok"], pv["site_checks"])
    pv["verdict"] = haskey(pv, "error") || any(==("unknown"), pv["requirements"]) ? "unknown" : bad ? "rejected" : "ok"
    diff = try String.(string.(CB._fp_diff(fp0, CB._world_fp(env)))) catch e; ["fingerprint failed: " * first(split(sprint(showerror, e), "\n"))] end
    pv["world_unchanged"] = isempty(diff); pv["world_diff"] = diff
    pv["wall_s"] = time() - t0
    return _plain(pv)
end

# ---- 해석기: 계획 → `CB.apply!` 한 번 -------------------------------------------------------------
function _resolve_bindings(env, bindings)
    robots = Dict(string(r.id) => r.id for r in CB.robots(env))
    sites = Dict(string(a) => a for a in keys(env.staging_circles))
    return Dict{String,Any}(k => (v["type"] == "robot" ? robots : sites)[v["id"]] for (k, v) in bindings)
end
_arg(env, a, t, b) = t in (:robot, :site) ? b[a] : t === :point ? _point(env, a, b) : a
function _pred(env, q, b, ids)
    haskey(q, "all") && return all(x -> _pred(env, x, b, ids), q["all"])
    haskey(q, "any") && return any(x -> _pred(env, x, b, ids), q["any"])
    haskey(q, "not") && return !_pred(env, q["not"], b, ids)
    p = q["pred"]; a = Any[_arg(env, x, t, b) for (x, t) in zip(q["args"], PLAN_PREDS[p])]
    p == "in_reach" && return CB.in_reach(env, a[1], a[2])
    p == "faulted" && return a[1] in CB.FAULTED_ROBOTS[]
    p == "not_faulted" && return !(a[1] in CB.FAULTED_ROBOTS[])
    p == "banned" && return a[1] in CB.ROBOT_BANS[]
    p == "not_busy" && return !haskey(CB.ERRANDS[], a[1])
    p == "soc_below" && return only(r.soc for r in CB.robots(env) if r.id == a[1]) < a[2]
    p == "stock_at_least" && return CB.is_spare(a[1]) && CB.spare_batteries(a[1]) >= a[2]
    p == "has_pending_work" && return CB.pending_work(env, a[1]) > 0
    p == "site_movable" && return CB._site_movable(env, a[1]) === nothing
    p == "path_clear" && return CB.path_status(env, a[1], a[2], a[3]) === :clear
    # errand_outcome: 이 계획의 a[1] 번째 심부름이 그 결과로 끝났는가
    return 1 <= a[1] <= length(ids[]) && any(x -> x.id == ids[][a[1]] && string(x.outcome) == a[2], CB.errand_results(env))
end
_op(env, o, b) = (sp = PLAN_OPS[o["op"]]; getfield(CB, sp.kind)((_arg(env, a, t, b) for (a, t) in zip(o["args"], sp.args))...))
function _step(s, b, ids)
    k = s["kind"]; n = s["max_steps"]
    k == "goto" && return CB.goto(haskey(s["target"], "robot") ? b[s["target"]["robot"]] : _point(nothing, s["target"]["point"], b); max_steps = n)
    k == "wait" && return CB.wait_until(e -> _pred(e, s["until"], b, ids); max_steps = n)
    guard = get(s, "guard", nothing)
    # 지킴 조건이 거짓이면 던진다 → 엔진은 그 심부름을 failed 로 끝내고 사유에 이 글자열이 남는다(조건이 사라져 그만둠).
    return CB.act(e -> ((guard === nothing || _pred(e, guard, b, ids)) || error("recovery-plan guard false");
                        Any[_op(e, o, b) for o in s["ops"]]); max_steps = n)
end

"""
    interpret_plan!(env, plan; decision_index = nothing) -> (status, why, result, errand_ids)

계획을 실행한다. 대상을 다시 찾지 않는다 — 계획에 적힌 그대로다. 세계를 바꾸는 호출은 `CB.apply!` 한 번이고,
전제(`requirements`)는 그 문의 사전 조건으로 들어간다. `status`: `applied` · `stale`(전제가 그사이 깨짐, 세계 그대로) ·
`rejected`(엔진 검사에 걸림, 세계 그대로) · `error`(형식·해석 오류 — 적용 문을 부르지 않았거나 되돌리기가 확인 안 됨).
`result` 는 `apply!` 가 돌려준 기록 그대로다.
"""
function interpret_plan!(env, plan; decision_index = nothing)
    probs = validate_plan(plan)
    isempty(probs) || return (status = "error", why = probs, result = nothing, errand_ids = Int[])
    local b, changes, pre
    ids = Ref(Int[])
    try
        b = _resolve_bindings(env, plan["bindings"])
        reqs = plan["requirements"]
        pre = isempty(reqs) ? nothing : (e -> all(q -> _pred(e, q, b, ids), reqs))
        changes = Any[_op(env, o, b) for o in plan["changes"]]
        for e in plan["errands"]
            push!(changes, CB.start_errand(b[e["actor"]], [_step(s, b, ids) for s in e["steps"]]; max_steps = e["budget_steps"]))
        end
    catch ex
        return (status = "error", why = ["interpreter: " * first(split(sprint(showerror, ex), "\n"))], result = nothing, errand_ids = Int[])
    end
    r = CB.apply!(env; pre = pre, changes = changes)
    status = r.status === :applied ? "applied" : r.status === :precondition_failed ? "stale" :
             r.status === :rejected ? "rejected" : "error"
    if r.status === :applied
        ids[] = collect(r.errands)
        for (i, id) in enumerate(ids[])
            RECOVERY_PLAN_COPIES[id] = Dict{String,Any}("plan_hash" => plan["identity"]["plan_hash"], "plan_errand_no" => i,
                "decision_index" => decision_index, "tool" => plan["tool"]["name"],
                "target" => get(get(plan["bindings"], "target", Dict{String,Any}()), "id", nothing))     # 같은 대상에 같은 복구가 이미 가는지 본다
        end
    end
    return (status = status, why = String.(r.why), result = r, errand_ids = copy(ids[]))
end

"""
    enact_reference_tool!(env, tool) -> apply! 의 결과 기록

기준 복구 한 건을 틀 → 계획 → 해석기로 집행한다. surrogate 의 기준 복구(`tools/fixtures/b4_ref_*.jl`)가 서 있던 자리에
그대로 들어가므로 돌려주는 값의 모양도 그것과 같다: 대상이 없으면 `:no_target`, 채울 수 없으면 `:no_spare`,
그 밖에는 `apply!` 의 기록. 실행하는 것은 **글자로 적었다가 다시 읽은** 계획이다.
"""
function enact_reference_tool!(env, tool)
    CB.event_target() === nothing && return (; status = :no_target)
    f = fill_plan(env, tool)
    ctx = RECOVERY_PLAN_CTX[]; didx = ctx === nothing ? nothing : ctx.decision_index
    if f.plan === nothing
        println("[recovery-plan] ", JSON3.write(Dict("tool" => tool["name"], "decision_index" => didx, "status" => "no_plan", "reasons" => f.reasons)))
        return (; status = :no_spare)
    end
    return _enact_plan!(env, tool, f.plan, ctx, didx)
end

function _enact_plan!(env, tool, plan, ctx, didx)
    text = JSON3.write(plan)
    if ctx !== nothing && ctx.out_dir !== nothing
        mkpath(joinpath(ctx.out_dir, "plans"))
        write(joinpath(ctx.out_dir, "plans", "decision_$(didx)_$(tool["name"]).json"), text)
    end
    r = interpret_plan!(env, _plain(JSON3.read(text)); decision_index = didx)
    RECOVERY_LAST_ENACT[] = r
    println("[recovery-plan] ", JSON3.write(Dict("tool" => tool["name"], "decision_index" => didx, "status" => r.status,
        "plan_hash" => plan["identity"]["plan_hash"], "errand_ids" => r.errand_ids, "why" => r.why,
        "write_set" => plan["write_set"], "resource_use" => plan["resource_use"])))
    return r.result === nothing ? (; status = :plan_error, why = r.why) : r.result
end

"""
    enact_fixture_tool!(env, tool) -> apply! 의 결과 기록 또는 `(; status = :no_plan | :preview_rejected | :preview_wrote_world)`

배선 시험용: 틀 하나를 채우고(0 ~ k 개), 계획마다 미리보기를 달고, 미리보기가 통과한 **첫** 계획을 해석기로 집행한다.
여러 후보 중에서 고르는 것은 평가기의 일이고 여기에는 없다. 미리보기가 세계를 건드렸으면 아무것도 실행하지 않는다.
"""
function enact_fixture_tool!(env, tool)
    ctx = RECOVERY_PLAN_CTX[]; didx = ctx === nothing ? nothing : ctx.decision_index
    f = fill_plans(env, tool)
    say(d) = println("[recovery-fill] ", JSON3.write(merge(Dict{String,Any}("tool" => tool["name"], "decision_index" => didx,
                                                                           "n_plans" => length(f.plans), "fill_wall_s" => f.wall_s), d)))
    isempty(f.plans) && (say(Dict("status" => "no_plan", "reasons" => f.reasons)); return (; status = :no_plan, why = f.reasons))
    for p in f.plans; p["preview"] = preview_plan(env, p); end
    say(Dict("status" => "filled", "previews" => [Dict("plan_hash" => p["identity"]["plan_hash"], "verdict" => p["preview"]["verdict"],
        "world_unchanged" => p["preview"]["world_unchanged"], "wall_s" => p["preview"]["wall_s"], "effect" => p["preview"]["effect"]) for p in f.plans]))
    all(p -> p["preview"]["world_unchanged"], f.plans) || return (; status = :preview_wrote_world)
    i = findfirst(p -> p["preview"]["verdict"] == "ok", f.plans)
    i === nothing && return (; status = :preview_rejected)
    return _enact_plan!(env, tool, f.plans[i], ctx, didx)
end
