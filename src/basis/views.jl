# src/basis/views.jl — 보기·계산 (spec §4.1–4.2). 세계를 바꾸지 않는다.
"`robot_pos(env, rid)` — world `(x, y)` of one robot."
robot_pos(env, rid) = Vector{Float64}(robot_pos2d(env, rid))

"`event_target()` — id of the robot this event points at, or `nothing` if the event names no robot."
event_target() = ood_event_target()

_team_node(n) = n isa Union{FormTransportUnit,TransportUnitGo,DepositCargo}

function _robot_stage(env, rid)
    s = env.sched; act = sort!(collect(env.cache.active_set))
    for v in act
        n = get_node(s, v).node
        _team_node(n) && haskey(robot_team(n), rid) || continue
        return n isa DepositCargo ? :depositing : n isa TransportUnitGo ? :carrying : :forming
    end
    for v in act       # 자리에 도착해 팀을 기다리는가(슬롯 노드가 진행 중) — 그 자리를 몸으로 차지하고 있다
        n = get_node(s, v).node
        (n isa RobotGo && bound_to_agent(n, rid)) || continue
        any(w -> get_node(s, w).node isa FormTransportUnit, Graphs.outneighbors(get_graph(s), v)) && return :waiting
    end
    for v in act       # 다음 자리로 가는 중인가(다음 노드가 슬롯)
        n = get_node(s, v).node
        (n isa RobotGo && bound_to_agent(n, rid)) || continue
        any(w -> get_node(s, w).node isa RobotGo, Graphs.outneighbors(get_graph(s), v)) && return :approach
    end
    return :idle
end

function _role(rid)
    haskey(ERRANDS[], rid) && return :courier
    is_spare(rid) && return :spare
    return :fleet
end

"""
`robots(env)` — every robot (fleet and pooled spares), ordered by id: `(id, pos, soc, faulted, banned, role, stage, errand)`. `role` is `:fleet`, `:spare` (in a depot pool) or `:courier` (a spare on an errand). `stage` is what the robot is doing now: `:idle` (no work), `:approach` (driving to its team seat), `:waiting` (at its seat, waiting for the team to form -- it occupies that seat), `:forming`, `:carrying`, `:depositing`.
"""
function robots(env)
    ids = AbstractID[node_id(n) for n in get_nodes(env.scene_tree) if matches_template(RobotNode, n)]
    sort!(unique!(ids); by = string)
    fl = _fleet()
    return [(id = r, pos = robot_pos(env, r),
             soc = fl === nothing ? 1.0 : Float64(get(fl.soc, r, 1.0)),
             faulted = r in FAULTED_ROBOTS[], banned = r in ROBOT_BANS[], role = _role(r),
             stage = _robot_stage(env, r),
             errand = haskey(ERRANDS[], r) ? ERRANDS[][r].status : nothing) for r in ids]
end

"`zones(env)` — one `(key, center, radius)` per restricted zone. A zone is an external condition: nothing can change or remove it."
zones(env) = [(key = k, center = Vector{Float64}(get_center(b))[1:2], radius = Float64(get_radius(b)))
              for (k, b) in sort!(collect(active_restriction_zones()); by = p -> string(first(p)))]

"""
조립체 `aid` 의 현장에 부품이 **실제로** 도착하기 시작했는가: 몸체에 부품이 붙었거나, 그 구성 부품의 운반이 도착했거나
하역·끼우기에 들어섰다. 오는 중인 운반은 안 센다(목표가 현장을 따라 움직인다).
엔진의 `_assembly_started`(첫 OpenBuildStep 이 열렸는가)는 첫 스텝에 전 조립체가 참이 되어 "아직 옮길 수 있는가" 를 못 가른다.
"""
function _site_started(env, aid)
    asm = get_node(env.scene_tree, aid)
    isempty(get_children(get_transform_node(asm))) || return true
    parts = keys(assembly_components(asm)); s = env.sched; c = env.cache.closed_set; a = env.cache.active_set
    for v in Graphs.vertices(get_graph(s))
        (v in c || v in a) || continue
        n = get_node(s, v).node
        id = n isa LiftIntoPlace ? node_id(entity(n)) :
             n isa Union{TransportUnitGo,DepositCargo} ? cargo_id(entity(n)) : continue
        id in parts || continue
        (v in c || !(n isa TransportUnitGo)) && return true
    end
    return false
end

