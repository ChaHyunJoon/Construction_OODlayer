# Completed domain tools retained for compatibility. These workflow names are
# not advertised as atomic basis operations. Their constructors make records;
# the registered handlers implement domain checks, execution and undo.
_robot_exists(env, rid) = any(r -> r.id == rid, robots(env))

"`cargo_ban(rid, n)` — the robot no longer takes any of the `n` heaviest cargos (`n ≥ 1`). Returns a change record."
cargo_ban(rid, n::Integer) = BasisChange(:cargo_ban, (robot = rid, n = Int(n)))
"`lift_cargo_ban(rid)` — removes that robot's cargo ban. Returns a change record."
lift_cargo_ban(rid) = BasisChange(:lift_cargo_ban, (robot = rid,))
"`ban_robot(rid)` — bans the robot from use: it receives no new work. Work it already holds is freed with `release_work`. Returns a change record."
ban_robot(rid) = BasisChange(:ban_robot, (robot = rid,))
"`unban_robot(rid)` — lifts the ban. Returns a change record."
unban_robot(rid) = BasisChange(:unban_robot, (robot = rid,))

_def_change!(:cargo_ban; args = (:robot, :n), writes = (:cargo_bans,), assigns = true,
    check = (env, a) -> !_robot_exists(env, a.robot) ? "no robot $(_idstr(a.robot))" :
                        a.n >= 1 ? nothing : "n must be ≥ 1 (got $(a.n))",
    run! = function (env, a, j, ctx)
        old = get(STANDING_CARGO_BANS[], a.robot, nothing)
        push!(j, () -> (old === nothing ? clear_cargo_ban!(a.robot) : set_cargo_ban!(a.robot, old)))
        set_cargo_ban!(a.robot, a.n)
    end)
_def_change!(:lift_cargo_ban; args = (:robot,), writes = (:cargo_bans,), assigns = true,
    check = (env, a) -> haskey(STANDING_CARGO_BANS[], a.robot) ? nothing : "$(_idstr(a.robot)) has no cargo ban",
    run! = function (env, a, j, ctx)
        old = STANDING_CARGO_BANS[][a.robot]
        push!(j, () -> set_cargo_ban!(a.robot, old))
        clear_cargo_ban!(a.robot)
    end)
_def_change!(:ban_robot; args = (:robot,), writes = (:bans,), assigns = true,
    check = (env, a) -> !_robot_exists(env, a.robot) ? "no robot $(_idstr(a.robot))" :
                        a.robot in ROBOT_BANS[] ? "$(_idstr(a.robot)) is already banned" : nothing,
    run! = function (env, a, j, ctx)
        push!(j, () -> delete!(ROBOT_BANS[], a.robot))
        push!(ROBOT_BANS[], a.robot); push!(ctx.named, a.robot)
    end)
_def_change!(:unban_robot; args = (:robot,), writes = (:bans,), assigns = true,
    check = (env, a) -> a.robot in ROBOT_BANS[] ? nothing : "$(_idstr(a.robot)) is not banned",
    run! = function (env, a, j, ctx)
        push!(j, () -> push!(ROBOT_BANS[], a.robot))
        delete!(ROBOT_BANS[], a.robot)
    end)

"M3(Task 4) 결정: 변형 A 면 true(닫힌 출발점에서 나가는 배정 간선은 둔다), B 면 false."
const RELEASE_KEEPS_CLOSED_SOURCE = false          # m356.txt: DECISION variant=B
"""
사람 기준 fault 해법이 완주까지 이어지지 않는다고 잰 팀 단계. 2026-10-01 `swap_body` + `tow_robot` 추가 뒤 **없음**:
여섯 단계(`:idle :approach :waiting :forming :carrying :depositing`) 전부 완주(`results/2026-10-01-b2/m3_reference_swap.txt`).
배정 인계(금지 + 해제 + 예비 투입)만으로는 `:forming`·`:carrying`·`:depositing` 이 P6 로 거절된다(`m3_reference_tow.txt`).
"""
const FAULT_UNSUPPORTED_STAGES = Symbol[]

