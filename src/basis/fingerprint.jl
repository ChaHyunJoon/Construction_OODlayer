# src/basis/fingerprint.jl — 세계 지문과 스케줄 스냅샷 (spec §5.3 개정 A6).
# 지문은 "apply! 가 되돌린 뒤 세계가 사전과 같은가", "변경이 선언한 영역만 썼는가(P0)", "apply! 밖 쓰기가 있었는가" 를 재는 한 벌이다.
_r6(x) = round(Float64(x); digits = 6)

function _sched_fp(sched)
    G = get_graph(sched)
    nodes = Dict{Int,String}(); times = Dict{Int,NTuple{2,Float64}}()
    for v in Graphs.vertices(G)
        n = get_node(sched, v).node
        nodes[v] = string(nameof(typeof(n)), "|", get_vtx_id(sched, v), "|",
                          join(sort!(string.(_responsible_robots(n))), ","))
        times[v] = (_r6(get_t0(sched, v)), _r6(get_tF(sched, v)))
    end
    return (edges = Set((e.src, e.dst) for e in Graphs.edges(G)), nodes = nodes, times = times)
end

"런타임에 include 되는 계층(navigator)의 `const X = Ref(…)` 값을 **지금 바인딩에서** 읽는다. 없으면 nothing. (`_fleet` 과 같은 이유: 다시 include 하면 상자가 바뀐다.)"
_late_ref(n::Symbol) = isdefined(@__MODULE__, n) ? Base.invokelatest(getglobal, @__MODULE__, n)[] : nothing

function _world_fp(env)
    sf = _sched_fp(env.sched)
    scene = Dict{String,Vector{Float64}}()
    for n in get_nodes(env.scene_tree)
        scene[string(node_id(n))] = _r6.(collect(_pose_global(get_transform_node(n)).translation))
    end
    for (id, p) in physical_poses(env)[1]              # RVO 위치가 권위인 에이전트
        startswith(id, "rvo:") && (scene[id] = _r6.(p))
    end
    sites = Dict{String,Vector{Float64}}()
    for aid in keys(env.staging_circles)
        ac = _assembly_complete_node(env, aid); ac === nothing && continue
        sites[string(aid)] = _r6.(collect(_pose_global(start_config(ac)).translation))
    end
    fl = _fleet()
    return (
        sched_edges = sf.edges, sched_nodes = sf.nodes, sched_times = sf.times,
        cache = (closed = Set(env.cache.closed_set), active = Set(env.cache.active_set)),
        scene_poses = scene,
        scene_links = Set((string(edge_source(e)), string(edge_target(e))) for e in edges(env.scene_tree)),
        site_plans = sites,
        zones = Dict(string(k) => vcat(_r6.(collect(get_center(b))), _r6(get_radius(b))) for (k, b) in active_restriction_zones()),
        bans = Set(string.(collect(ROBOT_BANS[]))),
        cargo_bans = Dict(string(k) => v for (k, v) in STANDING_CARGO_BANS[]),
        pools = Dict(string(k) => string.(v) for (k, v) in SPARE_POOLS[]),
        batteries = Dict(string(r) => spare_batteries(r) for r in keys(SPARE_SLOTS[])),
        soc = fl === nothing ? Dict{String,Float64}() : Dict(string(k) => _r6(v) for (k, v) in fl.soc),
        faulted = Set(string.(collect(FAULTED_ROBOTS[]))),
        errands = (running = Dict(string(r) => (e.id, e.index, e.status, e.outcome) for (r, e) in ERRANDS[]),
                   finished = length(ERRAND_RESULTS[])),
        tows = Dict(string(k) => string(v) for (k, v) in TOW_LINKS[]),
        slots = Dict(string(k) => _r6.(collect(v)) for (k, v) in SPARE_SLOTS[]),
        thresholds = (stall = _late_ref(:STALL_SOC_DEFAULT), replace = _late_ref(:REPLACE_SOC_THRESHOLD)),
        teleports = length(WORLD_TELEPORT_LOG[]))
end

_fp_diff(a, b) = Symbol[k for k in keys(a) if getfield(a, k) != getfield(b, k)]
world_hash(env) = hash(_world_fp(env))

"""
스케줄의 가벼운 스냅샷: 노드 **참조**·간선·팀 명부 사본·시각·캐시. (노드를 deepcopy 하면 변환 트리가 복제돼 세계와 끊긴다.)
"""
function _sched_snapshot(env)
    s = env.sched; G = get_graph(s); vs = collect(Graphs.vertices(G))
    teams = Tuple{Any,Any}[]
    for v in vs
        n = get_node(s, v).node
        _team_node(n) && push!(teams, (robot_team(n), copy(robot_team(n))))
    end
    return (edges = [(e.src, e.dst) for e in Graphs.edges(G)],
            nodes = Dict(v => get_node(s, v) for v in vs),
            times = Dict(v => (get_t0(s, v), get_tF(s, v)) for v in vs),
            teams = teams,
            closed = copy(env.cache.closed_set), active = copy(env.cache.active_set),
            queue = deepcopy(env.cache.node_queue))
end

function _sched_restore!(env, snap)
    s = env.sched; G = get_graph(s)
    for e in collect(Graphs.edges(G)); Graphs.rem_edge!(G, e); end
    for (u, v) in snap.edges; Graphs.add_edge!(G, u, v); end
    for (v, n) in snap.nodes; replace_in_schedule!(s, n, get_vtx_id(s, v)); end
    for (team, old) in snap.teams; empty!(team); merge!(team, old); end
    for (v, (t0, tF)) in snap.times; set_t0!(s, v, t0); set_tF!(s, v, tF); end
    c = env.cache
    empty!(c.closed_set); union!(c.closed_set, snap.closed)
    empty!(c.active_set); union!(c.active_set, snap.active)
    empty!(c.node_queue); for (k, p) in snap.queue; enqueue!(c.node_queue, k => p); end
    return nothing
end

"body 구간에서 apply! 밖 세계 쓰기가 있었는가: 시작 지문 → 각 apply! 의 (입구, 출구) → 끝 지문이 사슬로 이어져야 한다."
function off_apply_writes(h_start::UInt, calls, h_end::UInt)
    h = h_start
    for c in calls
        c.h_in == h || return true
        h = c.h_out
    end
    return h != h_end
end