"`assemblies(env)` — one `(id, site, radius, started, done, is_root, movable)` per assembly. `site` is the world `(x, y)` of the place it is built. `started` is true once parts have begun arriving at that site. `movable` is true when the site can still be moved: not the final assembly, not started, and its body and transport unit still empty."
function assemblies(env)
    root = root_assembly(env)
    out = NamedTuple[]
    for aid in sort!(collect(keys(env.staging_circles)); by = string)
        ac = _assembly_complete_node(env, aid); ac === nothing && continue
        d = world_staging_disc(env, aid)
        v = get_vtx(env.sched, node_id(ac))
        push!(out, (id = aid, site = Vector{Float64}(get_center(d))[1:2], radius = Float64(get_radius(d)),
                    started = _site_started(env, aid), done = v in env.cache.closed_set, is_root = aid == root,
                    movable = _site_movable(env, aid) === nothing))
    end
    return out
end

"`build_area(env)` — the disc `(center, radius)` every site must stay inside: it is centred on the world origin and reaches out to the ring of spare depots, and it never changes. A site may only be placed where its whole disc lies inside it (`apply!` refuses a place outside), so a search for a place is a search over this disc and nothing beyond it."
build_area(env) = (center = Float64[0.0, 0.0], radius = Float64(spare_depot_distance()))

"현장 `aid` 의 원이 `site` 에서 건설 영역 밖으로 나가는가 — 나가면 사유, 아니면 nothing."
function _outside_build_area_reason(env, aid, site)
    ba = build_area(env); far = norm(site .- ba.center) + Float64(get_radius(world_staging_disc(env, aid)))
    far <= ba.radius + 1e-9 ? nothing :
        "would reach outside the build area (farthest point $(round(far; digits = 3)) from its centre, radius $(round(ba.radius; digits = 3)))"
end

"`robot_radius()` — the body radius of one robot, a constant of this world. Clearances are counted in it."
robot_radius() = Float64(default_robot_radius())

"`robot_body(env, rid)` — `(center, radius)` of the body robot `rid` is measured by: its own disc, or, while it is attached to a transport unit, that unit's disc. Two robots are WITHIN REACH of each other (the condition for handing over a battery, and for an errand step that goes to a robot) when the gap between their bodies is at most one robot radius: the distance between the two centers is no more than `radius_a + radius_b + robot_radius()`."
robot_body(env, rid) = ((c, r) = _body(env, rid); (center = c, radius = r))

"""
`nav_goals(env)` — every unfinished goal that something must DRIVE to: `(vtx, kind, from, goal, radius, site)`. `vtx` is its schedule vertex; `kind` is `:robot` or `:transport` (a transport unit carrying cargo); `from` is where that mover is now and `goal` where it must arrive, both world `(x, y)`; `radius` is the mover's body radius; `site` is the assembly whose site the goal belongs to, or `nothing`. A goal that belongs to a site moves with that site by the same offset; `from` does NOT change when a site moves, so to ask about a goal after a move use the reported `from` and the shifted `goal`. Whether a zone blocks a goal is not reported here: ask `path_status(env, from, goal, radius)`.
"""
function nav_goals(env)
    out = NamedTuple[(vtx = t.vtx, kind = t.kind, from = Vector{Float64}(t.pos)[1:2], goal = Vector{Float64}(t.goal)[1:2],
                      radius = Float64(t.radius), site = _cfg_site(env, goal_config(get_node(env.sched, t.vtx).node)))
                     for t in _nav_goal_targets(env)]
    return sort!(out; by = x -> x.vtx)
end

"""
`path_status(env, from, to, radius)` — can a body of that `radius` drive from `from` to `to` (world `(x, y)` points) with the zones that stand now? One geometric answer: `:clear` (a path exists); `:engulfed` (a body standing at `to` would overlap a zone -- nothing can arrive there); `:disconnected` (both ends are free but zones cut every path between them); `:agent_trapped` (the body at `from` stands inside a zone now; it is pushed out, so this alone does not block). A goal is BLOCKED by a zone exactly when its status is `:engulfed` or `:disconnected`. Zones never go away, so a blocked goal cannot close until it is freed, and EVERY blocked goal has to be freed, whichever zone blocks it: which zone it is, and which event brought it, are not reported and are not needed. Only zones are considered -- other robots and sites are not obstacles here. It reads only and may be asked about any points, including where a goal would be after a move. Each call is a grid search over the ground, far costlier than a distance test: ask it only about the goals whose position would change, and only after the cheap tests have passed.
"""
path_status(env, from, to, radius) =
    free_space_status(Float64[from[1], from[2]], Float64[to[1], to[2]], collect(values(RESTRICTION_ZONES[])), Float64(radius);
                      cell = max(0.5 * Float64(default_robot_radius()), 1e-3))