"""
rid **소유** 배정 간선만 푼다(`release_pending_assignments!` 의 `faulted` 는 범위를 좁히지 않아 쓰지 않는다).
도착 슬롯이 닫혔으면 둔다. include_active=false(정상 로봇): 도착 슬롯이 진행 중이면 둔다. true(고장): 그것도 푼다.
"""
function _release_robot_work!(env, rid; include_active::Bool)
    s = env.sched; G = get_graph(s); c = env.cache.closed_set; a = env.cache.active_set
    removed = Tuple{Int,Int}[]
    for e in collect(Graphs.edges(G))
        u, v = e.src, e.dst
        is_assignment_edge(s, u, v) || continue
        bound_to_agent(get_node(s, u).node, rid) || continue
        v in c && continue
        !include_active && v in a && continue
        RELEASE_KEEPS_CLOSED_SOURCE && u in c && continue
        Graphs.rem_edge!(G, u, v); push!(removed, (u, v))
    end
    reset = Int[]
    for (_, v) in removed
        # 푼 슬롯의 운반이 끝난 뒤의 RobotGo 는 아직 rid 의 id 를 달고 있다. 미배정으로 돌려야 재풀이가 그 자리를 다음
        # 배정의 출발점으로 쓴다(안 돌리면 금지 로봇 소유로 보여 후보에서 빠지고 풀이가 infeasible 이 된다 — 실측).
        tail = Int[]; q = [v]
        while !isempty(q)
            for w in Graphs.outneighbors(G, pop!(q))
                n = get_node(s, w).node
                _team_node(n) ? push!(q, w) : (n isa RobotGo && bound_to_agent(n, rid) && push!(tail, w))
            end
        end
        reset_slot_to_invalid!(env, v) && push!(reset, v)
        for w in tail; reset_slot_to_invalid!(env, w) && push!(reset, w); end
    end
    if include_active          # 고장 로봇의 하류에 남은 낡은 id(하역 뒤 RobotGo 등)도 미배정으로
        for v in Graphs.vertices(G)
            v in c && continue
            n = get_node(s, v).node
            (n isa RobotGo && bound_to_agent(n, rid)) || continue
            ins = Graphs.inneighbors(G, v)
            any(p -> get_node(s, p).node isa RobotStart, ins) && continue
            # 그 로봇이 **지금 수행 중인** 이동 노드(선행이 전부 닫혔다)는 그 로봇 것으로 남긴다. 주인 없음으로 돌리면
            # 재풀이가 그 노드를 출발점으로 같은 일을 다시 잇고, 신원 전파(닫힌 하역의 팀 명부)가 전부 고장 로봇에게
            # 되돌려 준다 → P6 거절(2026-10-02 실측: 빌드 중반 fault 인계, `test/b2_assign.jl [8]`). 그 로봇 것으로 남으면
            # `_excluded_source` 가 출발점에서 뺀다. 위의 RobotStart 예외는 이것의 첫-이동 특수형이다.
            !isempty(ins) && all(p -> p in c, ins) && continue
            reset_slot_to_invalid!(env, v) && push!(reset, v)
        end
    end
    return (removed = removed, reset = reset)
end

"""
하역 직후의 RobotGo 중 신원이 빈(무효 id) 것을, 그 팀에서 아직 하역-뒤 노드를 못 가진 구성원 한 명으로 채운다 → 채운 수.
엔진의 신원 전파는 팀 자리의 **기하**로 맞추는데, 마지막 하역 뒤의 "주차하러 가는" 노드는 자리가 아니라 주차 자리를
가리켜 못 맞춘다. 무효 id 로 남으면 넘겨받은 로봇을 그 자리에서 치워 줄 노드가 없어, 로봇이 마지막 하역 자리에 서서
남은 배달을 막는다(2026-10-01 실측: 270/287 정지). 팀 구성원과 하역-뒤 노드는 일대일이라 소거로 정해진다 —
빈 노드와 남는 구성원이 **하나씩**일 때만 채운다(모호하면 건드리지 않는다).
"""
function _restamp_post_deposit!(env)
    s = env.sched; G = get_graph(s); c = env.cache.closed_set; n = 0
    for v in Graphs.vertices(G)
        d = get_node(s, v).node
        d isa DepositCargo || continue
        succ = [w for w in Graphs.outneighbors(G, v) if get_node(s, w).node isa RobotGo]
        orphans = [w for w in succ if !(w in c) && !valid_id(node_id(entity(get_node(s, w).node)))]
        length(orphans) == 1 || continue
        taken = [node_id(entity(get_node(s, w).node)) for w in succ]
        free = [id for id in keys(robot_team(d)) if valid_id(id) && !(id in taken)]
        length(free) == 1 || continue
        node = get_node(s, only(orphans)).node
        rs = get_node(s, RobotStart(RobotNode(only(free), entity(node))))       # align_with_predecessor(::RobotGo, ::DepositCargo) 와 같은 방식
        replace_in_schedule!(s, env.scene_tree, RobotGo(RobotNode(only(free), entity(rs)), start_config(node),
                                                        goal_config(node), node_id(node)), node_id(node))
        n += 1
    end
    return n
