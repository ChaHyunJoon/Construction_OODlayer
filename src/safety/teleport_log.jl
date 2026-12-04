# =============================================================================
#  teleport_log.jl — 세계가 몸체를 "한 스텝 안에" 옮긴 자리의 기록 (B1, 2026-09-30)
#
#  쓰는 곳 = 순간이동을 하는 코드 자신(아래 kind 목록). 읽는 곳 = 측정 탐침(tools/b1/b1_probe.jl).
#  기록은 push! 뿐이라 동역학을 바꾸지 않는다. 비우는 것은 읽는 쪽(take_world_teleports!)이다.
#  kind: :swap :capture :unwedge  — OOD 없는 판에도 있는 세계 순간이동(spec §7 허용 목록)
#        :zone_snap :tow :hot_swap :resync — B1 이 지우는 경로(지우기 전 측정용; 배달 로봇은 :hot_swap 에 잡힌다)
# =============================================================================
const WORLD_TELEPORT_LOG = Ref(Tuple{Symbol,Any}[])

"순간이동 한 건을 기록한다. `id` 는 옮겨진 씬 노드의 id."
record_world_teleport!(kind::Symbol, id) = (push!(WORLD_TELEPORT_LOG[], (kind, id)); nothing)

"지난 호출 이후의 기록을 꺼내고 비운다."
function take_world_teleports!()
    v = WORLD_TELEPORT_LOG[]
    WORLD_TELEPORT_LOG[] = Tuple{Symbol,Any}[]
    return v
end

# ---- 나르지 않은 이동 (B1 후속, 2026-09-30) ------------------------------------------------------
# 도구 호출 동안 시뮬 시계는 멈춰 있다(D-10). 그 사이 **물리 객체**의 자세가 바뀌었다면 로봇이 나른 것이
# 아니다 — 순간이동이다. 어떤 경로로 옮겼는지(광고 함수 · 별칭 · getfield)와 무관하게 결과로 잡는다.
# 원래 `tools/monitor/libarm.jl` 의 R2 게이트 C8 이었다(translate 20/20 잡음 · null 0/20).
# 물리 객체 = 부품 · 로봇 · 무언가를 태운 운반 유닛 · 무언가가 놓인 조립체. 빈 조립체·운반 유닛은
# 질량 없는 틀이라 뺀다. RVO 위치가 권위인 에이전트는 그것도 따로 잰다(씬만 바뀌면 다음 스텝에 되돌려진다).

"전역 변환을 캐시를 건드리지 않고 계산 — `TaskContract._pure_global` 과 같은 식."
_pose_global(t) = (p = get_parent(t); p === t ? local_transform(t) : _pose_global(p) ∘ local_transform(t))

"물리 객체의 위치 `(pos, kind)` — id → 좌표, id → 종류."
function physical_poses(env)
    pos, kind = Dict{String,Vector{Float64}}(), Dict{String,Symbol}()
    for n in get_nodes(env.scene_tree)
        k = matches_template(RobotNode, n) ? :robot : matches_template(TransportUnitNode, n) ? :tu :
            matches_template(ObjectNode, n) ? :part : matches_template(AssemblyNode, n) ? :assembly : nothing
        k === nothing && continue
        tn = get_transform_node(n)
        k in (:assembly, :tu) && isempty(get_children(tn)) && continue          # 질량 없는 틀
        id = string(node_id(n))
        pos[id] = Float64.(collect(_pose_global(tn).translation)); kind[id] = k
        k in (:robot, :tu) || continue
        try
            if use_rvo() && Graphs.has_vertex(rvo_global_id_map(), node_id(n))
                q = rvo_get_agent_position(n); pos["rvo:" * id] = Float64[q[1], q[2]]; kind["rvo:" * id] = k
            end
        catch
        end
    end
    return pos, kind
end

"`before → after` 에서 움직인 물리 객체: `(n, max, by_kind)`. `sanctioned`(객체 id 문자열)은 세지 않는다 — `apply!` 가 확정하며 놓은 것."
function uncarried_motion(before, after; tol = 1e-6, sanctioned = ())
    pb, kb = before
    pa, _ = after
    d = [(id, norm(pa[id] .- pb[id])) for id in keys(pb) if haskey(pa, id) && norm(pa[id] .- pb[id]) > tol &&
         !(replace(id, "rvo:" => "") in sanctioned)]
    by = Dict{String,Int}()
    for (id, _) in d
        k = string(kb[id], startswith(id, "rvo:") ? "_rvo" : "")
        by[k] = get(by, k, 0) + 1
    end
    return (n = length(d), max = (isempty(d) ? 0.0 : round(maximum(last, d); digits = 4)), by_kind = by)
end
