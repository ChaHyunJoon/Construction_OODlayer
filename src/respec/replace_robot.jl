# =============================================================================
# replace_robot.jl  --  ReplaceAgent enactment: spare 1:1 chain hand-off.
#
# OOD 1-1 (robot breakdown) recovery via a SPARE pool. When robot F breaks down,
# the nearest directional spare pool (ood_injection.jl) donates one IDLE robot S
# whose task chain is EMPTY. Instead of asking the MILP to redistribute F's work
# to the remaining robots (fault_robot_and_reassign! -- which carries the
# reassignment double-booking, docs/resume_fulloop_status_2026-06-24), we SPLICE
# F's remaining work thread onto S with NO solver call:
#
#   F (broken):  ...closed... -> fg(free,F) --asg--> slot1(F) -> Form -> Go -> Deposit -> free(F) -> slot2(F) ...
#   S (idle):    RobotStart(S) -> sg(free,S)
#
#   hand-off:    remove fg --asg--> slot1 ;  add sg --asg--> slot1 ;
#                re-stamp slot1.. (every non-closed RobotGo bound to F) F -> S ,
#                re-key every non-closed FormTransportUnit team F -> S .
#
# After the splice S has ONE thread (RobotStart(S) -> sg -> slot1 -> ...), F's
# thread dead-ends at fg (F is parked / becomes a static obstacle), and NO node is
# double-claimed -- the structural property that side-steps the double-booking.
# The assignment (which slots exist, their geometry) is UNCHANGED, so there is no
# MILP re-decision and therefore no geometry-miss orphan (the reassign failure
# mode). S physically drives from its pool into slot1's pickup; goals are absolute
# world configs, so the motion stack routes it there.
#
# Like ForbidZone/restage, this is NOT a MILP re-spec: it is graph surgery,
# dispatched specially in maybe_respecify! (`_is_robot_replace`), and finishes with
# reset_cache_resume! exactly like restage_assembly!.
# =============================================================================
#
# ─────────────────────────────────────────────────────────────────────────────
#  [한국어 설명] 이 파일이 하는 일 (처음 읽는 사람을 위한 안내)
# ─────────────────────────────────────────────────────────────────────────────
#  상황: 여러 로봇이 협력해 구조물을 조립하는 시뮬레이터에서, 로봇 하나(F)가
#        빌드 도중 고장 남 (OOD 1-1 = 학습분포 밖 상황 중 "로봇 고장" 유형).
#  기존 방식: MILP(정수최적화) 스케줄러를 다시 돌려 F 의 남은 일을 다른 로봇들에게
#             재분배 → 느리고, "이중배정(double-booking)" 버그를 일으킴.
#  이 파일의 방식: MILP 를 다시 부르지 않고, 예비(spare) 로봇 S 에게 F 의 "남은
#        작업 실(thread)"만 그래프 수술(graph surgery)로 갈아 끼운다(splice).
#        즉 스케줄 그래프의 엣지(edge)를 잘라내고 다시 이어 붙이는 방식.
#  이 파일의 프로젝트 내 역할: LLM/surrogate "re-spec(재명세)" 복구 레이어가
#        고장에 반응해 호출하는 "ReplaceAgent" 실행부(enactment). 위 영어 헤더가
#        splice 알고리즘의 정확한 그림(F 실 → S 로 인계)을 담고 있다.
#  두 가지 복구 경로가 있음:
#    (1) replace_robot!  : 스케줄 상에서 F 의 id 를 S 로 "재도장(re-stamp)"하는
#         원래 방식. 잔여 버그(전송 stall, 이중배정 등)의 근원.
#    (2) hot_swap_robot! : F 의 RobotID 를 "그대로 유지"하고 창고(depot)에서 몸체
#         (asset)만 갈아끼우는 정체성 보존(identity-preserving) 방식 = 더 견고한 길.
#         스케줄을 안 건드리므로 re-stamp 버그가 구조적으로 불가능.
#
#  [문법 참고] 비직관적인 Julia 문법 (처음 보는 사람용)
#   · f(x::T)         : x 가 타입 T 일 때만 쓰이는 메서드(다중 디스패치). 같은 이름
#                       함수를 타입만 바꿔 여러 개 정의 = "타입마다 다른 동작".
#   · ::AbstractID    : 인자 뒤 `::타입` = 그 인자의 타입 제한(타입 주석/annotation).
#   · :symbol (:foo)  : 콜론으로 시작하는 값 = Symbol(가벼운 문자열 같은 상수 라벨).
#                       상태 반환의 `status = :replaced` 등이 그 예.
#   · foo!            : `!` 로 끝나는 함수 = 인자를 직접(in-place) 수정한다는 관례.
#   · @info, @warn, @__MODULE__ : `@`로 시작 = 매크로(코드 실행 전에 코드를 변형).
#   · do ... end      : 함수에 "블록(익명함수)"을 넘기는 문법 (이 파일엔 드묾).
#   · Ref(x)          : 값 하나를 담는 가변 상자. `R[]` 로 읽고/쓴다(전역 가변상태용).
#   · try ... catch;  : 예외를 삼키는 안전장치. `catch; nothing end` = 실패하면 nothing.
#   · a && b          : 짧은 회로. `조건 && 실행` = 조건 참일 때만 실행(if 축약).
#   · scene tree edge : 씬 트리(scene tree)는 로봇·부품·운반유닛의 부모-자식 그래프.
#                       has_edge/add_edge!/rem_edge! = 그 간선(포함/부착 관계) 조작.
#   · 스케줄 그래프    : sched 는 "누가 무엇을 언제" 하는지의 유향그래프(DAG). 정점
#                       (vertex)=작업노드, 배정엣지(assignment edge)=로봇→작업 연결.
# ─────────────────────────────────────────────────────────────────────────────

"""
    _robot_go_nodes(sched, agent) -> Vector{Int}

Vertices of every `RobotGo` currently bound to `agent` (its id == agent). The
robot's whole presence in the schedule's free/slot nodes.
"""
# 스케줄에서 현재 로봇 agent 에 묶인 모든 RobotGo 정점을 모은다(자유노드 + 배정슬롯).
function _robot_go_nodes(sched, agent::AbstractID)
    out = Int[]
    for v in Graphs.vertices(sched)                            # 스케줄 그래프의 모든 정점 v 를 순회
        node = get_node_from_id(sched, get_vtx_id(sched, v))   # 정점 v -> 노드 id -> 실제 노드 객체
        # RobotGo(로봇 이동 작업)이면서 그 노드가 agent 에 묶여 있으면 결과에 추가
        node isa RobotGo && bound_to_agent(node, agent) && push!(out, v)
    end
    return out
end

"""
    _first_pending_assignment(env, faulted) -> Union{Tuple{Int,Int},Nothing}

F's frontier `(fg, slot1)`: the free->slot assignment edge where F enters its
re-solvable future. `fg` is a NON-closed `RobotGo` bound to F whose predecessor is
its `RobotStart` (t=0) or a frozen/closed node (mid-build), and whose outgoing
edge goes to another `RobotGo` (the assignment edge, is_assignment_edge). `nothing`
if F has no pending assignment (nothing left to hand off).
"""
# F 가 "재계획 가능한 미래"로 들어서는 frontier 자유노드 fg 와 그 첫 배정엣지 fg->slot1 을 찾는다.
function _first_pending_assignment(env, faulted::AbstractID)
    sched = env.sched
    for v in _robot_go_nodes(sched, faulted)
        v in env.cache.closed_set && continue                 # 이미 끝난 노드 제외
        node = get_node_from_id(sched, get_vtx_id(sched, v))
        is_frontier = false                                    # fg 는 과거(closed)/RobotStart 에서 emerge 해야 함
        for vp in Graphs.inneighbors(sched, v)
            pnode = get_node_from_id(sched, get_vtx_id(sched, vp))
            if pnode isa RobotStart || (get_vtx_id(sched, vp) in env.cache.closed_set)
                is_frontier = true; break
            end
        end
        is_frontier || continue
        for v2 in Graphs.outneighbors(sched, v)                # fg 의 나가는 엣지 중 배정엣지(RobotGo->RobotGo)
            is_assignment_edge(sched, v, v2) && return (v, v2)
        end
    end
    return nothing