end

"""
`release_work(rid)` — frees the FUTURE assignments the robot holds so they are assigned again. If the robot has failed, its work in progress is freed too. Other robots' assignments are untouched. Returns a change record.
"""
release_work(rid) = BasisChange(:release_work, (robot = rid,))
"`activate_spare(rid)` — moves a pooled spare into the fleet so it receives assignments. Returns a change record."
activate_spare(rid) = BasisChange(:activate_spare, (robot = rid,))

_def_change!(:release_work; args = (:robot,), writes = (:sched_edges, :sched_nodes, :sched_times), assigns = true,
    check = (env, a) -> _robot_exists(env, a.robot) ? nothing : "no robot $(_idstr(a.robot))",
    run! = function (env, a, j, ctx)             # 되돌리기는 apply! 의 스케줄 스냅샷이 맡는다(assigns = true)
        _release_robot_work!(env, a.robot; include_active = a.robot in FAULTED_ROBOTS[])
        push!(ctx.named, a.robot)
    end)
_def_change!(:activate_spare; args = (:robot,), writes = (:pools,), assigns = true,
    check = (env, a) -> !is_spare(a.robot) ? "$(_idstr(a.robot)) is not a pooled spare" :
                        a.robot in FAULTED_ROBOTS[] ? "$(_idstr(a.robot)) is faulted" :
                        haskey(ERRANDS[], a.robot) ? "$(_idstr(a.robot)) is on an errand" : nothing,
    run! = function (env, a, j, ctx)
        pool = first(k for (k, v) in SPARE_POOLS[] if a.robot in v)
        idx = findfirst(==(a.robot), SPARE_POOLS[][pool])
        push!(j, () -> insert!(SPARE_POOLS[][pool], idx, a.robot))
        deleteat!(SPARE_POOLS[][pool], idx)
    end)

"""
`move_site(aid, site)` — re-plans where a not-yet-started assembly is built: its site moves to world `site = (x, y)` (the plan, and the initial placement of its still-empty body and transport units). The root assembly and an assembly that has started (parts have begun arriving) cannot be moved. If the new site overlaps a zone or another site, `apply!` rejects it -- check with `site_clear` first. Returns a change record.
"""
move_site(aid, site) = BasisChange(:move_site, (assembly = aid, site = Float64[site[1], site[2]]))

_def_change!(:move_site; args = (:assembly, :site), writes = (:site_plans, :scene_poses, :teleports), assigns = true,
    check = (env, a) -> all(isfinite, a.site) ? _site_movable(env, a.assembly) : "site must be a finite (x, y)",
    run! = function (env, a, j, ctx)
        aid = a.assembly; st = env.scene_tree
        cfg = start_config(_assembly_complete_node(env, aid))
        nodes = Any[get_node(st, aid)]
        tid = node_id(TransportUnitNode(get_node(st, aid)))
        has_vertex(st, tid) && push!(nodes, get_node(st, tid))
        old_cfg = global_transform(cfg)
        old = [(n, global_transform(n)) for n in nodes]            # **실제** 이전 자세 — 계획에서 다시 계산하지 않는다
        d = world_staging_disc(env, aid)
        haskey(ctx.origin, aid) || (ctx.origin[aid] = Vector{Float64}(get_center(d)[1:2]))
        push!(j, () -> (set_desired_global_transform!(cfg, old_cfg);
                        for (n, t) in old; set_desired_global_transform!(n, t); end))
        dx = a.site[1] - get_center(d)[1]; dy = a.site[2] - get_center(d)[2]
        set_desired_global_transform!(cfg, CoordinateTransformations.Translation(dx, dy, 0.0) ∘ old_cfg)
        for n in nodes                                              # 초기 배치 규칙 = set_scene_tree_to_initial_condition!
            set_desired_global_transform!(n, global_transform(start_config(get_start_node(n, env.sched))))
            record_world_teleport!(:site_place, node_id(n)); push!(ctx.placed, string(node_id(n)))
        end
        aid in ctx.moved || push!(ctx.moved, aid)
    end)