"`blocked_assemblies(env)` — ids of the assemblies whose site disc overlaps a zone AND can still be moved (not the root, not started). For everything a zone blocks, use `blocked_goals`."
function blocked_assemblies(env)
    m = Float64(default_robot_radius()); zs = zones(env)
    return AbstractID[a.id for a in assemblies(env) if _site_movable(env, a.id) === nothing &&
                      any(z -> norm(a.site .- z.center) < a.radius + z.radius + m, zs)]
end

"""
`site_clear(env, aid, site; with = Dict())` — can assembly `aid`'s site be placed at world `site = (x, y)`? Returns `(ok, why)`. `ok` is false when the site disc would not lie entirely inside `build_area(env)`, when the site would overlap a zone (including the room the robots and transport units working there need), overlap another site, or sit on another site's goals, or when ANY goal that belongs to this site would still be blocked by a zone at the new place -- by the same test `blocked_goals` applies (the body that goes to the goal would overlap a zone, or no free path leads to it). So when every site moved in a batch passes, none of those sites' goals is blocked by a zone any more. It says nothing about goals of other sites, and whether the build then finishes is decided by the simulation; `why` says what it overlaps and by how much. A site that contains other sites may only move together with them by the SAME offset (put all of them in `with`) or to a place completely clear of them. `with` maps the other assemblies moved in the same batch to their candidate sites (`id => (x, y)`); they are checked as if already there. It does NOT find a place: generating candidates and filtering them with this function is the caller's job. No place outside `build_area(env)` ever passes, so the candidates are the positions inside that disc at a spacing the caller chooses; when none of them passes, there is no place to move the site to. Each call is a full geometric check, so search nearest-first from where the site stands now, in steps proportional to the site's radius, and stop at the first place that passes.
"""
function site_clear(env, aid, site; with = Dict{AbstractID,Vector{Float64}}())
    # 좌표는 벡터든 설명이 적은 꼴 `(x, y)`(튜플)이든 받는다 — `move_site` 와 같은 관용구(`test/b2_move_site.jl [10]`).
    w = _outside_build_area_reason(env, aid, Float64[site[1], site[2]])
    w === nothing && (w = _site_clear_reason(env, aid, Float64[site[1], site[2]]; goals = _site_goals(env),
            placed = Dict{AbstractID,Vector{Float64}}(k => Float64[v[1], v[2]] for (k, v) in with)))
    w === nothing && (w = _site_goals_blocked_reason(env, aid, Float64[site[1], site[2]]))
    return (ok = w === nothing, why = something(w, ""))
end

"현장 `aid` 를 `site` 로 옮겼을 때 그 현장에 딸린 목표가 `blocked_goals` 와 같은 판정으로 막히는가 — 막히면 사유, 아니면 nothing."
function _site_goals_blocked_reason(env, aid, site)
    d = site .- Vector{Float64}(get_center(world_staging_disc(env, aid))[1:2])
    navs = [t for t in _nav_goal_targets(env) if _cfg_site(env, goal_config(get_node(env.sched, t.vtx).node)) == aid]
    isempty(navs) && return nothing
    moved = [merge(t, (goal = (g = Vector{Float64}(collect(t.goal)); g[1:2] .+= d; g),)) for t in navs]
    nb = length(zone_blockage(env; navs = moved).blocked)
    nb == 0 ? nothing : "$(nb) of the $(length(navs)) goals of this site would still be blocked by a zone there"
end

"""
`blocked_goals(env)` — EVERY navigation goal a zone blocks: `(vtx, kind, status, goal, site, movable)`. `site` is the assembly whose site the goal belongs to (`nothing` if none); `movable` says whether the site is not the root and has not started receiving parts. A goal with `movable = false` (root, already-started assembly, or a goal that belongs to no site) cannot be freed by moving a site. Every goal listed is blocked now by a zone that stands now, and zones never go away: none of these goals can close until it is freed, and neither can anything that waits on it. So ALL listed goals need freeing -- which zone blocks a goal, and what waits behind it, are not needed to decide that and are not reported.
"""
function blocked_goals(env)
    out = NamedTuple[]
    for t in zone_blockage(env).blocked
        n = get_node(env.sched, t.vtx).node
        site = _cfg_site(env, goal_config(n))
        push!(out, (vtx = t.vtx, kind = t.kind, status = t.status,
                    goal = Vector{Float64}(project_to_2d(global_transform(goal_config(n)).translation)),
                    site = site, movable = site !== nothing && _site_movable(env, site) === nothing))
    end
    return sort!(out; by = x -> x.vtx)