end

"""
    _adopted_task_deposit(env, slot_v) -> Union{Int,Nothing}

Walk a slot `RobotGo` forward (slot -> FormTransportUnit -> TransportUnitGo ->
DepositCargo) to the `DepositCargo` vertex where its cargo is delivered — i.e. the
moment the carrying robot becomes free again. The serialization anchor for the
NEXT adopted task.
"""
# 어떤 slot(운반 시작 RobotGo)에서 시작해, 그 화물이 "내려놓아지는" DepositCargo 정점까지
# 따라가서 반환 — 그 지점이 곧 운반 로봇이 다시 "자유"로워지는 시점(직렬화의 기준점).
function _adopted_task_deposit(env, slot_v::Int)
    sched = env.sched
    # Follow the slot's OWN transport chain by EXACT node type at each hop:
    #   slot(RobotGo) -> FormTransportUnit -> TransportUnitGo -> DepositCargo.
    # A plain BFS over all out-edges wanders into shared downstream build structure
    # (FTU/TUGo branch), returning a deposit on a DIFFERENT task — which mis-serializes
    # the spare. This linear type-walk returns THIS slot's deposit only.
    # slot 자신의 운반 사슬만 "노드 타입"을 정확히 짚어가며 한 칸씩 전진:
    #   slot(RobotGo) → FormTransportUnit → TransportUnitGo → DepositCargo.
    # 그냥 BFS 로 모든 나가는 엣지를 훑으면 공유되는 하류 구조로 새어 나가 "다른 작업"의
    # deposit 을 잘못 반환함 → 이 타입-따라가기(type-walk)는 이 slot 의 deposit 만 정확히 반환.
    _succ_of_type(v, T) = begin                               # v 의 후속 중 타입이 T 인 첫 정점을 반환하는 헬퍼
        r = nothing
        for w in Graphs.outneighbors(sched, v)
            get_node_from_id(sched, get_vtx_id(sched, w)) isa T && (r = w; break)  # 타입 맞으면 잡고 중단
        end
        r
    end
    ftu = _succ_of_type(slot_v, FormTransportUnit); ftu === nothing && return nothing  # slot → 팀형성
    tug = _succ_of_type(ftu, TransportUnitGo);       tug === nothing && return nothing  # 팀형성 → 운반이동
    return _succ_of_type(tug, DepositCargo)                                             # 운반이동 → 내려놓기
end

# The serialization edges (dep_i -> slot_{i+1}) that _serialize_spare_frontiers! /
# _enforce_serial_frontiers! ADD to force a single spare to do adopted tasks one-at-a-time. Recorded so
# the endgame-wedge recovery can find and dissolve exactly those (a `dep_i` that never closes -- because
# its multi-robot team never syncs on the spare's shifted timeline -- gates `slot_{i+1}` and everything
# behind it forever: the documented cyclic cargo-dependency residual). Vertex indices are stable across
# reset_cache_resume! (no renumbering); cleared per build via clear_wedge_edges!.
# [한] WEDGE_EDGES: 하나의 spare 가 여러 작업을 "한 번에 하나씩"만 하도록 강제하려고 추가한
#      직렬화 엣지(dep_i → slot_{i+1}) 목록. 끝판(endgame) 교착 복구가 정확히 이 엣지들을
#      찾아 풀 수 있게 기록해 둠. Ref(...) = 전역 가변 상자, WEDGE_EDGES[] 로 내용에 접근.
const WEDGE_EDGES = Ref(Vector{Tuple{Int,Int}}())
# Gates the endgame recovery has DISSOLVED — the per-step `_enforce_serial_frontiers!` must NOT
# re-add these (it would instantly re-wedge the slot the recovery just freed).
# [한] DISSOLVED_GATES: 복구가 "이미 풀어준" 게이트 집합. 매 스텝 도는 직렬화 함수가 이걸
#      다시 추가하면 방금 푼 slot 이 즉시 재교착되므로, 재추가 금지 목록으로 사용.
const DISSOLVED_GATES = Ref(Set{Tuple{Int,Int}}())
# [한] 위 두 전역 상태를 한꺼번에 비우는 함수(빌드 시작마다 호출). 반환값 없음(nothing).
clear_wedge_edges!() = (empty!(WEDGE_EDGES[]); empty!(DISSOLVED_GATES[]); nothing)

"""
    _enforce_serial_frontiers!(env) -> Int

DYNAMIC serialization (proposal E1). The replace-time `_serialize_spare_frontiers!`
chains a spare's adopted transport tasks ONCE, but some become concurrently-active only
LATER during resume (a gating feeder closes mid-run), so a single spare can still end up
DRIVEN toward two `FormTransportUnit` slots at once — it can only be in one place, so the
other team's co-carrier waits forever (the multi-team hand-off stall).

This runs EVERY resume step and re-imposes "one active transport task per robot": for any
robot with >1 active `RobotGo` whose successor is a `FormTransportUnit`, keep the
earliest-`t0` slot active and chain each later slot behind the earlier task's
`DepositCargo` (the point the robot becomes free), then rebuild the cache so the deferred
slots deactivate. Idempotent (cycle-guarded, skips existing edges) so once serialized it
is a cheap no-op. In a NOMINAL build the MILP already serializes every robot, so no robot
has >1 active transport frontier and this never fires — it only repairs the post-hand-off
spare. Returns the number of precedence edges added this call.
"""
# 매 resume 스텝마다 도는 "동적 직렬화": 어떤 로봇이 운반 slot 을 동시에 2개 이상 활성화하고 있으면,
# 가장 이른 t0 하나만 두고 나머지는 앞 작업의 DepositCargo 뒤로 미뤄(엣지 추가) "로봇당 활성 운반작업 1개"를 유지.
# 정상 빌드에선 MILP 가 이미 직렬화해 두므로 전혀 발동 안 함(교체된 spare 만 손봄). 이번에 추가한 엣지 수 반환.
function _enforce_serial_frontiers!(env)
    sched = env.sched; G = get_graph(sched)
    byrobot = Dict{AbstractID,Vector{Int}}()                 # 로봇 id -> 그 로봇의 활성 운반 slot 목록
    for v in env.cache.active_set                            # 현재 "활성(active)" 정점들만 훑음
        n = get_node_from_id(sched, get_vtx_id(sched, v))
        n isa RobotGo || continue
        outs = Graphs.outneighbors(sched, v); isempty(outs) && continue
        get_node_from_id(sched, get_vtx_id(sched, outs[1])) isa FormTransportUnit || continue  # 운반 slot 만
        rid = try entity(n).id catch; nothing end            # 이 RobotGo 를 든 로봇 id
        rid === nothing && continue
        push!(get!(byrobot, rid, Int[]), v)                  # 로봇별로 slot 을 모음(get! = 없으면 빈 배열 생성)
    end
    changed = 0
    for (_, slots) in byrobot
        length(slots) <= 1 && continue                       # no concurrent transport frontier (동시 작업 없음)
        sort!(slots, by = v -> Float64(get_t0(sched, v)))    # earliest .. latest (t0 이른→늦은 순)
        for i in 1:(length(slots) - 1)
            dep = _adopted_task_deposit(env, slots[i])       # task i frees the robot here (여기서 로봇이 자유로워짐)
            nxt = slots[i + 1]
            dep === nothing && continue
            (dep == nxt || Graphs.has_edge(G, dep, nxt)) && continue  # 이미 이어졌으면 통과
            Graphs.has_path(G, nxt, dep) && continue         # cycle guard (already ordered) (순환 방지)
            (dep, nxt) in DISSOLVED_GATES[] && continue      # never re-add a gate the recovery dissolved (푼 게이트 재추가 금지)
            add_edge!(sched, get_node(sched, dep), get_node(sched, nxt))  # dep → nxt 직렬화 엣지 추가
            push!(WEDGE_EDGES[], (dep, nxt))                 # record for endgame-wedge recovery
            changed += 1
        end
    end
    changed > 0 && reset_cache_resume!(env.cache, sched)      # deferred slots deactivate (미룬 slot 들 비활성화)
    return changed
