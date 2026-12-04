# Composition primitives: each change record performs one specified mutation.
# Target selection, domain checks, sequencing and undo policy belong to the tool
# assembled by the model; apply! supplies the execution/rollback infrastructure.

const ATOMIC_STORES = Dict{Symbol,NamedTuple}(
    :bans => (ref = ROBOT_BANS, writes = (:bans,), assigns = true),
    :cargo_bans => (ref = STANDING_CARGO_BANS, writes = (:cargo_bans,), assigns = true),
    :batteries => (ref = SPARE_BATTERIES, writes = (:batteries,), assigns = false),
    :faulted => (ref = FAULTED_ROBOTS, writes = (:faulted,), assigns = false),
    :pools => (ref = SPARE_POOLS, writes = (:pools,), assigns = true),
    :errands => (ref = ERRANDS, writes = (:errands,), assigns = false),
    :errand_results => (ref = ERRAND_RESULTS, writes = (:errands,), assigns = false),
    :tows => (ref = TOW_LINKS, writes = (:tows,), assigns = false),
    :slots => (ref = SPARE_SLOTS, writes = (:slots,), assigns = false),
)

function _atomic_store(store::Symbol)
    if store === :soc
        fleet = _fleet()
        fleet === nothing && error("battery accounting is unavailable")
        return fleet.soc
    end
    haskey(ATOMIC_STORES, store) || error("unknown store :$store")
    return ATOMIC_STORES[store].ref[]
end

_atomic_path(value, path) = foldl((v, key) -> key isa Symbol && !(v isa AbstractDict) ?
                               getproperty(v, key) : getindex(v, key), path; init = value)

"""
`basis_read(env, store::Symbol; path=())` — read a COPY of a store or a value at a path. Stores: `:bans` (set of banned robot ids), `:cargo_bans` (robot id => heaviest-cargo count), `:batteries` (spare id => stock; absent means one), `:soc` (robot id => charge), `:faulted` (set of failed ids), `:pools` (pool key => vector of spare ids), `:errands` (robot id => Errand), `:errand_results` (vector), `:tows` (courier id => failed id), `:slots` (spare id => depot position). A path is a tuple of dictionary keys, vector indices or object field Symbols. This operation does not select a target or change anything.
"""
basis_read(env, store::Symbol; path = ()) = deepcopy(_atomic_path(_atomic_store(store), path))

"""
`basis_put(store::Symbol, key, value; path=())` — one dictionary assignment at the specified store/path. Returns an atomic change record; does not select a key, validate a domain policy or change the world when called.
"""
basis_put(store::Symbol, key, value; path = ()) = BasisChange(:basis_put, (store = store, path = Tuple(path), key = key, value = value))
"""
`basis_delete(store::Symbol, key; path=())` — delete one dictionary entry at the specified store/path. Returns an atomic change record; a missing key is a no-op.
"""
basis_delete(store::Symbol, key; path = ()) = BasisChange(:basis_delete, (store = store, path = Tuple(path), key = key))
"""
`basis_include(store::Symbol, value; path=())` — insert one supplied member into a set. Returns an atomic change record; does not choose the member.
"""
basis_include(store::Symbol, value; path = ()) = BasisChange(:basis_include, (store = store, path = Tuple(path), value = value))
"""
`basis_exclude(store::Symbol, value; path=())` — remove one supplied member from a set. Returns an atomic change record; absence is a no-op.
"""
basis_exclude(store::Symbol, value; path = ()) = BasisChange(:basis_exclude, (store = store, path = Tuple(path), value = value))
"""
`basis_append(store::Symbol, value; path=())` — append one supplied item to a vector. Returns an atomic change record.
"""
basis_append(store::Symbol, value; path = ()) = BasisChange(:basis_append, (store = store, path = Tuple(path), value = value))
"""
`basis_insert(store::Symbol, index::Integer, value; path=())` — insert one supplied item at one vector index. Returns an atomic change record.
"""
basis_insert(store::Symbol, index::Integer, value; path = ()) = BasisChange(:basis_insert, (store = store, path = Tuple(path), index = Int(index), value = value))
"""
`basis_remove_at(store::Symbol, index::Integer; path=())` — remove one vector item at one index. Returns an atomic change record.
"""
basis_remove_at(store::Symbol, index::Integer; path = ()) = BasisChange(:basis_remove_at, (store = store, path = Tuple(path), index = Int(index)))
"""
`basis_set_field(store::Symbol, field::Symbol, value; path=())` — assign one field of a mutable object at the supplied path, such as an Errand status. Returns an atomic change record.
"""
basis_set_field(store::Symbol, field::Symbol, value; path = ()) = BasisChange(:basis_set_field, (store = store, path = Tuple(path), field = field, value = value))

