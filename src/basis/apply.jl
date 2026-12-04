# src/basis/apply.jl — 묶음 확정 (spec §5, 개정 A1–A7·A12). 세계를 바꾸는 유일한 문.
"""
바꾸기 도구가 만드는 변경 기록. **자료뿐이다** — 전제·실행·되돌리기는 엔진의 `CHANGE_SPECS` 가 갖는다.
`apply!(env; changes = [...])` 로 확정하기 전에는 아무것도 바뀌지 않는다.
"""
struct BasisChange
    kind::Symbol
    args::NamedTuple
end

"엔진이 소유하는 변경 종류 표: kind => (args, writes, assigns, check, run!)."
const CHANGE_SPECS = Dict{Symbol,NamedTuple}()
function _def_change!(kind::Symbol; args, writes, assigns::Bool, check, run!)
    CHANGE_SPECS[kind] = (args = Tuple(args), writes = Set{Symbol}(writes), assigns = assigns, check = check, run! = run!)
    return nothing
end

"재풀이·커밋이 쓰는 지문 성분(M6 실측)."
const COMMIT_WRITES = Set([:sched_edges, :sched_nodes, :sched_times, :cache])
"시험 전용: 단계 이름을 받아 던지면 그 자리에서 실패가 강제된다."
const APPLY_FAULT_HOOK = Ref{Any}(nothing)
_fault(stage::Symbol) = (h = APPLY_FAULT_HOOK[]; h === nothing || h(stage); nothing)
_line(e) = first(split(sprint(showerror, e), "\n"))

function _malformed(cs)
    for c in cs
        c isa BasisChange ||
            return "changes must be records made by basis tools (move_site, ban_robot, …), got $(typeof(c))"
        sp = get(CHANGE_SPECS, c.kind, nothing)
        sp === nothing && return "unknown change kind :$(c.kind)"
        keys(c.args) == sp.args || return "$(c.kind) takes $(sp.args), got $(keys(c.args))"
    end
    return nothing
end

function _log_apply!(status, why, resolve, cs; h_in, h_out, rollback_verified = nothing, errands = Int[], placed = String[])
    # `placed`: 이 확정이 **스스로 놓은** 물리 객체(현장 이동이 다시 배치한 빈 몸체·운반 유닛). 집행 봉투의
    # "나르지 않은 이동" 감사가 이것을 읽어 면제한다 — apply! 가 P4 에서 면제한 것과 같은 집합이다(B4).
    rec = (seq = length(APPLY_LOG[]) + 1, status = status, why = why, resolve = resolve, placed = placed,
           kinds = Symbol[c isa BasisChange ? c.kind : :malformed for c in cs],
           changed = status === :applied && h_in != h_out, rollback_verified = rollback_verified,
           errands = errands, h_in = h_in, h_out = h_out)
    push!(APPLY_LOG[], rec)
    return rec
end

"""
rid 가 쥔 일. `edges` = 도착 슬롯이 안 닫힌 배정 간선 수(include_active=false 면 진행 중 슬롯은 뺀다 — 하던 일은 끝낼 수 있다).
`seats` = 안 닫힌 팀 노드(결성·운반·하역)의 자리 수 — **include_active=true(고장)일 때만** 센다: 운반 중인 팀의 자리는
배정 간선이 이미 닫혀서 `edges` 로는 안 보인다.
"""
function _involvement(env, rid, sched; include_active::Bool)
    c = env.cache.closed_set; a = env.cache.active_set; ne = 0; ns = 0
    for e in Graphs.edges(get_graph(sched))
        is_assignment_edge(sched, e.src, e.dst) || continue
        e.dst in c && continue
        !include_active && e.dst in a && continue
        bound_to_agent(get_node(sched, e.src).node, rid) && (ne += 1)
    end
    if include_active
        for v in Graphs.vertices(get_graph(sched))
            v in c && continue
            n = get_node(sched, v).node
            _team_node(n) && haskey(robot_team(n), rid) && (ns += 1)
        end
    end
    return (edges = ne, seats = ns)
end