end

"로봇 `mid` 가 씬 그래프에서 `tu` 가 아닌 운반 유닛에 붙어 있는가(다른 팀으로 나르는 중)."
function _carrying_elsewhere(st, mid, tu)
    has_vertex(st, mid) || return false
    return any(Graphs.inneighbors(st, get_vtx(st, mid))) do u
        p = get_node(st, u)
        p isa TransportUnitNode && node_id(p) != node_id(tu)
    end
end

"""
    reform_stuck_teams!(env; min_ready=1) -> Int

CLOSED-LOOP TEAM RE-FORMATION (the robust deadlock fix the LLM can trigger). A
`FormTransportUnit` needs ALL its team robots in position SIMULTANEOUSLY
(route_planning.jl:480-488). After a single-spare hand-off the spare arrives on a
different timeline, so a team can wedge: most members reach their slots and WAIT,
their bodies blocking the path of the last straggler, which then can never arrive →
the team never forms → the build stalls (the multi-robot frontier).

This RE-ESTABLISHES every mostly-formed but wedged team by snapping its straggler
members directly into their prescribed carrying slots
(`global_transform(tu) ∘ child_transform(tu, mid)`) — scene body AND RVO agent — so
the next `is_goal` check sees the whole team in position and the unit forms. It is
the orchestrator's deliberate intervention to clear a physical deadlock (an
alternative to nudging RVO priorities, which is only marginal). Only teams with
`>= min_ready` members already captured are reformed (so it never force-assembles a
team that has not even started gathering). Returns the number of robots repositioned.

Intended to fire on a STALL (no progress for K steps), exactly when the wedge is
real — see the `ReformTeam` dispatch / the resume-loop trigger.
"""
# 교착된 운반팀을 "다시 형성"시키는 폐루프(closed-loop) 복구: 팀원 로봇들을 정해진 운반 자리
# (global_transform(tu) ∘ child_transform)로 씬 몸체+RVO 를 직접 순간이동(snap)시켜 팀이 곧바로
# 형성되게 함. min_ready 이상 모인 팀만 대상, snap_all=true 면 모든 팀원을 강제로 붙임. 옮긴 로봇 수 반환.
function reform_stuck_teams!(env; min_ready::Int = 1, snap_all::Bool = false)
    sched = env.sched; st = env.scene_tree
    n_moved = 0
    seen = Set{AbstractID}()                                  # 운반유닛당 한 번만 처리하려는 방문표시
    # 2026-10-03: 로봇 → 그 로봇의 활성 RobotGo 가 향하는 운반유닛. 아래에서 "지금 다른 팀으로 가는 중인 팀원" 을 가른다.
    heading = Dict{AbstractID,AbstractID}()
    for v in collect(env.cache.active_set)
        n = get_node_from_id(sched, get_vtx_id(sched, v))
        n isa RobotGo || continue
        f = _form_unit_after(sched, v)
        f === nothing || (heading[node_id(entity(n))] = node_id(entity(f)))
    end
    for v in collect(env.cache.active_set)
        n = get_node_from_id(sched, get_vtx_id(sched, v))
        n isa RobotGo || continue
        # 후행 하나만 보면 안 된다 — 활성 RobotGo 의 후행이 또 RobotGo 이고 그 다음이 팀 형성인
        # 경우가 실제로 있다(루트 엔드게임). _form_unit_after 가 그 체인을 걸어간다(verifier.jl).
        nxt = _form_unit_after(sched, v)
        nxt === nothing && continue
        tu = entity(nxt)                         # 이 slot 이 형성하려는 운반유닛(TransportUnit)
        node_id(tu) in seen && continue          # one pass per transport unit
        push!(seen, node_id(tu))
        team = try robot_team(tu) catch; nothing end
        team === nothing && continue
        # B1 V4(2026-09-30): 고장 로봇은 그 자리에 남는다 — 고장 팀원이 있는 팀은 스냅하지 않는다.
        any(mid -> mid in FAULTED_ROBOTS[], keys(team)) && continue
        # 2026-10-03: 다른 운반 유닛에 붙어 있는(= 지금 나르는 중인) 팀원이 있는 팀은 스냅하지 않는다 —
        # 포획하면 그 운반이 대형을 잃고, 이 팀은 그 운반의 종료를 기다려 대기 순환이 된다(X-wing zone 5·13·28).
        any(mid -> _carrying_elsewhere(st, mid, tu), keys(team)) && continue
        # 2026-10-03: 활성 이동 노드가 다른 팀을 향하는 팀원도 마찬가지다 — 포획하면 RVO 에서 빠져 그 이동 노드가
        # 영영 안 닫히고, 이 팀의 자기 슬롯은 그 노드 뒤에 있어 순환이 된다(X-wing zone 13: Bot16 v484 → 팀 259).
        any(mid -> get(heading, mid, node_id(tu)) != node_id(tu), keys(team)) && continue
        ready = 0; stragglers = AbstractID[]; members = AbstractID[]  # 도착한 수 / 낙오자 / 전체 팀원
        for (mid, _) in team
            rn = try get_node(st, mid) catch; nothing end
            rn === nothing && continue
            push!(members, mid)
            # 잡히는 거리(capture distance) 안에 있으면 ready, 아니면 낙오자(straggler)로 분류
            (is_within_capture_distance(tu, rn) ? (ready += 1) : push!(stragglers, mid))
        end
        # A team is WEDGED if it is mostly-formed (>= min_ready members already in place) but still
        # has members out of position. Snapping ONLY the stragglers left the already-"ready"
        # members free to DRIFT off their slots (RVO repulsion from cargo/neighbours) before the
        # all-at-once capture check could fire, so the unit never locked and everyone wandered
        # near the cargo until the next reform — the "robot circles for a while" symptom, in
        # windows aligned with the reform interval. FIX: snap EVERY member to its exact carrying
        # slot AND capture the unit immediately (add the scene-tree parent edges), so the formation
        # LOCKS and cannot drift back apart.
        # 교착 판정: snap_all 이면 팀원이 있기만 하면, 아니면 (min_ready 이상 모였고 낙오자가 남았을 때)
        wedged = snap_all ? !isempty(members) : (ready >= min_ready && !isempty(stragglers))
        wedged || continue
        for mid in members                                              # snap ALL members — decisive (모든 팀원을 붙임)
            rn = get_node(st, mid)
            has_component(tu, mid) || continue
            desired = global_transform(tu) ∘ child_transform(tu, mid)   # this member's carrying slot (이 팀원이 짐을 드는 정확한 자리, ∘=변환 합성)
            set_desired_global_transform!(rn, desired)                  # snap the scene body in (씬 몸체를 그 자리로 순간이동)
            record_world_teleport!(:unwedge, mid)
            if use_rvo() && has_vertex(rvo_global_id_map(), mid)
                try rvo_set_agent_position!(rn, project_to_2d(desired.translation)) catch end  # and the RVO agent (RVO 에이전트도 함께)
            end
            n_moved += 1
        end
        try capture_robots!(tu, st) catch end                           # LOCK the formation now (지금 바로 팀 형성을 확정=씬트리 부모엣지 부착)
    end
    # Register any just-completed transport unit(s) in the RVO map. Snapping the
    # stragglers into their carrying slots makes the unit is_in_formation, but the
    # callers (the respec dispatch in replan.jl AND the step_to harness in
    # tools/spare_replace_test.jl) drive the schedule via reset_cache_resume! /
    # step_environment! WITHOUT the nominal update_planning_cache!->update_rvo_sim!
    # refresh (route_planning.jl:420). Without this the new TransportUnit agent is
    # absent from rvo_global_id_map(), so its TransportUnitGo either crashes
    # (rvo_get_agent_idx -> BoundsError[-1]) or is skipped forever by the
    # step_environment! guard and the reformed team never drives to goal. Doing it
    # here keeps every caller correct. update_rvo_sim! rebuilds only when
    # rvo_sim_needs_update is true, so it is inert when nothing newly formed.
    n_moved > 0 && update_rvo_sim!(env)                       # 새로 형성된 유닛을 RVO 맵에 등록(안 하면 이후 크래시/무시)
    return n_moved