"""
`swap_battery(courier, target)` — the spare `courier` replaces `target`'s battery with a spare battery it carries (charge becomes 1.0). The two must be within reach (`in_reach`), and `courier` must be a pooled spare carrying at least one spare battery. Spare batteries are restocked when the spare is back at its depot slot. Returns a change record.
"""
swap_battery(courier, target) = BasisChange(:swap_battery, (courier = courier, target = target))

_def_change!(:swap_battery; args = (:courier, :target), writes = (:soc, :batteries), assigns = false,
    check = function (env, a)
        fl = _fleet()
        fl === nothing && return "this world has no battery accounting"
        haskey(fl.soc, a.target) || return "no robot $(_idstr(a.target)) with a battery"
        a.courier == a.target && return "a robot cannot swap its own battery"
        is_spare(a.courier) || return "$(_idstr(a.courier)) is not a pooled spare (couriers come from the spare pools)"
        spare_batteries(a.courier) >= 1 || return "$(_idstr(a.courier)) carries no spare battery — it refills at its depot slot"
        in_reach(env, a.courier, a.target) || return "$(_idstr(a.courier)) is not within reach of $(_idstr(a.target)) " *
            "(the gap between the two bodies must be ≤ one robot radius — drive there first: goto)"
        return nothing
    end,
    run! = function (env, a, j, ctx)
        fl = _fleet()
        old_soc = fl.soc[a.target]; had = haskey(SPARE_BATTERIES[], a.courier); old_n = spare_batteries(a.courier)
        push!(j, () -> (fl.soc[a.target] = old_soc;
                        had ? (SPARE_BATTERIES[][a.courier] = old_n) : delete!(SPARE_BATTERIES[], a.courier)))
        fl.soc[a.target] = 1.0
        SPARE_BATTERIES[][a.courier] = old_n - 1
    end)

"정박 슬롯 반지름 안의, 심부름 중이 아닌 예비는 배터리를 1 로 채운다(창고 재고 무한 가정, spec §6.3)."
function _refill_spare_batteries!(env)
    for (r, slot) in SPARE_SLOTS[]
        (is_spare(r) && !haskey(ERRANDS[], r) && spare_batteries(r) < 1) || continue
        norm(robot_pos(env, r) .- slot) <= default_robot_radius() && (SPARE_BATTERIES[][r] = 1)
    end
end

"""
`start_errand(rid, steps; max_steps = 9000)` — gives the pooled spare `rid` a job that spans many simulation steps. `steps` is a list of `goto`, `wait_until` and `act` steps, run in order. When the errand ends (done, failed, timed out or cancelled) the robot drives back to its depot slot. The outcome is recorded in `errand_results(env)`. Returns a change record.
"""
start_errand(rid, steps; max_steps::Integer = 9000) =
    BasisChange(:start_errand, (robot = rid, steps = collect(steps), max_steps = Int(max_steps)))
"`cancel_errand(rid)` — stops that robot's running errand and sends it back to its depot slot. Returns a change record."
cancel_errand(rid) = BasisChange(:cancel_errand, (robot = rid,))

_def_change!(:start_errand; args = (:robot, :steps, :max_steps), writes = (:errands,), assigns = false,
    check = function (env, a)
        isempty(a.steps) && return "an errand needs at least one step"
        all(s -> s isa ErrandStep, a.steps) || return "steps must be made by goto, wait_until, act"
        for s in a.steps                       # 갈 곳이 없는 goto 는 확정 뒤 매 스텝 예외가 된다 — 여기서 막는다
            s.kind === :goto || continue
            t = s.target
            ok = t isa BotID ? has_vertex(env.scene_tree, t) :
                 (t isa Union{Tuple,AbstractVector} && length(t) >= 2 && all(x -> x isa Real && isfinite(x), (t[1], t[2])))
            ok || return "goto target $(t isa AbstractID ? _idstr(t) : repr(t)) is neither an existing robot id nor a finite (x, y) position"
        end
        a.max_steps >= 1 || return "max_steps must be ≥ 1"
        is_spare(a.robot) || return "$(_idstr(a.robot)) is not a pooled spare — only pooled spares run errands"
        a.robot in FAULTED_ROBOTS[] && return "$(_idstr(a.robot)) is faulted"
        a.robot in ROBOT_BANS[] && return "$(_idstr(a.robot)) is banned"
        e = get(ERRANDS[], a.robot, nothing)
        e !== nothing && e.status !== :stranded && return "$(_idstr(a.robot)) already has an errand"
        return nothing
    end,
    run! = function (env, a, j, ctx)
        old = get(ERRANDS[], a.robot, nothing); seq0 = ERRAND_SEQ[]; n0 = get(ERRAND_STATS[], :started, 0)
        push!(j, () -> (old === nothing ? delete!(ERRANDS[], a.robot) : (ERRANDS[][a.robot] = old);
                        ERRAND_SEQ[] = seq0; ERRAND_STATS[][:started] = n0))
        ERRAND_SEQ[] += 1; _stat!(:started)
        ERRANDS[][a.robot] = Errand(ERRAND_SEQ[], a.robot, ErrandStep[s for s in a.steps], 1, 0, 0, a.max_steps,
                                    nothing, :running, :pending, "", ood_event_target())
        push!(ctx.errands, ERRAND_SEQ[])
    end)
