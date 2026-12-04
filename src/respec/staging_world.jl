# =============================================================================
#  staging_world.jl — 적치원의 세계 좌표와 최상위 조립체 (B1 spec §4.6, 2026-09-30)
#  env.staging_circles 는 조립체 **자기 좌표계**의 고유 형상 기록이다(상류 렌더가 그렇게 읽는다:
#  render_tools.jl = 현장 전역 위치 + 원 중심). 초기화 뒤 다시 쓰지 않는다. 세계 좌표는 여기서 계산한다.
# =============================================================================
export world_staging_disc, root_assembly

"조립체 `aid` 의 적치원(세계 좌표). 현장 = `start_config(AssemblyComplete(aid))` 의 전역 xy."
function world_staging_disc(env, aid::AbstractID)
    c = env.staging_circles[aid]
    ac = _assembly_complete_node(env, aid)
    ac === nothing && error("world_staging_disc: no AssemblyComplete node for $(aid)")
    t = global_transform(start_config(ac)).translation
    ctr = get_center(c)
    return LazySets.Ball2([Float64(t[1] + ctr[1]), Float64(t[2] + ctr[2])], Float64(get_radius(c)))
end

"최상위 조립체 id — 스케줄에서 ProjectComplete 로 들어가는 AssemblyComplete 의 조립체."
function root_assembly(env)
    g = get_graph(env.sched)
    for v in Graphs.vertices(g)
        get_node(env.sched, v).node isa ProjectComplete || continue
        for vp in Graphs.inneighbors(g, v)
            p = get_node(env.sched, vp).node
            p isa AssemblyComplete && return node_id(entity(p))
        end
    end
    error("root_assembly: no AssemblyComplete feeds ProjectComplete")
end