end

# --- graduated self-healing recovery ----------------------------------------
# Enumerate every transport team that is CURRENTLY forming (an active RobotGo
# feeding a FormTransportUnit), with its ready/missing counts and gather point.
# Read-only; mirrors verify_reform / diagnose_transport_stall traversal.
# [한] 지금 "형성 중"인 모든 운반팀을 (준비/부족 인원 수, 모이는 지점 gather 와 함께) 열거. 읽기 전용(그래프 미변경).
function _forming_teams(env)
    sched = env.sched; st = env.scene_tree
    out = NamedTuple[]
    seen = Set{AbstractID}()
    for v in collect(env.cache.active_set)
        n = get_node_from_id(sched, get_vtx_id(sched, v))
        n isa RobotGo || continue
        # 후행 하나만 보면 팀을 놓친다(활성 RobotGo → RobotGo → FormTransportUnit 인 루트 엔드게임).
        # 이 함수는 recover_stalled_teams! 사다리 전체의 관문이라, 여기서 놓치면 :no_team 이 되어
        # 복구가 한 단도 시도되지 않는다(실측: diagnose 는 "1 forming team" 인데 사다리는 :no_team).
        nxt = _form_unit_after(sched, v)
        nxt === nothing && continue
        tu = entity(nxt)
        node_id(tu) in seen && continue
        push!(seen, node_id(tu))
        team = try robot_team(tu) catch; nothing end
        team === nothing && continue
        ready = 0; missing = 0
        for (mid, _) in team
            rn = try get_node(st, mid) catch; nothing end
            rn === nothing && continue
            is_within_capture_distance(tu, rn) ? (ready += 1) : (missing += 1)
        end
        gather = Vector{Float64}(global_transform(tu).translation[1:2])
        push!(out, (tu = tu, ready = ready, missing = missing, gather = gather))
    end
    return out
end

# Is 2D point `p` inside (within `margin` of) ANY active restriction zone?
# [한] 2D 점 p 가 활성화된 no-go(제한) zone 중 하나라도 (margin 여유 포함) 안쪽이면 true. 안전 배치 판정에 사용.
function _point_in_any_zone(p; margin::Float64 = 0.0)
    for (_, z) in RESTRICTION_ZONES[]                          # 등록된 모든 제한 zone 순회
        # 점과 zone 중심 사이 거리가 (반지름 + margin) 보다 작으면 zone 안 → true
        norm(Vector{Float64}(p) .- Vector{Float64}(get_center(z)[1:2])) < get_radius(z) + margin && return true
    end
    return false
end

"""
    recover_stalled_teams!(env; verbose=true) -> NamedTuple

GRADUATED, SAFETY-GATED self-healing for a sustained transport-formation stall
(the action behind a declined `ReformTeam`). The blind no-progress OOD only tells
us the build is stuck; this classifies WHY and takes the matching SAFE action,
escalating only as far as needed. Status returned:

- `:snapped`      — a mostly-formed team's stragglers were snapped in (cheapest).
- `:force_snapped`— a zone-clear wedge (all-ready-but-unformed, or physically stuck
                    all-missing) was force-established by exact-slot snapping.
- `:no_team`      — nothing is forming: the stall is a frontier gap elsewhere, not a
                    team wedge (caller keeps the honest no-op).
- `:stuck`        — teams exist but none was safely actionable this pass.

Only ever runs on the reform path (a real sustained stall), so nominal runs are
untouched. Each escalation logs what it did, so the recovery is verifiable.
"""
# 전송 형성이 오래 멈췄을 때의 "단계적·안전장치 있는(safety-gated)" 자가치유 사령탑. 왜 멈췄는지
# 분류해 필요한 만큼만 점점 강하게 대응: snap → (no-go zone이면)restage → force-snap → 스케줄 교착 해소.
# 반환 status(:snapped/:restaged/:force_snapped/:unwedged/:no_team/:stuck 등)로 무엇을 했는지 알림.
function recover_stalled_teams!(env; verbose::Bool = true)
    # 1) cheapest: mostly-formed stragglers (the original, unchanged primitive).
    # 1) 가장 값싼 대응: 거의 형성된 팀의 낙오자만 붙이기.
    n = reform_stuck_teams!(env; min_ready = 1)
    if n > 0
        verbose && @info "[RESPEC] recover: snapped $n straggler(s) of mostly-formed team(s)."
        return (status = :snapped, moved = n)
    end
    teams = _forming_teams(env)                              # 지금 형성 중인 팀 목록
    if isempty(teams)                                        # 형성 중인 팀이 아예 없음 = 다른 종류의 교착
        # NOTHING is forming. That is exactly the signature of the stuck-carrier wedge: every team is
        # waiting on one formed TransportUnitGo whose DepositCargo never closes, so no team can even
        # begin to form. Returning :no_team here (as the old code did) skipped the only recovery that
        # addresses it — the carrier rescue below was unreachable on this path.
        carrier = try force_advance_stuck_carrier!(env; verbose = verbose) catch e
            @warn "[RESPEC] force_advance_stuck_carrier! failed" exception = e
            (status = :error, moved = 0)
        end
        carrier.status in (:carrier_closed, :carrier_advanced) &&
            return (status = carrier.status, moved = carrier.moved)
        return (status = :no_team, moved = 0)
    end

    # (B1 2026-09-30: 예전의 2) zone 단 — 집결지가 구역 안이면 restage/translate — 은 지웠다. 구역이 막아도 다음 단으로 간다.)

    # 2b) REPEATED force-snapping means snapping is not the answer. Evidence (WEDGE_DEBUG dump, after a
    #     mid-build Replace): the team's robots are ALL in their exact carrying slots ("2 ready / 0
    #     missing") yet the FormTransportUnit stays OPEN, because one member's own earlier RobotGo is
    #     still OPEN — the Replace splice left that robot owing two chains that wait on each other. No
    #     amount of snapping can fix a SCHEDULE dependency, so the old code force-snapped the same team
    #     every reform interval (75x observed) and reported :force_snapped = success, which meant
    #     `resolve_schedule_wedge!` — the one recovery that CAN dissolve it — was never reached (it only
    #     ran on :no_team/:stuck). Escalate to it once snapping has visibly failed to make progress.
    # 2b) 같은 팀을 여러 번 force-snap 했는데도 진전이 없으면, 문제는 배치가 아니라 "스케줄 의존성" 교착.
    #     그럴 땐 스냅을 멈추고 스케줄 교착 해소로 격상(escalate)한다.
    if SNAP_COUNT[] >= SNAP_ESCALATE_AT
        wedge = try resolve_schedule_wedge!(env) catch e
            @warn "[RESPEC] resolve_schedule_wedge! failed" exception = e
            (status = :no_wedge,)
        end
        if wedge.status == :unwedged
            SNAP_COUNT[] = 0
            verbose && @info "[RESPEC] recover: $(SNAP_ESCALATE_AT) fruitless force-snaps -> dissolved the " *
                             "SCHEDULE wedge instead (the team was in place; its slot node was blocked)."
            return (status = :unwedged, moved = 0)
        end
        # No recorded serialization gate is the blocker. The measured cause is a FORMED carrier stuck
        # en route whose DepositCargo therefore never closes (see force_advance_stuck_carrier!).
        carrier = try force_advance_stuck_carrier!(env; verbose = verbose) catch e
            @warn "[RESPEC] force_advance_stuck_carrier! failed" exception = e
            (status = :error, moved = 0)
        end
        if carrier.status == :carrier_closed
            SNAP_COUNT[] = 0                 # a schedule node actually advanced -> genuine progress
            return (status = :carrier_closed, moved = carrier.moved)
        elseif carrier.status == :carrier_advanced
            # teleported but the close did not take (spatial/schedule block): do NOT reset the
            # escalation counter, so we keep climbing and the diag/decongest path is reached.
            return (status = :carrier_advanced, moved = carrier.moved)
        end
        verbose && SNAP_COUNT[] == SNAP_ESCALATE_AT &&
            @info "[RESPEC] carrier rescue not applied (status=$(carrier.status); " *
                  "CARRIER_RESCUE=$(get(ENV, "CARRIER_RESCUE", "0")))."
    end

    # 3) zone-clear wedge (all-ready-but-unformed, or physically stuck all-missing):
    #    last-resort force-establishment by exact-slot snapping. Legal region, so safe.
    # 3) zone 밖의 교착(다 모였는데 형성 안 됨/물리적으로 낀 경우): 최후 수단으로 모든 팀원을 정확한 자리에 강제 snap.
    n2 = reform_stuck_teams!(env; min_ready = 0, snap_all = true)
    if n2 > 0
        verbose && @info "[RESPEC] recover: force-snapped $n2 member(s) into exact carrying slots (zone-clear wedge)."
        SNAP_COUNT[] += 1
        # LIVELOCK signature: the same team is snapped into its exact carrying slots over and over
        # (observed after a mid-build Replace: 75 force-snaps, then the no-progress cap). Snapping
        # cannot be the problem — the robots ARE placed. Something upstream keeps the FormTransportUnit
        # from activating, so the RobotGo never reaches its goal, the robots idle in the slots, RVO and
        # dispersion push them back out, and the cycle repeats. Dump what the FTU is waiting for.
        if get(ENV, "WEDGE_DEBUG", "0") == "1" && SNAP_COUNT[] in (3, 10, 30)
            try _dump_forming_team_blockers(env) catch e; @warn "[WEDGE-DBG] dump failed" exception=e end
        end
        return (status = :force_snapped, moved = n2)
    end
    # :stuck — teams exist but none could be snapped (e.g. reform keeps declining with mostly_formed=0).
    # Last safety net: try the carrier rescue here too, so a stuck formed carrier is caught even when the
    # escalation counter never advanced (no snaps happened to count).
    carrier = try force_advance_stuck_carrier!(env; verbose = verbose) catch; (status = :error, moved = 0) end
    carrier.status == :carrier_closed && (SNAP_COUNT[] = 0)
    carrier.status in (:carrier_closed, :carrier_advanced) &&
        return (status = carrier.status, moved = carrier.moved)
    return (status = :stuck, moved = 0)