"P2(A3): 과거 불가침. `sf` 는 `_sched_fp` 결과, `sched` 는 그 스케줄(배정 간선 판정용)."
function _past_why(fp0, sf, sched, closed_now)
    c = fp0.cache.closed
    closed_now == c || return ["P2: the set of completed tasks changed — the past is immutable"]
    for v in c
        get(sf.nodes, v, "") == fp0.sched_nodes[v] ||
            return ["P2: completed task at vertex $(v) changed ($(fp0.sched_nodes[v]) → $(get(sf.nodes, v, "missing"))) — the past is immutable"]
    end
    both(E) = Set(e for e in E if e[1] in c && e[2] in c)
    both(sf.edges) == both(fp0.sched_edges) || return ["P2: an edge between completed tasks changed — the past is immutable"]
    half(E) = Set(e for e in E if (e[1] in c) != (e[2] in c) && !is_assignment_edge(sched, e[1], e[2]))
    half(sf.edges) == half(fp0.sched_edges) || return ["P2: a non-assignment edge of a completed task changed — the past is immutable"]
    return String[]
end

"풀이 전에도 성립해야 하는 검사: P1a·P2·P3·P4·P7·P8·P9. 사유 목록(비면 통과)."
function _pre_checks(env, fp0, ctx)
    why = String[]; fp = _world_fp(env); s = env.sched
    if is_cyclic(s)
        push!(why, "P1: the schedule has a cycle after the changes")
    else
        for e in Graphs.edges(get_graph(s))
            validate_edge(get_node(s, e.src).node, get_node(s, e.dst).node) ||
                (push!(why, "P1: an illegal edge remains in the schedule"); break)
        end
    end
    append!(why, _past_why(fp0, _sched_fp(s), s, fp.cache.closed))
    fp.zones == fp0.zones || push!(why, "P3: restriction zones changed — zones are external conditions, not yours to edit")
    length(fp.faulted) == length(fp0.faulted) ||
        push!(why, "P3: the number of faulted robots changed ($(length(fp0.faulted)) → $(length(fp.faulted))) — a fault is physical: " *
                   "it can move onto the spare that swaps bodies (swap_body), it cannot be removed")
    moved = sort!([id for (id, p) in fp0.scene_poses if get(fp.scene_poses, id, p) != p &&
                   !(replace(id, "rvo:" => "") in ctx.placed)])
    isempty(moved) || push!(why, "P4: $(length(moved)) objects moved without being carried: " * join(first(moved, 5), ", "))
    fp.scene_links == fp0.scene_links || push!(why, "P4: an object was attached or detached without a robot doing it")
    for (r, e) in ERRANDS[]
        is_spare(r) || push!(why, "P7: errand robot $(_idstr(r)) is not a pooled spare")
        r in FAULTED_ROBOTS[] && push!(why, "P7: errand robot $(_idstr(r)) is faulted")
        r in ROBOT_BANS[] && push!(why, "P7: errand robot $(_idstr(r)) is banned")
    end
    for (c, t) in TOW_LINKS[]
        e = get(ERRANDS[], c, nothing)
        (e !== nothing && e.status === :running) || push!(why, "P7: $(_idstr(c)) tows $(_idstr(t)) but is not running an errand")
        t in FAULTED_ROBOTS[] || push!(why, "P7: $(_idstr(c)) tows $(_idstr(t)), which is not faulted")
    end
    for r in keys(SPARE_SLOTS[])
        spare_batteries(r) >= 0 || push!(why, "P8: spare $(_idstr(r)) would hold $(spare_batteries(r)) batteries")
    end
    append!(why, _site_checks(env, ctx))            # P9
    return why
end
"P9: 옮긴 현장의 최종 자리가 공간적으로 적법하고, 이 묶음이 막힌 목표를 **늘리지** 않는다. (MILP 가 풀린다고 공간이 안전한 것은 아니다.)"
function _site_checks(env, ctx)
    why = String[]
    isempty(ctx.moved) && return why
    sg = _site_goals(env)
    for aid in ctx.moved
        c = Vector{Float64}(get_center(world_staging_disc(env, aid))[1:2])
        w = _outside_build_area_reason(env, aid, c)
        w === nothing && (w = _site_clear_reason(env, aid, c; origin = ctx.origin, goals = sg))
        w === nothing || push!(why, "P9: the site of $(_idstr(aid)) at $(round.(c; digits = 3)) $(w)")
    end
    nb = Int(zone_blockage(env).n_blocked)
    ctx.blocked0[] >= 0 && nb > ctx.blocked0[] &&
        push!(why, "P9: the move blocks $(nb - ctx.blocked0[]) more goals than before ($(ctx.blocked0[]) → $(nb))")
    return why