# These handlers supply mechanical undo only. They never search for robot ids,
# combine domain mutations, consume a battery or decide whether to tow a robot.
function _atomic_mutation!(kind, env, a, journal, context)
    target = _atomic_path(_atomic_store(a.store), a.path)
    if kind === :basis_put
        had = haskey(target, a.key); old = get(target, a.key, nothing)
        push!(journal, () -> had ? (target[a.key] = old) : delete!(target, a.key))
        target[a.key] = a.value
    elseif kind === :basis_delete
        had = haskey(target, a.key); old = get(target, a.key, nothing)
        push!(journal, () -> had ? (target[a.key] = old) : nothing)
        delete!(target, a.key)
    elseif kind in (:basis_include, :basis_exclude)
        had = a.value in target
        push!(journal, () -> had ? push!(target, a.value) : delete!(target, a.value))
        kind === :basis_include ? push!(target, a.value) : delete!(target, a.value)
    elseif kind === :basis_append
        size0 = length(target); push!(journal, () -> resize!(target, size0))
        push!(target, a.value)
    elseif kind === :basis_insert
        1 <= a.index <= length(target) + 1 || error("insertion index out of bounds")
        inserted = Ref(false)
        push!(journal, () -> inserted[] ? deleteat!(target, a.index) : nothing)
        insert!(target, a.index, a.value); inserted[] = true
    elseif kind === :basis_remove_at
        old = target[a.index]; removed = Ref(false)
        push!(journal, () -> removed[] ? insert!(target, a.index, old) : nothing)
        deleteat!(target, a.index); removed[] = true
    else
        old = getproperty(target, a.field)
        push!(journal, () -> setproperty!(target, a.field, old))
        setproperty!(target, a.field, a.value)
    end
end

const ATOMIC_MUTATIONS = (
    :basis_put => (:store, :path, :key, :value),
    :basis_delete => (:store, :path, :key),
    :basis_include => (:store, :path, :value),
    :basis_exclude => (:store, :path, :value),
    :basis_append => (:store, :path, :value),
    :basis_insert => (:store, :path, :index, :value),
    :basis_remove_at => (:store, :path, :index),
    :basis_set_field => (:store, :path, :field, :value),
)

# Store selection is data, so apply! obtains writes/assigns for each record rather
# than granting every atomic mutation access to every fingerprint component.
for (kind, args) in ATOMIC_MUTATIONS
    let kind = kind
        _def_change!(kind; args = args, writes = (), assigns = false,
            check = (env, a) -> a.store === :soc || haskey(ATOMIC_STORES, a.store) ? nothing : "unknown store :$(a.store)",
            run! = (env, a, journal, context) -> _atomic_mutation!(kind, env, a, journal, context))
    end
end

function _change_spec(change::BasisChange)
    spec = CHANGE_SPECS[change.kind]
    change.kind in first.(ATOMIC_MUTATIONS) || return spec
    store = change.args.store
    store_spec = store === :soc ? (writes = (:soc,), assigns = false) :
                 get(ATOMIC_STORES, store, (writes = (), assigns = false))
    return merge(spec, (writes = Set{Symbol}(store_spec.writes), assigns = store_spec.assigns))
end

"`basis_vertices(env)` — schedule vertex numbers. Reads only; selects no task."
basis_vertices(env) = collect(Graphs.vertices(get_graph(env.sched)))
"`basis_edges(env)` — schedule edges as (source, destination) integer pairs. Reads only."
basis_edges(env) = [(e.src, e.dst) for e in Graphs.edges(get_graph(env.sched))]
"`basis_node(env, vertex)` — schedule node at one supplied vertex. Read its fields; do not mutate it directly."
basis_node(env, vertex::Integer) = get_node(env.sched, vertex).node
"`basis_predecessors(env, vertex)` — incoming schedule neighbors of one supplied vertex. Reads only."
basis_predecessors(env, vertex::Integer) = collect(Graphs.inneighbors(get_graph(env.sched), vertex))
"`basis_successors(env, vertex)` — outgoing schedule neighbors of one supplied vertex. Reads only."
basis_successors(env, vertex::Integer) = collect(Graphs.outneighbors(get_graph(env.sched), vertex))
"`basis_closed(env)` — completed schedule vertices. Returns a copy; reads only."
basis_closed(env) = copy(env.cache.closed_set)
"`basis_active(env)` — active schedule vertices. Returns a copy; reads only."
basis_active(env) = copy(env.cache.active_set)
"`basis_owner(env, vertex)` — robot id owning one supplied assignment-source vertex, or nothing. Reads only."
basis_owner(env, vertex::Integer) = _edge_owner_id(env.sched, vertex)
"`basis_assignment_edge(env, source, destination)` — whether this supplied edge is an assignment edge. Reads only."
basis_assignment_edge(env, source::Integer, destination::Integer) = is_assignment_edge(env.sched, source, destination)
"`basis_add_edge(source, destination)` — add one supplied schedule edge. Returns an atomic change record; does not select vertices or plan a route."
basis_add_edge(source::Integer, destination::Integer) = BasisChange(:basis_add_edge, (source = Int(source), destination = Int(destination)))
"`basis_remove_edge(source, destination)` — remove one supplied schedule edge. Returns an atomic change record; does not select vertices or release a robot's other work."
basis_remove_edge(source::Integer, destination::Integer) = BasisChange(:basis_remove_edge, (source = Int(source), destination = Int(destination)))