end

"How many fruitless force-snaps of the same stalled team before we stop snapping and go after the
SCHEDULE dependency that is actually holding the FormTransportUnit open (see `recover_stalled_teams!`)."
# [한] 같은 팀을 몇 번이나 헛되이 force-snap 하면 "스냅 문제 아님"으로 보고 스케줄 교착 해소로 넘어갈지의 임계값.
const SNAP_ESCALATE_AT = Ref(3)[]
# [한] 지금까지 force-snap 을 반복한 횟수(전역 카운터). Ref(0) = 정수 하나를 담은 가변 상자.
const SNAP_COUNT = Ref(0)
"Reset the force-snap escalation counter (call when a run starts)."
# [한] force-snap 카운터를 0 으로 리셋(빌드/런 시작마다 호출).
reset_snap_count!() = (SNAP_COUNT[] = 0; nothing)

"""
    force_advance_stuck_carrier!(env; verbose=true) -> NamedTuple

Last-resort recovery for the mid-build-Replace completion failure, diagnosed 2026-07-14 with
`WEDGE_DEBUG`. The evidence, at the moment the build freezes:

    DepositCargo v38 (TransportUnit 12)   OPEN
       <- TransportUnitGo v39             ACTIVE      # a FORMED unit, en route, that never arrives
    FTU v84  OPEN  (2 ready / 0 missing)  <- RobotGo(R10) <- DepositCargo v38
    FTU v109 OPEN  (2 ready / 0 missing)  <- AssemblyComplete <- CloseBuildStep <- LiftIntoPlace <- v38

Every waiting team traces back to ONE carrier that never reaches its deposit. And it is a vicious
cycle: `reform_stuck_teams!` snaps the waiting teams into their exact carrying slots, where they sit
motionless — becoming static obstacles in the carrier's path — so the carrier never arrives, so the
deposit never closes, so the teams never activate, so reform snaps them again (75x observed, then the
no-progress cap). Force-snapping only ever touches *forming* teams, so it can never help this unit.

This advances the stuck carrier (with its cargo and captured robots) to its deposit goal, which closes
`DepositCargo` and releases the whole downstream chain.

DEFAULT OFF (`CARRIER_RESCUE=1` to enable). It changes the twin's dynamics, so every oracle label
measured without it (e.g. Replace = 172 closed on a mid-build fault) would have to be regenerated
before the surrogate could be trained against a rescued world. Turn it on only together with a full
dataset regeneration.
"""
# Distance-to-goal of each carrier the last time we looked (to tell "stuck" from merely "slow").
# [한] 각 운반체(carrier)가 직전 점검 때 목표까지 남긴 거리. "진짜 낀 것"과 "그냥 느린 것"을 구분하려고 기록.
const CARRIER_LAST_D = Dict{Any,Float64}()
# [한] 위 진행상황 기록을 비움(런 시작마다 호출).
clear_carrier_progress!() = (empty!(CARRIER_LAST_D); nothing)

"""
    _carrier_goal_diag(env, node) -> String

Explain WHY `is_goal(node::TransportUnitGo)` is false for a stuck carrier, replicating the exact
conditions of `route_planning.jl::is_goal` (position reached, next node's predecessors all
active/closed, next FormTransportUnit's robots all in place). Read-only; used only under WEDGE_DEBUG
to decide gate ①: a spatial block (`within_goal=false`) needs decongestion, a schedule block
(`next_OPEN_preds=[...]`) needs a frontier/reassign lever.
"""
# 낀 carrier 의 is_goal(TransportUnitGo)가 왜 false 인지 사람이 읽을 문자열로 설명(위치 도달?/다음 노드
# 선행자들이 다 준비됐나?/다음 팀 로봇이 다 모였나?). 읽기 전용, WEDGE_DEBUG 진단용.
function _carrier_goal_diag(env, node)
    sched, scene_tree, cache = env.sched, env.scene_tree, env.cache
    parts = String[]
    try
        within = is_within_capture_distance(global_transform(entity(node)), global_transform(goal_config(node)))
        push!(parts, "within_goal=$within")
        if is_terminal_node(sched, node)
            push!(parts, "TERMINAL→is_goal=false"); return join(parts, "  ")
        end
        nxt_v = outneighbors(sched, node)[1]
        nxt   = get_node_from_id(sched, get_vtx_id(sched, nxt_v))
        push!(parts, "next=v$nxt_v:$(nameof(typeof(nxt)))")
        _nm(u) = "v$u:$(nameof(typeof(get_node_from_id(sched, get_vtx_id(sched, u)))))"
        opens = Int[]
        for u in inneighbors(sched, get_node(sched, nxt_v))
            (u in cache.active_set || u in cache.closed_set) && continue
            push!(opens, u)
        end
        if isempty(opens)
            push!(parts, "next_preds=ALL_OK")
        else
            push!(parts, "next_OPEN_preds=[$(join(_nm.(opens), ", "))]")
            # Climb the OPEN ancestor chain to the frontier: is it waiting on ACTIVE nodes (progressing,
            # just needs time / a nudge) or is it a pure OPEN loop among the reformed bots (deadlock that
            # needs reassignment)? This distinguishes a schedule-ordering wait from a genuine cycle wedge.
            seen = Set{Int}(opens); frontier = copy(opens); active_leaves = String[]; cyc = false; depth = 0
            while depth < 14 && !isempty(frontier)
                depth += 1; nxts = Int[]
                for f in frontier, q in inneighbors(sched, get_node(sched, f))
                    if q in cache.active_set
                        push!(active_leaves, _nm(q))
                    elseif q in cache.closed_set
                        # closed predecessor is satisfied — ignore
                    elseif q in seen
                        cyc = true
                    else
                        push!(seen, q); push!(nxts, q)
                    end
                end
                frontier = nxts
            end
            push!(parts, "waits_on_ACTIVE=[$(join(unique(active_leaves), ", "))]" * (cyc ? "  OPEN-CYCLE!" : ""))
        end
        if matches_template(FormTransportUnit, get_node(sched, nxt_v))
            tu = entity(nxt)
            miss = [string(id) for (id, _) in robot_team(tu)
                    if !is_within_capture_distance(tu, get_node(scene_tree, id))]
            push!(parts, isempty(miss) ? "nextFTU_robots=ALL_IN" : "nextFTU_missing=[$(join(miss, ", "))]")
        end
    catch e
        push!(parts, "diag_error=$(e)")
    end
    return join(parts, "  ")