end

"`pending_work(env, rid)` — number of FUTURE assignments the robot holds (finished work and work in progress are not counted). For work in progress see `stage` in `robots(env)` and `teams(env)`."
function pending_work(env, rid)
    s = env.sched; n = 0
    for e in Graphs.edges(get_graph(s))
        is_assignment_edge(s, e.src, e.dst) || continue
        (e.dst in env.cache.closed_set || e.dst in env.cache.active_set) && continue
        bound_to_agent(get_node(s, e.src).node, rid) && (n += 1)
    end
    return n
end

"""
`teams(env)` — one `(cargo, members, open_seats, stage)` per unfinished transport team. `stage` is `:future`, `:forming`, `:carrying` or `:depositing`. `open_seats` is the number of seats no robot is assigned to yet.
"""
function teams(env)
    s = env.sched; G = get_graph(s); c = env.cache.closed_set; a = env.cache.active_set
    out = NamedTuple[]
    for v in sort!(collect(Graphs.vertices(G)))
        n = get_node(s, v).node
        n isa FormTransportUnit || continue
        vg = [w for w in Graphs.outneighbors(G, v) if get_node(s, w).node isa TransportUnitGo]
        vd = isempty(vg) ? Int[] : [w for w in Graphs.outneighbors(G, first(vg)) if get_node(s, w).node isa DepositCargo]
        (!isempty(vd) && first(vd) in c) && continue
        stage = !(v in c) ? (v in a ? :forming : :future) :
                (!isempty(vg) && !(first(vg) in c)) ? :carrying : :depositing
        ids = sort!(collect(keys(robot_team(n))); by = string)
        push!(out, (cargo = cargo_id(entity(n)), members = AbstractID[i for i in ids if valid_id(i)],
                    open_seats = count(!valid_id, ids), stage = stage))
    end
    return out
end

"`spares(env)` — one `(pool, ids, slot, batteries)` per depot pool. The three lists are index-aligned: `ids[i]` is a spare robot, `slot[i]` its home position `(x, y)`, `batteries[i]` the number of spare batteries it carries."
spares(env) = [(pool = k, ids = AbstractID[r for r in v],
                slot = [get(SPARE_SLOTS[], r, nothing) for r in v],
                batteries = [spare_batteries(r) for r in v])
               for (k, v) in sort!(collect(SPARE_POOLS[]); by = p -> string(first(p)))]

"`progress(env)` — `(closed, total)`: finished work nodes and all work nodes."
progress(env) = (closed = length(env.cache.closed_set), total = Graphs.nv(get_graph(env.sched)))

"`nearest_spare(env, pos)` — id of the pooled spare (not on an errand) closest to the point `pos = (x, y)`, or `nothing` when no such spare exists."
function nearest_spare(env, pos)
    best, bd = nothing, Inf
    for s in spares(env), r in s.ids
        haskey(ERRANDS[], r) && continue
        d = norm(robot_pos(env, r) .- Vector{Float64}(pos)[1:2])
        (d < bd || (d == bd && string(r) < string(best))) && ((best, bd) = (r, d))
    end
    return best
end

SWAP_REACH() = 3 * Float64(default_robot_radius())
"로봇의 **몸체** `(중심, 반지름)`: 운반 유닛에 붙어 있으면 그 유닛이 몸체다(혼자 화물을 든 로봇은 유닛 한가운데 있다)."
function _body(env, rid)
    st = env.scene_tree
    for p in Graphs.inneighbors(st, get_vtx(st, rid))
        u = get_node(st, p)
        matches_template(TransportUnitNode, u) &&
            return (Vector{Float64}(project_to_2d(global_transform(u).translation)), _agent_radius(u))
    end
    return (robot_pos(env, rid), Float64(default_robot_radius()))
end

"""
`in_reach(env, a, b)` — true when robots `a` and `b` are within reach of each other (the condition for a battery swap, a tow and a body swap): the gap between their BODIES is at most one robot radius. A robot attached to a transport unit is measured by that unit's body.
"""
function in_reach(env, a, b)
    (pa, ra), (pb, rb) = _body(env, a), _body(env, b)
    return norm(pa .- pb) <= ra + rb + Float64(default_robot_radius())
end
