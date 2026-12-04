# src/basis/errands.jl — 심부름 실행기 (spec §6.4, 개정 A10). 풀의 예비만 받는다.
"""
`ErrandStep(kind, target, pred, f, max_steps)` — one step of an errand (work that takes simulation time). The errand runner executes the steps of an errand in order, on later simulation steps. `kind` is one of three symbols:
- `:goto` — drive to `target`: a position `(x, y)` or a robot id. For a robot id the step follows that robot and ends when the two are within reach (see `robot_body`). The route goes around zones. Set `pred = nothing`, `f = nothing`.
- `:wait_until` — hold position until `pred(e)` returns `true`, where `e` is the world at that later moment. `pred` only reads the world. Set `target = nothing`, `f = nothing`.
- `:act` — call `f(e)` with the world at that later moment; `f` returns a list of change records, which are committed through `apply!`. It runs only while the errand robot is within reach of the robot the last `:goto` went to (it re-approaches first if needed). If `apply!` rejects the records, the errand ends as failed. Set `target = nothing`, `pred = nothing`.
`max_steps` is how many simulation steps the step may take before the errand ends as timed out (typical: 3000 for `:goto` and `:wait_until`, 600 for `:act`). Capture robot ids, not positions or charges, inside `pred` and `f`: read the current values from `e`.
"""
struct ErrandStep
    kind::Symbol; target::Any; pred::Any; f::Any; max_steps::Int
end
"`goto(target; max_steps = 3000)` — errand step: drive to `target`, a position `(x, y)` or a robot id. For a robot the step follows its current position and ends when the two are within reach. The route goes around zones."
goto(target; max_steps::Int = 3000) = ErrandStep(:goto, target, nothing, nothing, max_steps)
"`wait_until(pred; max_steps = 3000)` — errand step: hold position until `pred(env)` is true. `pred` only reads the world."
wait_until(pred; max_steps::Int = 3000) = ErrandStep(:wait_until, nothing, pred, nothing, max_steps)
"`act(f; max_steps = 600)` — errand step: commit the list of change records that `f(env)` returns, through `apply!`. If it is rejected the errand ends as failed."
act(f; max_steps::Int = 600) = ErrandStep(:act, nothing, nothing, f, max_steps)

"""
`Errand(id, robot, steps, index, entered, started, deadline, station, status, outcome, why, event)` — an errand: a pooled spare `robot` carries out `steps` (a `Vector{ErrandStep}`) over the following simulation steps, then drives back to its depot slot by itself. Start one by committing `basis_put(:errands, robot, Errand(...))` with `apply!`. Only a pooled spare that is not faulted, not banned and has no running errand may run one, and fleet robots never do. Values for a new errand: `id` = an integer no other errand uses (e.g. `length(errand_results(env)) + length(errands(env)) + 1`); `index = 1`; `entered = 0`; `started = 0`; `deadline` = the step budget of the whole errand (e.g. `9000`); `station = nothing`; `status = :running`; `outcome = :pending`; `why = ""`; `event = event_target()`. The runner updates `index`, `entered`, `started`, `station`, `status`, `outcome` and `why`; the result appears in `errand_results(env)` (`:done`, `:failed`, `:timed_out`).
"""
mutable struct Errand
    id::Int; robot::AbstractID; steps::Vector{ErrandStep}
    index::Int; entered::Int; started::Int; deadline::Int
    station::Any            # 마지막으로 도착한 goto 의 대상 — 대기·실행 중 지키는 자리
    status::Symbol; outcome::Symbol; why::String
    event::Any              # 시작할 때의 사건 대상 — 결과를 원 사건에 잇는다
end
const ERRAND_SEQ = Ref(0)
const ERRAND_STATS = Ref(Dict{Symbol,Int}())
const ERRAND_END_HOOK = Ref{Any}(nothing)
const RETURN_MAX_STEPS = 3000
_stat!(k) = (ERRAND_STATS[][k] = get(ERRAND_STATS[], k, 0) + 1; nothing)
_goal_xy(env, t) = t isa AbstractID ? robot_pos(env, t) : Vector{Float64}(collect(t))[1:2]