end

# 최후 수단: 목표 근처까지 갔는데 끼어버린 운반체(형성된 유닛)를 그 deposit 목표로 강제 순간이동시켜
# DepositCargo 를 닫고 하류 사슬 전체를 풀어줌. 기본 OFF(CARRIER_RESCUE=1 로만 켬 — twin 동역학을 바꾸므로).
function force_advance_stuck_carrier!(env; verbose::Bool = true, tol::Float64 = 0.05)
    get(ENV, "CARRIER_RESCUE", "0") == "1" || return (status = :disabled, moved = 0)  # 환경변수로 켜야만 동작
    sched = env.sched; st = env.scene_tree; cache = env.cache
    dbg = get(ENV, "WEDGE_DEBUG", "0") == "1"
    # CARRIER_DIAG — "순간이동시켰는데 안 닫혔다"의 **이유 한 줄만** 보고 싶을 때(2026-08-05).
    #
    # 왜 WEDGE_DEBUG 로는 안 되는가: 그 플래그는 render_demo.jl 에서 로그 레벨 전체를 Info 로 내린다.
    # 그러면 LDraw 파싱의 "incorporating geometry ..." 수만 줄까지 다 찍혀 런이 비현실적으로 느려진다
    # (실측: 그 이유로 진단 런을 중단했다). 여기서 필요한 것은 실패 지점의 딱 한 줄이므로,
    # 별도 플래그로 켜고 **@warn 으로** 낸다 — 데모 기본 로그 레벨(Warn)을 그대로 통과한다.
    cdiag = dbg || get(ENV, "CARRIER_DIAG", "0") == "1"
    teleported = Tuple{Int,Any,Float64}[]   # (vtx, unit, dist) of every carrier we snap to its goal (순간이동시킨 목록)
    for v in collect(cache.active_set)
        node = get_node_from_id(sched, get_vtx_id(sched, v))
        node isa TransportUnitGo || continue  # 운반 이동 노드만
        tu   = entity(node)
        # B1 V4(2026-09-30): 고장 팀원을 실은 운반체는 순간이동시키지 않는다(고장 로봇은 그 자리에 남는다).
        any(mid -> mid in FAULTED_ROBOTS[], keys(something(try robot_team(tu) catch; nothing end, Dict()))) && continue
        goal = global_transform(goal_config(node))   # 목표 자세
        cur  = global_transform(tu)                  # 현재 자세
        d = norm(Vector{Float64}(cur.translation[1:2]) .- Vector{Float64}(goal.translation[1:2]))  # 목표까지 거리
        d <= 1e-3 && continue                         # 이미 도착했으면 건너뜀
        # Only rescue a carrier that is genuinely STUCK, never one that is merely slow: it must have
        # failed to get closer to its goal since the previous reform cycle. Teleporting a moving unit
        # would change the twin's dynamics for healthy runs too, and these labels train the surrogate.
        prev = get(CARRIER_LAST_D, node_id(tu), Inf)     # 직전 점검 때 남았던 거리
        CARRIER_LAST_D[node_id(tu)] = d
        (isfinite(prev) && prev - d > tol) && continue      # still closing the distance -> leave it alone (아직 가까워지는 중이면 그냥 둠)
        set_desired_global_transform!(tu, goal)          # unit + captured cargo/robots move together (유닛+화물+로봇이 함께 이동)
        record_world_teleport!(:unwedge, node_id(tu))
        if use_rvo()
            try
                has_vertex(rvo_global_id_map(), node_id(tu)) || update_rvo_sim!(env)  # RVO 맵에 없으면 먼저 등록
                if has_vertex(rvo_global_id_map(), node_id(tu))
                    rvo_set_agent_position!(tu, project_to_2d(goal.translation))
                    rvo_set_agent_max_speed!(tu, 0.0)     # PIN: RVO must not push it back out before the close (닫히기 전 밀려나지 않게 속도 0 고정)
                end
            catch e; dbg && @warn "[carrier-rescue] rvo pin failed" exception = e end
            for (mid, _) in (try robot_team(tu) catch; () end)
                rn = try get_node(st, mid) catch; nothing end
                rn === nothing && continue
                try
                    has_vertex(rvo_global_id_map(), mid) &&
                        rvo_set_agent_position!(rn, project_to_2d(global_transform(rn).translation))
                catch end
            end
        end
        push!(teleported, (v, tu, d))
    end

    if isempty(teleported)
        # Nothing to advance. Say WHY — otherwise "carrier rescue" logs many times with no effect and
        # looks like a no-op. Count the active TransportUnitGos and how far each is from goal.
        if dbg
            cs = Tuple{Any,Float64}[]
            for v in collect(cache.active_set)
                n = get_node_from_id(sched, get_vtx_id(sched, v)); n isa TransportUnitGo || continue
                dd = try norm(Vector{Float64}(global_transform(entity(n)).translation[1:2]) .-
                              Vector{Float64}(global_transform(goal_config(n)).translation[1:2])) catch; NaN end
                push!(cs, (node_id(entity(n)), dd))
            end
            @info "[RESPEC][carrier-dbg] active TransportUnitGo count=$(length(cs)); dists=$(cs)"
        end
        return (status = :no_carrier, moved = 0)
    end

    # FORCE-CLOSE now, while the units are still pinned at their goals: run the SAME nominal cache
    # update the main loop runs (update_planning_cache!(env, 0.0)), but HERE — before RVO integrates
    # again — so is_goal sees each unit AT its goal and closes the TransportUnitGo, activating its
    # DepositCargo. This is exactly what the previous version missed: it teleported and RETURNED, and
    # RVO pushed the unit back out before the next is_goal check, so the deposit never closed
    # (64 carrier_advanced, 0 unwedged observed). update_planning_cache! also cascades + resyncs RVO.
    # 순간이동으로 목표에 고정된 지금, 메인 루프와 같은 캐시 업데이트를 여기서(=RVO 재적분 전에) 돌린다.
    # 그래야 is_goal 이 유닛을 "목표에 있음"으로 보고 TransportUnitGo 를 닫아 DepositCargo 를 활성화함.
    newly = try update_planning_cache!(env, 0.0) catch e
        @warn "[RESPEC] force-close update_planning_cache! failed" exception = e
        Set{Int}()
    end
    n_closed = 0
    for (v, tu, d) in teleported
        if (v in newly) || (v in cache.closed_set)        # 이번에 닫혔거나 이미 닫힘 = 성공
            n_closed += 1
            verbose && @info "[RESPEC] recover: force-CLOSED stuck carrier $(node_id(tu)) at its deposit " *
                             "goal (was $(round(d; digits = 2))m away) → DepositCargo chain released."
        else
            # The close did not take. Do not leave a live unit frozen at speed 0; restore its speed and
            # (under WEDGE_DEBUG) report which is_goal condition still fails so we know if this is a
            # spatial block (needs decongest) or a schedule block (needs a frontier/reassign lever).
            if use_rvo()
                try has_vertex(rvo_global_id_map(), node_id(tu)) &&
                        rvo_set_agent_max_speed!(tu, get_rvo_max_speed(tu)) catch end
            end
            cdiag && @warn "[carrier-rescue] $(node_id(tu)) teleported+pinned but did NOT close → " *
                           _carrier_goal_diag(env, get_node_from_id(sched, get_vtx_id(sched, v)))
        end
    end
    n_closed > 0 && return (status = :carrier_closed, moved = n_closed)
    return (status = :carrier_advanced, moved = length(teleported))