_def_change!(:cancel_errand; args = (:robot,), writes = (:errands, :tows), assigns = false,
    check = function (env, a)
        e = get(ERRANDS[], a.robot, nothing)
        e === nothing && return "$(_idstr(a.robot)) has no errand"
        e.status === :running ? nothing : "$(_idstr(a.robot))'s errand is already $(e.status)"
    end,
    run! = function (env, a, j, ctx)
        e = ERRANDS[][a.robot]
        old = (e.status, e.outcome, e.why, e.entered); nres = length(ERRAND_RESULTS[]); nc = get(ERRAND_STATS[], :cancelled, 0)
        tow = get(TOW_LINKS[], a.robot, nothing)                              # 심부름이 끝나면 견인줄도 풀린다 — 되돌릴 때 다시 건다
        push!(j, () -> ((e.status, e.outcome, e.why, e.entered) = old; resize!(ERRAND_RESULTS[], nres);
                        ERRAND_STATS[][:cancelled] = nc; tow === nothing || (TOW_LINKS[][a.robot] = tow)))
        _end!(env, e, Int(SIM_STEP[]), :cancelled, "cancelled"; hook = false)   # 귀환 시계는 지금 스텝부터
    end)

"""
`tow_robot(courier, target)` — the spare `courier`, on an errand, hooks a tow line to the FAILED robot `target`. While hooked, `target` is dragged behind `courier` wherever it drives (it cannot move itself). The two must be within reach (`in_reach`), and `target` must not be attached to a transport unit (a robot whose team has formed and holds cargo cannot be towed). Used in an errand's `act` step: `goto(target)`, `act(e -> [tow_robot(c, target)])`, `goto(place)`, `act(e -> [drop_tow(c)])`. Returns a change record.
"""
tow_robot(courier, target) = BasisChange(:tow_robot, (courier = courier, target = target))
"`drop_tow(courier)` — releases the tow line `courier` holds (the towed robot stays where it is). The line is also released when the errand ends. Returns a change record."
drop_tow(courier) = BasisChange(:drop_tow, (courier = courier,))

_def_change!(:tow_robot; args = (:courier, :target), writes = (:tows,), assigns = false,
    check = function (env, a)
        a.courier == a.target && return "a robot cannot tow itself"
        a.target in FAULTED_ROBOTS[] || return "$(_idstr(a.target)) is not faulted — only a faulted robot can be towed"
        e = get(ERRANDS[], a.courier, nothing)
        (e !== nothing && e.status === :running) ||
            return "$(_idstr(a.courier)) is not running an errand — towing is a step of an errand (start_errand, then act)"
        haskey(TOW_LINKS[], a.courier) && return "$(_idstr(a.courier)) is already towing $(_idstr(TOW_LINKS[][a.courier]))"
        a.target in values(TOW_LINKS[]) && return "$(_idstr(a.target)) is already being towed"
        st = env.scene_tree
        isempty(Graphs.inneighbors(st, get_vtx(st, a.target))) ||
            return "$(_idstr(a.target)) is attached to a transport unit (its team has formed and holds cargo) — it cannot be towed"
        in_reach(env, a.courier, a.target) || return "$(_idstr(a.courier)) is not within reach of $(_idstr(a.target)) " *
            "(the gap between the two bodies must be ≤ one robot radius — drive there first: goto)"
        return nothing
    end,
    run! = function (env, a, j, ctx)
        push!(j, () -> delete!(TOW_LINKS[], a.courier))
        TOW_LINKS[][a.courier] = a.target
    end)