for kind in (:basis_add_edge, :basis_remove_edge)
    let kind = kind
        _def_change!(kind; args = (:source, :destination), writes = (:sched_edges,), assigns = true,
            check = (env, a) -> all(v -> v in Graphs.vertices(get_graph(env.sched)), (a.source, a.destination)) ? nothing : "unknown schedule vertex",
            run! = function (env, a, journal, context)
                graph = get_graph(env.sched); had = Graphs.has_edge(graph, a.source, a.destination)
                push!(journal, () -> had ? Graphs.add_edge!(graph, a.source, a.destination) : Graphs.rem_edge!(graph, a.source, a.destination))
                kind === :basis_add_edge ? Graphs.add_edge!(graph, a.source, a.destination) : Graphs.rem_edge!(graph, a.source, a.destination)
            end)
    end
end

"""
`basis_assign(rid, slot)` — give one task slot to robot `rid`. `slot` is the destination vertex of an assignment edge (see `basis_assignment_edge`; `basis_owner(env, source)` names the robot that holds it). WHAT MOVES: the slot and everything after it in the old owner's own chain -- the transport-team seat that slot leads to, the move after that delivery, and every later slot of the old owner -- now belong to `rid`; to hand over ALL of a robot's remaining work, give only its earliest unfinished slot (giving a later one as well would link `rid`'s chain to itself). WHAT STAYS: the old owner keeps everything before the slot (finished work, and work it was doing before reaching the slot), any errand, and its body where it stands. Precedence between tasks and the other members of each team are unchanged; only which robot fills the seat changes. `rid` goes to the slot after finishing its own earlier work; a spare taken from its pool starts from its depot slot. Nothing else is reassigned and no solver runs: the work goes exactly where you put it. REJECTED when: `rid` is faulted, banned or still in a pool (remove it from `:pools` first); the slot is already closed; or linking would make a cycle -- `rid`'s own later work already depends on that slot, which happens between two fleet robots that share a later transport team. Returns an atomic change record.
"""
basis_assign(rid, slot::Integer) = BasisChange(:basis_assign, (robot = rid, slot = Int(slot)))
"""
`basis_set_site(aid, site)` — set where assembly `aid` is built: its site disc moves to world `site = (x, y)` (with the still-empty body and transport units placed there). Only a site that no part has reached yet and that is not the final assembly can move. `apply!` tests ONLY the sites that are moved, each at its new place -- sites left where they are are never tested, against each other or against anything. It REJECTS the move when, for a moved site, any of these holds: (a) the site disc is not entirely inside `build_area(env)`; (b) for some zone, the distance from the new site to the zone center is less than `1.5 * zone radius + site radius + c`, where `c` is the largest `radius` among this site's `nav_goals` plus one `robot_radius()`; (c) for some other site, the distance between the two sites is less than `site radius + other radius + robot_radius()` -- but an other site whose disc overlapped this one before the move (one designed inside the other) is SKIPPED, with no test at all, when it is the larger of the two (the final assembly's site contains most sites and is always skipped this way) or when both are moved by the SAME offset in the same list; (d) it would sit on a goal of another site that is not moved by the same offset: the distance from the new site to that goal is less than `site radius + that goal's radius`; (e) more goals are blocked afterwards than before. A site's own goals move with it by the same offset and no other goal moves, so (e) holds whenever the moved sites' own goals are free at the new place; that is NOT checked by `apply!`: ask `path_status` about each shifted goal of the moved sites first, and about no other goal. HOW TO SEARCH for a place: visit candidate offsets nearest-first from where the site stands, in steps proportional to the site's radius, inside `build_area`; test (a)-(d) first (plain distances), ask `path_status` only for a candidate that passed them, and STOP at the first candidate that passes everything -- that one is the choice. The smallest possible move is not required and nothing has to be proved: when no candidate inside `build_area` passes, there is no place. Returns an atomic change record.
"""
basis_set_site(aid, site) = BasisChange(:basis_set_site, (assembly = aid, site = Float64[site[1], site[2]]))