end

"""
    _dump_forming_team_blockers(env)

For every FormTransportUnit that is trying to form, print the node's own status and the status of each
of its schedule PREDECESSORS. A RobotGo only counts as at-goal once every predecessor of the next node
is active-or-closed (`route_planning.jl` `is_goal`), so an FTU with an OPEN predecessor can never form
no matter how precisely its robots are placed. Read-only; gated by WEDGE_DEBUG.
"""
# 형성 시도 중인 각 FormTransportUnit 이 "무엇을 기다리는지" 로그로 출력(그 노드와 선행자들의 상태).
# OPEN 인 선행자가 하나라도 있으면 로봇을 아무리 정확히 놔도 형성 불가. 읽기 전용, WEDGE_DEBUG 로만 동작.
function _dump_forming_team_blockers(env)
    sched = env.sched; cache = env.cache
    stat(v) = v in cache.closed_set ? "CLOSED" : v in cache.active_set ? "ACTIVE" : "OPEN"
    lines = String["[WEDGE-DBG] force-snap #$(SNAP_COUNT[]) — what are the forming teams waiting for?"]
    for v in Graphs.vertices(sched)
        node = get_node_from_id(sched, get_vtx_id(sched, v))
        node isa FormTransportUnit || continue
        v in cache.closed_set && continue
        tu = entity(node)
        ready = 0; missing_ = 0
        for (mid, _) in (try robot_team(tu) catch; () end)
            rn = try get_node(env.scene_tree, mid) catch; nothing end
            rn === nothing && continue
            is_within_capture_distance(tu, rn) ? (ready += 1) : (missing_ += 1)
        end
        (ready == 0 && missing_ == 0) && continue
        members = join([string(m) for (m, _) in (try robot_team(tu) catch; () end)], ", ")
        push!(lines, "  FTU v=$v $(stat(v))  team: $(ready) ready / $(missing_) missing  members=[$members]")
        for p in Graphs.inneighbors(sched, v)
            pn = get_node_from_id(sched, get_vtx_id(sched, p))
            aid = try node_id(entity(pn)) catch; nothing end
            tag = aid === nothing ? "" : " agent=$(aid)" *
                  ((try is_faulted(aid) catch; false end) ? " [FAULTED]" : "") *
                  ((try is_spare(aid) catch; false end) ? " [spare]" : "")
            push!(lines, "     <- pred v=$p  $(nameof(typeof(pn)))  $(stat(p))$tag")
            # An OPEN predecessor is the real blocker. Walk its OPEN ancestors up to the first node that
            # is ACTIVE/CLOSED (or a cycle) — that terminal node is what the whole team is waiting on.
            (stat(p) == "OPEN") || continue
            seen = Set{Int}([p]); frontier = [p]; depth = 0
            while depth < 8 && !isempty(frontier)
                depth += 1; nxt = Int[]
                for f in frontier, q in Graphs.inneighbors(sched, f)
                    q in seen && (push!(lines, "          " * "  "^depth * "<- v=$q  *** CYCLE ***"); continue)
                    push!(seen, q)
                    qn = get_node_from_id(sched, get_vtx_id(sched, q))
                    qid = try node_id(entity(qn)) catch; nothing end
                    push!(lines, "          " * "  "^depth * "<- $(nameof(typeof(qn))) v=$q $(stat(q))" *
                                 (qid === nothing ? "" : " agent=$(qid)") *
                                 ((qid !== nothing && (try is_faulted(qid) catch; false end)) ? " [FAULTED]" : ""))
                    stat(q) == "OPEN" && push!(nxt, q)     # keep climbing only through OPEN nodes
                end
                frontier = nxt
            end
        end
    end
    @info join(lines, "\n")
end