_def_change!(:drop_tow; args = (:courier,), writes = (:tows,), assigns = false,
    check = (env, a) -> haskey(TOW_LINKS[], a.courier) ? nothing : "$(_idstr(a.courier)) is not towing anything",
    run! = function (env, a, j, ctx)
        old = TOW_LINKS[][a.courier]
        push!(j, () -> (TOW_LINKS[][a.courier] = old))
        delete!(TOW_LINKS[], a.courier)
    end)

"""
`swap_body(courier, target)` — the spare `courier`, having driven up on an errand, swaps bodies with the FAILED robot `target`. `target` works again from where it stands: its team seat, the cargo it holds and its remaining assignments all carry on (also in the middle of forming, carrying or depositing). The failure does not disappear: `courier` is now the failed body (left beside that spot; `tow_robot` can clear it away) and is no longer a spare or a courier. Batteries stay with the bodies. The two must be within reach (`in_reach`). Used in an errand's `act` step: `goto(target)`, `act(e -> [swap_body(c, target)])`. Returns a change record.
"""
swap_body(courier, target) = BasisChange(:swap_body, (courier = courier, target = target))

_def_change!(:swap_body; args = (:courier, :target), writes = (:faulted, :soc, :pools, :errands, :tows, :teleports), assigns = false,
    check = function (env, a)
        a.courier == a.target && return "a robot cannot swap bodies with itself"
        a.target in FAULTED_ROBOTS[] || return "$(_idstr(a.target)) is not faulted — only a faulted robot's body is swapped out"
        a.courier in FAULTED_ROBOTS[] && return "$(_idstr(a.courier)) is faulted itself"
        a.target in values(TOW_LINKS[]) &&       # 성해진 로봇에 견인줄이 남으면 그 로봇이 계속 끌려간다
            return "$(_idstr(a.target)) is being towed — drop the tow first (drop_tow), then swap"
        e = get(ERRANDS[], a.courier, nothing)
        (e !== nothing && e.status === :running && is_spare(a.courier)) ||
            return "$(_idstr(a.courier)) is not a spare running an errand — it must drive to the robot first (start_errand: goto, then act)"
        in_reach(env, a.courier, a.target) || return "$(_idstr(a.courier)) is not within reach of $(_idstr(a.target)) " *
            "(the gap between the two bodies must be ≤ one robot radius — drive there first: goto)"
        return nothing
    end,
    run! = function (env, a, j, ctx)
        c, t = a.courier, a.target; fl = _fleet()
        pool = first(k for (k, v) in SPARE_POOLS[] if c in v); idx = findfirst(==(c), SPARE_POOLS[][pool])
        e = ERRANDS[][c]; tow = get(TOW_LINKS[], c, nothing)
        both = fl !== nothing && haskey(fl.soc, c) && haskey(fl.soc, t)
        sc, st = both ? (fl.soc[c], fl.soc[t]) : (nothing, nothing)
        nres = length(ERRAND_RESULTS[]); nd = get(ERRAND_STATS[], :done, 0)
        push!(j, () -> (delete!(FAULTED_ROBOTS[], c); push!(FAULTED_ROBOTS[], t);
                        both && (fl.soc[c] = sc; fl.soc[t] = st);
                        insert!(SPARE_POOLS[][pool], idx, c); ERRANDS[][c] = e;
                        tow === nothing || (TOW_LINKS[][c] = tow);
                        resize!(ERRAND_RESULTS[], nres); ERRAND_STATS[][:done] = nd))
        delete!(FAULTED_ROBOTS[], t); push!(FAULTED_ROBOTS[], c)          # 고장은 몸체에 있다 — 몸체가 옮겨 갔다
        both && (fl.soc[c] = st; fl.soc[t] = sc)                           # 배터리도 몸체를 따라간다
        deleteat!(SPARE_POOLS[][pool], idx)                                # 고장 난 몸체는 쓸 수 있는 예비가 아니다
        delete!(ERRANDS[], c); delete!(TOW_LINKS[], c)                     # 심부름은 여기서 끝난다(돌아갈 수 없다)
        push!(ERRAND_RESULTS[], (id = e.id, robot = c, outcome = :done,
                                 why = "swapped bodies with $(_idstr(t)); this robot now holds the faulted body",
                                 event = e.event, step_index = e.index, ended = Int(SIM_STEP[])))
        _stat!(:done)
        record_world_teleport!(:swap, c); record_world_teleport!(:swap, t)  # 두 몸체가 자리를 맞바꿨다(닿는 거리 안)
    end)