"`errands(env)` — running errands: `(id, robot, step_index, status)`. `status` is `:running`, `:returning` or `:stranded`."
errands(env) = [(id = e.id, robot = r, step_index = e.index, status = e.status)
                for (r, e) in sort!(collect(ERRANDS[]); by = p -> string(first(p)))]
"`errand_results(env)` — finished errands: `(id, robot, outcome, why, event, step_index, ended)`. `outcome` is `:done`, `:failed`, `:timed_out` or `:cancelled`."
errand_results(env) = copy(ERRAND_RESULTS[])

"""
심부름이 그 로봇에게 내리는 항법 지시 `(goal, hold, ignore)`. nothing = 심부름 없음(평소 제어).
`ignore` 는 장애물로 치지 않을 로봇: 다가가는 대상 로봇, 또는 끌고 있는 로봇. 고장 로봇은 그 몸체가 장애물 원이라
(B1 §4.5) 안 빼면 목표가 장애물 한가운데가 되어 닿는 거리까지 못 들어간다(2026-10-01 실측: goto 3000 스텝 시간 초과).
"""
function errand_nav(env, rid)
    e = get(ERRANDS[], rid, nothing); e === nothing && return nothing
    tow = get(TOW_LINKS[], rid, nothing)
    e.status === :stranded && return (goal = robot_pos(env, rid), hold = true, ignore = tow)
    e.status === :returning && return (goal = Vector{Float64}(SPARE_SLOTS[][rid]), hold = false, ignore = tow)
    s = e.steps[e.index]
    s.kind === :goto && return (goal = _goal_xy(env, s.target), hold = false,
                                ignore = s.target isa AbstractID ? s.target : tow)
    st = e.station      # wait_until / act: 대상이 로봇이고 닿는 거리를 벗어났으면 다시 다가간다
    st isa AbstractID && !in_reach(env, rid, st) && return (goal = robot_pos(env, st), hold = false, ignore = st)
    return (goal = robot_pos(env, rid), hold = true, ignore = tow)
end

"단계가 끝났다(성공이든 아니든): 결과를 적고 귀환으로 넘긴다. 귀환도 심부름의 일부다."
function _end!(env, e::Errand, k::Int, outcome::Symbol, why::String; hook::Bool = true)
    e.outcome = outcome; e.why = why; e.status = :returning; e.entered = k
    delete!(TOW_LINKS[], e.robot)       # 심부름이 끝나면(성공이든 아니든) 견인줄은 풀린다 — 끌던 로봇은 그 자리에 남는다
    res = (id = e.id, robot = e.robot, outcome = outcome, why = why, event = e.event, step_index = e.index, ended = k)
    push!(ERRAND_RESULTS[], res); _stat!(outcome)
    println("[errand] id=$(e.id) robot=$(_idstr(e.robot)) outcome=$(outcome) event=$(_idstr(e.event)) step=$(e.index)",
            isempty(why) ? "" : " why=" * why)
    if hook && outcome !== :done && ERRAND_END_HOOK[] !== nothing
        try Base.invokelatest(ERRAND_END_HOOK[], env, res) catch ex; @warn "[errand] end hook threw" exception = ex end
    end
    return res
end

"""
견인줄이 걸린 고장 로봇을 견인 로봇 쪽으로 당긴다: 줄 길이(`SWAP_REACH`)보다 멀어진 **그만큼만**. 그래서 끌려가는
로봇은 한 스텝에 견인 로봇이 움직인 만큼만 움직인다(순간이동이 아니다 — 견인 로봇이 나른다).
"""
function _tow_step!(env)
    for c in sort!(collect(keys(TOW_LINKS[])); by = string)
        t = TOW_LINKS[][c]
        pc = robot_pos(env, c); pt = robot_pos(env, t); d = norm(pt .- pc)
        d > SWAP_REACH() || continue
        q = pc .+ SWAP_REACH() .* (pt .- pc) ./ d
        n = get_node(env.scene_tree, t); g = global_transform(n)
        set_desired_global_transform!(n, CoordinateTransformations.Translation(q[1], q[2], g.translation[3]) ∘
                                         CoordinateTransformations.LinearMap(g.linear))
        use_rvo() && rvo_set_agent_position!(n, q)
    end
    return nothing