"""
    resolve_schedule_wedge!(env; verbose=true) -> NamedTuple

ENDGAME completion-forcing recovery for the documented single-spare multi-task cyclic
cargo-dependency residual. A Replace hands a spare several time-serialized tasks;
`_serialize_spare_frontiers!` chains them with `dep_i -> slot_{i+1}` edges (recorded in
`WEDGE_EDGES`). If task-i is a multi-robot carry whose co-carriers never sync on the spare's shifted
timeline, `dep_i` (a `DepositCargo`) never closes, so `slot_{i+1}` and everything behind it never
activate — the build stalls near completion with NO active forming team (so `recover_stalled_teams!`
returns `:no_team` and the reform path no-ops). This DISSOLVES that wedge: drop every recorded
serialization gate whose deposit is still open (reverting those slots to their real graph
predecessors), re-derive the frontier, and force-form any team that becomes active. Removing the
gates one reform-cycle at a time (earliest-`t0` first) avoids re-creating the single-spare
double-booking: each freed task completes and closes its own deposit before the next gate is dropped.

Returns `(:unwedged, …)` if a gate was dropped, else `(:no_wedge, …)`. Runs ONLY after `:no_team` on
the reform path (a genuine endgame scheduling wedge), so nominal builds are untouched.
"""
# 끝판(endgame)의 "단일 spare 다중작업 순환 의존" 교착을 완주시키는 복구. _serialize_spare_frontiers! 가
# 걸어둔 직렬화 게이트(dep→slot) 중 deposit 이 아직 안 닫힌 것을 t0 이른 순으로 "하나씩" 풀어(엣지 제거)
# 막힌 slot 을 다시 frontier 로 살리고 형성시킴. 하나 풀었으면 (:unwedged), 없으면 (:no_wedge) 반환.
function resolve_schedule_wedge!(env; verbose::Bool = true)
    sched = env.sched; G = get_graph(sched)
    # HONEST NO-OP vs "checked and found nothing". WEDGE_EDGES is populated ONLY by
    # `_serialize_spare_frontiers!`, i.e. only by a spare Replace. On a run that never
    # replaced a robot (a pure zone run, say) this list is empty, so `:no_wedge` was a
    # CONSTANT, not a diagnosis — yet it was logged next to `:no_team` as if the endgame
    # scheduling wedge had been ruled out by inspection. Say plainly that this recovery
    # does not apply here, so the log points at the remaining suspect (a formed carrier
    # that never reaches its deposit) instead of looking like an exhausted search.
    # [한] WEDGE_EDGES 는 spare Replace 때만 채워진다. Replace 가 없던 런에서는 비어 있어
    #      :no_wedge 가 "검사했지만 없음"이 아니라 **상수**였다. 그 둘을 구분해 보고한다.
    if isempty(WEDGE_EDGES[])
        verbose && @info "[RESPEC] schedule-wedge recovery does not apply: no serialization gates were " *
                         "ever recorded (this run performed no spare Replace)."
        return (status = :not_applicable, removed = 0, moved = 0)
    end
    # candidate gates: recorded edges still present whose gating DEPOSIT has not closed.
    # 후보 게이트: 아직 그래프에 남아 있고, 그 gating DEPOSIT 이 아직 안 닫힌 기록된 엣지들.
    open_gates = Tuple{Int,Int}[]
    for (dep, nxt) in WEDGE_EDGES[]
        dep in env.cache.closed_set && continue          # gate satisfied -> not a wedge (deposit 닫혔으면 교착 아님)
        Graphs.has_edge(G, dep, nxt) || continue         # edge already gone (엣지가 이미 없으면 건너뜀)
        push!(open_gates, (dep, nxt))
    end
    if isempty(open_gates)
        # DIAGNOSTIC: no recorded serialization gate is the blocker. Dump the real structure — every
        # active TransportUnitGo (a formed unit stuck EN-ROUTE / at-goal) and the un-ready predecessors
        # of its successor that keep is_goal false (route_planning.jl:552-556 "downstream not ready").
        if get(ENV, "WEDGE_DEBUG", "0") == "1"
            for v in collect(env.cache.active_set)
                node = get_node_from_id(sched, get_vtx_id(sched, v))
                node isa TransportUnitGo || continue
                outs = Graphs.outneighbors(sched, v)
                nxt = isempty(outs) ? nothing : outs[1]
                if nxt === nothing
                    @info "[WEDGE-DBG] active TransportUnitGo v$v has NO successor (terminal)"
                    continue
                end
                unready = Tuple{Int,String,Bool,Bool}[]
                for p in Graphs.inneighbors(sched, nxt)
                    pn = get_node_from_id(sched, get_vtx_id(sched, p))
                    push!(unready, (p, string(typeof(pn).name.name),
                                    p in env.cache.closed_set, p in env.cache.active_set))
                end
                nxn = get_node_from_id(sched, get_vtx_id(sched, nxt))
                @info "[WEDGE-DBG] TUGo v$v -> next v$nxt ($(typeof(nxn).name.name)); preds(vtx,type,closed,active): $unready"
            end
        end
        return (status = :no_wedge, removed = 0, moved = 0)
    end
    # Drop the EARLIEST-t0 gate only (progressive de-serialization): free one task at a time so the
    # single spare is never re-double-booked. Later reform cycles drop the next once this one closes.
    # t0 가 가장 이른 게이트 "하나만" 제거(점진적 역직렬화): 한 번에 한 작업씩 풀어 spare 이중배정 재발 방지.
    sort!(open_gates, by = e -> Float64(get_t0(sched, e[2])))
    (dep, nxt) = open_gates[1]                           # 가장 이른 게이트 선택
    Graphs.rem_edge!(G, dep, nxt)                        # 직렬화 엣지 제거 → slot 이 원래 선행자에 다시 매임
    filter!(e -> e != (dep, nxt), WEDGE_EDGES[])         # 기록 목록에서도 제거
    push!(DISSOLVED_GATES[], (dep, nxt))                 # block _enforce_serial_frontiers! from re-adding it (재추가 금지)
    reset_cache_resume!(env.cache, sched)                # the freed slot becomes an active frontier (풀린 slot 이 활성화)
    moved = reform_stuck_teams!(env; min_ready = 0, snap_all = true)   # force-form the freed team (풀린 팀 강제 형성)
    moved > 0 && reset_cache_resume!(env.cache, sched)
    verbose && @info "[RESPEC] schedule-wedge recovery: dropped un-closable gate dep$(dep)->slot$(nxt) " *
                     "($(length(open_gates)-1) more pending), force-formed $moved robot(s)."
    return (status = :unwedged, removed = 1, remaining = length(open_gates) - 1, moved = moved)
end

"""
    _dump_nav_stall(env)

Evidence dump for the endgame NAVIGATION stall (reform `:no_team` + wedge `:no_wedge` fall-through).
For every active `RobotGo`/`TransportUnitGo` mover: its agent id, whether it is a (recovery) spare,
distance to its goal, and — when its next node is a `FormTransportUnit` — that team's ready/missing
split. Reveals whether the jam is (a) a far spare crossing a congested core, (b) a specific team whose
members can't converge, or (c) a broad gridlock — which decides the recovery design. Read-only.
"""
# 끝판 "항법(navigation) 정체" 증거 덤프: 활성 이동체(RobotGo/TransportUnitGo)마다 agent id, spare 여부,
# 목표까지 거리, 다음이 팀형성이면 준비/부족 인원을 로그로 출력. 정체 원인 진단용, 읽기 전용.
function _dump_nav_stall(env)
    sched = env.sched; st = env.scene_tree
    rows = String[]
    n_spare_mv = 0; n_far = 0; dists = Float64[]
    for v in collect(env.cache.active_set)
        node = get_node_from_id(sched, get_vtx_id(sched, v))
        (node isa RobotGo || node isa TransportUnitGo) || continue
        aid = try node_id(entity(node)) catch; nothing end
        d = try
            s = global_transform(entity(node)); g = global_transform(goal_config(node))
            norm(Vector{Float64}(s.translation[1:2]) .- Vector{Float64}(g.translation[1:2]))
        catch; NaN end
        isnan(d) || push!(dists, d)
        sp = (aid isa RobotID) && (try is_spare(aid) catch; false end)
        rsp = try is_recovery_spare(aid) catch; false end
        sp && (n_spare_mv += 1); (!isnan(d) && d > 5) && (n_far += 1)
        # team readiness if the next node is a FormTransportUnit
        teaminfo = ""
        outs = Graphs.outneighbors(sched, v)
        if !isempty(outs)
            nxt = get_node_from_id(sched, get_vtx_id(sched, outs[1]))
            if nxt isa FormTransportUnit
                tu = entity(nxt); rdy = 0; mis = 0
                for (mid, _) in (try robot_team(tu) catch; () end)
                    rn = try get_node(st, mid) catch; nothing end
                    rn === nothing && continue
                    is_within_capture_distance(tu, rn) ? (rdy += 1) : (mis += 1)
                end
                teaminfo = " -> FTU $(node_id(tu)) [$(rdy)rdy/$(mis)mis]"
            else
                teaminfo = " -> $(nameof(typeof(nxt)))"
            end
        end
        push!(rows, "    $(nameof(typeof(node))) $(aid)$(rsp ? "[recov-spare]" : sp ? "[spare]" : "") " *
                    "dist=$(round(d, digits=2))$(teaminfo)")
    end
    dsum = isempty(dists) ? "n/a" :
        "min=$(round(minimum(dists),digits=2)) max=$(round(maximum(dists),digits=2)) mean=$(round(sum(dists)/length(dists),digits=2))"
    @warn "[NAV-DBG] navigation stall: $(length(rows)) mover(s), $(n_spare_mv) are spares, " *
          "$(n_far) are >5u from goal. dist[$dsum]\n" * join(rows, "\n")
    return nothing
end

# (B1 2026-09-30, spec §6: replace_robot!·replace_robot_distributed!·hot_swap_robot!·swap_battery! 와
#  그 보조(_rehome_robot!·_retire_spare_body!·_reset_robot_health!·_apply_battery_swap! …)를 지웠다.)


# The TransportUnitNode that currently has `rid` captured (rid is its scene-tree
# child), or nothing if rid is a free root robot. has_edge on the scene tree keys on
# the RobotID (the scene-tree node key), so this is an exact capture test.
# [한] 지금 로봇 rid 를 "잡고 있는"(씬트리 자식으로 둔) 운반유닛 노드를 반환. 자유 루트 로봇이면 nothing.
#      씬트리의 has_edge 는 RobotID 를 키로 쓰므로 정확한 capture(운반 중) 판정이 됨.
function _transport_unit_parent(scene_tree, rid::AbstractID)
    has_vertex(scene_tree, rid) || return nothing            # 씬트리에 없는 로봇이면 부모 없음
    for n in get_nodes(scene_tree)
        n isa TransportUnitNode || continue                  # 운반유닛 노드만 후보
        # 씬트리에서 그 유닛 → rid 로 가는 간선이 있으면 = rid 를 자식으로 잡고 있음
        (try has_edge(scene_tree, node_id(n), rid) catch; false end) && return n
    end
    return nothing
end