"rid 의 사슬 끝: rid 에 묶인 RobotGo 중 뒤에 같은 로봇의 노드가 없는 것(없으면 nothing)."
function _chain_end(env, rid)
    s = env.sched; G = get_graph(s)
    ends = [v for v in Graphs.vertices(G) if (n = get_node(s, v).node; n isa RobotGo && bound_to_agent(n, rid)) &&
            !any(w -> (m = get_node(s, w).node; m isa RobotGo || _team_node(m)), Graphs.outneighbors(G, v))]
    length(ends) == 1 ? only(ends) : nothing
end

_def_change!(:basis_assign; args = (:robot, :slot), writes = (:sched_edges, :sched_nodes, :sched_times), assigns = true,
    check = function (env, a)
        s = env.sched; G = get_graph(s)
        a.slot in Graphs.vertices(G) || return "unknown schedule vertex $(a.slot)"
        any(u -> is_assignment_edge(s, u, a.slot), Graphs.inneighbors(G, a.slot)) ||
            return "vertex $(a.slot) is not the destination of an assignment edge"
        a.slot in env.cache.closed_set && return "slot $(a.slot) has already been reached"
        _robot_exists(env, a.robot) || return "no robot $(_idstr(a.robot))"
        _chain_end(env, a.robot) === nothing && return "$(_idstr(a.robot)) has no schedule chain to extend"
        return nothing
    end,
    run! = function (env, a, j, ctx)             # 되돌리기는 apply! 의 스케줄 스냅샷이 맡는다(assigns = true)
        s = env.sched; G = get_graph(s); c = env.cache.closed_set
        old = _edge_owner_id(s, a.slot)
        q = [a.slot]; seen = Set{Int}()
        while !isempty(q)                            # 옛 주인의 사슬 꼬리를 미배정으로 — 신원은 아래 전파가 새 주인에게서 흘려 준다
            v = pop!(q); v in seen && continue; push!(seen, v)
            n = get_node(s, v).node
            n isa RobotGo && bound_to_agent(n, old) && !(v in c) && reset_slot_to_invalid!(env, v)
            for w in Graphs.outneighbors(G, v)
                m = get_node(s, w).node
                (_team_node(m) || (m isa RobotGo && bound_to_agent(m, old))) && push!(q, w)
            end
        end
        tail = _chain_end(env, a.robot)
        for u in collect(Graphs.inneighbors(G, a.slot))
            is_assignment_edge(s, u, a.slot) && Graphs.rem_edge!(G, u, a.slot)
        end
        Graphs.add_edge!(G, tail, a.slot)
        is_cyclic(s) && error("linking $(_idstr(a.robot))'s chain to slot $(a.slot) makes a cycle (the slot is already in its chain)")
        propagate_valid_ids!(s, env.scene_tree)
        _restamp_post_deposit!(env)
        process_schedule!(s)
    end)

let ms = CHANGE_SPECS[:move_site]
    _def_change!(:basis_set_site; args = (:assembly, :site), writes = ms.writes, assigns = ms.assigns,
                 check = ms.check, run! = ms.run!)
end

"원자 변경 종류 전부. 이 종류만으로 된 묶음은 MILP 재풀이 없이 확정된다(작업은 적힌 그대로 간다)."
const ATOMIC_KINDS = Set{Symbol}(vcat(collect(first.(ATOMIC_MUTATIONS)),
                                      [:basis_add_edge, :basis_remove_edge, :basis_assign, :basis_set_site]))

const ATOMIC_BASIS_NAMES = Symbol[
    :basis_read, :basis_put, :basis_delete, :basis_include, :basis_exclude,
    :basis_append, :basis_insert, :basis_remove_at, :basis_set_field,
    :basis_vertices, :basis_edges, :basis_node, :basis_predecessors, :basis_successors,
    :basis_closed, :basis_active, :basis_owner, :basis_assignment_edge,
    :basis_add_edge, :basis_remove_edge, :basis_assign, :basis_set_site,
]