end

"심부름 하나의 한 스텝."
function _errand_tick!(env, e::Errand, rid, k::Int)
    e.started == 0 && (e.started = k); e.entered == 0 && (e.entered = k)
    e.status === :stranded && return nothing
    if e.status === :returning
        if norm(robot_pos(env, rid) .- SPARE_SLOTS[][rid]) <= default_robot_radius()
            delete!(ERRANDS[], rid); _stat!(:returned)
        elseif k - e.entered >= RETURN_MAX_STEPS
            e.status = :stranded; _stat!(:stranded)       # 제자리에 세운다 — 직선 정박 복귀에 넘기지 않는다
            println("[errand] id=$(e.id) robot=$(_idstr(rid)) stranded: return exceeded $(RETURN_MAX_STEPS) steps")
        end
        return nothing
    end
    if k - e.started >= e.deadline
        _end!(env, e, k, :timed_out, "errand exceeded its deadline of $(e.deadline) steps"); return nothing
    end
    s = e.steps[e.index]; advance = false
    if s.kind === :goto
        arrived = s.target isa AbstractID ? in_reach(env, rid, s.target) :      # 로봇이 대상이면 "닿는 거리" 가 도착이다
                  norm(robot_pos(env, rid) .- _goal_xy(env, s.target)) <= Float64(default_robot_radius())
        if arrived
            e.station = s.target; advance = true
        elseif k - e.entered >= s.max_steps
            _end!(env, e, k, :timed_out, "goto did not arrive within $(s.max_steps) steps"); return nothing
        end
    elseif s.kind === :wait_until
        if (try Base.invokelatest(s.pred, env) === true catch; false end)
            advance = true
        elseif k - e.entered >= s.max_steps
            _end!(env, e, k, :timed_out, "wait_until exceeded $(s.max_steps) steps"); return nothing
        end
    else  # :act — 대상 곁일 때만 실행한다. 벗어났으면 errand_nav 가 다시 다가가게 두고 기다린다.
        st = e.station
        if st isa AbstractID && !in_reach(env, rid, st)
            k - e.entered >= s.max_steps &&
                _end!(env, e, k, :timed_out, "act could not regain reach of $(_idstr(st)) within $(s.max_steps) steps")
            return nothing
        end
        n0 = length(APPLY_LOG[]); h0 = world_hash(env)
        r = try apply!(env; changes = Base.invokelatest(s.f, env)) catch ex
            (status = :rejected, why = ["act threw: " * _line(ex)]) end
        if off_apply_writes(h0, APPLY_LOG[][n0+1:end], world_hash(env))
            _end!(env, e, k, :failed, "act changed the world outside apply!"); return nothing
        end
        r.status === :applied || (_end!(env, e, k, :failed, join(r.why, "; ")); return nothing)
        haskey(ERRANDS[], rid) || return nothing      # 이 실행이 심부름 자체를 끝냈다(몸체 맞바꾸기 — 결과는 그 변경이 적었다)
        advance = true
    end
    if advance
        e.index += 1; e.entered = k
        e.index > length(e.steps) && (e.index = length(e.steps); _end!(env, e, k, :done, ""))
    end
    return nothing
end

function errand_step!(env, k::Int)
    _refill_spare_batteries!(env)
    _tow_step!(env)
    isempty(ERRANDS[]) && return nothing
    for rid in sort!(collect(keys(ERRANDS[])); by = string)
        e = get(ERRANDS[], rid, nothing); e === nothing && continue
        try
            _errand_tick!(env, e, rid, k)
        catch ex        # 한 심부름의 예외가 시뮬 루프를 죽이지 않게: 그 심부름만 실패로 끝낸다(귀환 중이었으면 제자리에 세운다)
            e.status === :running ? _end!(env, e, k, :failed, "errand step threw: " * _line(ex)) : (e.status = :stranded)
        end
    end
    return nothing
end