end

"후보 스케줄에서의 검사: 풀이 → 복사본에 반영 → 커밋의 나머지 단계 예행 → P1b·P2·P5·P6."
function _trial_solve(env, fp0, inv0, ctx)
    inv = build_invariant(env)
    milp = formulate_milp(SparseAdjacencyMILP(), env.sched, env.scene_tree;
                          optimizer = _respec_optimizer(), t0_ = inv.frozen_t0, tF_ = inv.frozen_tF)
    optimize!(milp)
    primal_status(milp) == MOI.FEASIBLE_POINT ||
        return (why = ["P5: the assignment problem has no feasible solution after these changes"], milp = nothing)
    trial = deepcopy(env.sched)
    update_project_schedule!(nothing, milp, trial, env.scene_tree) === false &&
        return (why = ["P1: the solved assignment is not a valid schedule (cycle, a task without its required " *
                       "predecessor, or mismatched robot ids)"], milp = nothing)
    cand = (sched = trial, cache = deepcopy(env.cache))
    persist_milp_times!(cand, milp); reset_cache_resume!(cand.cache, trial)       # 커밋의 나머지 단계를 후보에서 먼저 돈다
    why = _past_why(fp0, _sched_fp(trial), trial, Set(cand.cache.closed_set))
    for r in sort!(collect(union(ROBOT_BANS[], FAULTED_ROBOTS[])); by = string)
        f = r in FAULTED_ROBOTS[]
        iv = _involvement(env, r, trial; include_active = f)
        n = iv.edges + iv.seats
        if r in ctx.named
            n == 0 && continue
            push!(why, f ?
                "P6: faulted robot $(_idstr(r)) would still hold $(iv.edges) assignments and $(iv.seats) transport-team seats " *
                "(in-progress ones included) — ban_robot it and release_work it" :
                "P6: banned robot $(_idstr(r)) would still hold $(iv.edges) future assignments — release_work it")
        else
            b = get(inv0, r, (edges = 0, seats = 0))
            n > b.edges + b.seats &&
                push!(why, "P6: $(f ? "faulted" : "banned") robot $(_idstr(r)) would gain work ($(b.edges + b.seats) → $(n)) — ban_robot it")
        end
    end
    return (why = why, milp = milp)
end

"원자 묶음의 확정 전 검사(재풀이 없음): 스케줄 유효성, 고장·금지 로봇이 일을 얻지 않음, 풀의 예비는 일을 쥐지 않음."
function _atomic_assign_checks(env, inv0)
    why = String[]; s = env.sched
    (try validate(s) catch; false end) ||
        push!(why, "P1: the schedule is not valid after these changes (a task slot without a robot, or a broken chain)")
    for r in sort!(collect(union(ROBOT_BANS[], FAULTED_ROBOTS[])); by = string)
        f = r in FAULTED_ROBOTS[]
        iv = _involvement(env, r, s; include_active = f); b = get(inv0, r, (edges = 0, seats = 0))
        iv.edges + iv.seats > b.edges + b.seats &&
            push!(why, "P6: $(f ? "faulted" : "banned") robot $(_idstr(r)) would gain work ($(b.edges + b.seats) → $(iv.edges + iv.seats))")
    end
    for r in sort!([r for v in values(SPARE_POOLS[]) for r in v]; by = string)
        _involvement(env, r, s; include_active = false).edges > 0 &&
            push!(why, "P6: pooled spare $(_idstr(r)) would hold assignments — a spare leaves its pool (:pools) before it takes work")
    end
    return why
end

function _commit_trial!(env, trial)
    ok = commit_respec!(env, trial.milp, RespecProposal(ConstraintSpec[], "basis apply!", "basis"); resume = true)
    ok === false && error("commit_respec! returned false after a successful rehearsal")
    _restamp_post_deposit!(env)        # 풀린 일의 마지막 "주차하러 가는" 노드에 새 주인을 채운다(기하 매칭이 못 채운다)
    return nothing
end

"기록을 역순으로 실행(하나가 던져도 계속) → 스케줄 복원 → 지문 확인."
function _rollback!(env, j, snap, fp0)
    errs = String[]
    for u in Iterators.reverse(j)
        try u() catch e; push!(errs, "undo threw: " * _line(e)) end
    end
    if snap !== nothing
        try _sched_restore!(env, snap) catch e; push!(errs, "schedule restore threw: " * _line(e)) end
    end
    d = try _fp_diff(fp0, _world_fp(env)) catch e; [:fingerprint_threw] end
    isempty(d) || push!(errs, "world differs from before in: " * join(d, ", "))
    return errs
end

"""
`apply!(env; changes)` — commits a list of change records ALL OR NOTHING. Returns `(status, why, resolve, ...)`. `status` is `:applied`; `:rejected` (the reasons are in `why` and the world is exactly as before); `:precondition_failed` (the optional keyword `pre`, a function of `env`, was passed and `pre(env)` was not true -- leave `pre` out when you have no such check); or `:rollback_failed` (the undo could not be verified -- rare and serious). Changes run in the order given, and each change's own preconditions are checked against the state the earlier ones leave.
"""
function apply!(env; pre = nothing, changes)
    cs = try collect(changes) catch; Any[changes] end
    h0 = world_hash(env)
    bad = _malformed(cs)
    bad === nothing || return _log_apply!(:rejected, [bad], :none, cs; h_in = h0, h_out = h0)
    if pre !== nothing
        ok = try pre(env) === true catch; false end
        ok || return _log_apply!(:precondition_failed, ["pre(env) did not return true"], :none, cs; h_in = h0, h_out = h0)
    end
    fp0 = _world_fp(env)
    touches = any(c -> _change_spec(c).assigns, cs)
    snap = touches ? _sched_snapshot(env) : nothing
    tele0 = length(WORLD_TELEPORT_LOG[])
    j = Function[() -> resize!(WORLD_TELEPORT_LOG[], tele0)]
    ctx = (placed = Set{String}(), moved = AbstractID[], origin = Dict{AbstractID,Vector{Float64}}(),
           errands = Int[], named = Set{AbstractID}(), blocked0 = Ref(-1))
    inv0 = Dict(r => _involvement(env, r, env.sched; include_active = r in FAULTED_ROBOTS[])
                for r in union(ROBOT_BANS[], FAULTED_ROBOTS[]))
    any(c -> c.kind in (:move_site, :basis_set_site), cs) && (ctx.blocked0[] = Int(zone_blockage(env).n_blocked))
    why = String[]; resolve = :not_needed
    try
        for (i, c) in enumerate(cs)
            sp = _change_spec(c)
            w = sp.check(env, c.args)                               # 앞 변경이 반영된 상태에서 본다 (A1)
            w === nothing || (push!(why, "$(c.kind): $(w)"); break)
            f0 = _world_fp(env)
            sp.run!(env, c.args, j, ctx)
            extra = setdiff(_fp_diff(f0, _world_fp(env)), sp.writes)
            isempty(extra) || (push!(why, "P0: $(c.kind) changed state outside its area: $(join(extra, ", "))"); break)
            _fault(Symbol(:after_run_, i))
        end
        isempty(why) && append!(why, _pre_checks(env, fp0, ctx))
        _fault(:after_pre_checks)
        if isempty(why) && touches && all(c -> c.kind in ATOMIC_KINDS, cs)
            # 원자 묶음: 재풀이 없이 적힌 그대로 확정한다(작업을 옮기는 것은 도구의 일이다). 검사는 실제 스케줄에서.
            append!(why, _atomic_assign_checks(env, inv0))
            isempty(why) && (reset_cache_resume!(env.cache, env.sched); resolve = :not_resolved_atomic)
        elseif isempty(why) && touches
            trial = _trial_solve(env, fp0, inv0, ctx)
            append!(why, trial.why)
            _fault(:after_trial)
            if isempty(why)
                _commit_trial!(env, trial); resolve = :resolved
                _fault(:after_commit)
            end
        end
    catch e
        push!(why, "exception: " * _line(e))
    end
    if !isempty(why)
        errs = _rollback!(env, j, snap, fp0)
        isempty(errs) || @warn "[apply!] ROLLBACK NOT VERIFIED" errs
        return _log_apply!(isempty(errs) ? :rejected : :rollback_failed, vcat(why, errs), :none, cs;
                           h_in = h0, h_out = world_hash(env), rollback_verified = isempty(errs))
    end
    return _log_apply!(:applied, String[], resolve, cs; h_in = h0, h_out = world_hash(env), errands = ctx.errands,
                       placed = sort!(collect(ctx.placed)))
end
