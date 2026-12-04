# =============================================================================
# restage_zone.jl  --  ForbidZone enactment: relocate a staging-blocked assembly.
#
# OOD 1-2 (restriction district) recovery. When a no-go zone overlaps an
# assembly's STAGING AREA, that assembly can no longer be built/staged there
# (its parts' delivery goals fall inside a region robots must not enter), so the
# build deadlocks. This is the LLM-free geometric core that RECOVERS: it relocates
# the assembly's staging area clear of the zone.
#
# Why this is NOT a MILP re-spec (unlike ForbidAgent/Precede/...): a no-go zone is
# a SPATIAL constraint, not a timing/assignment one. The fix is geometric surgery,
# dispatched specially in maybe_respecify! (like fault_robot_and_reassign!), and
# needs NO solver call — assignment (Xa) and the schedule structure are unchanged;
# only WHERE the assembly is staged moves.
#
# KEY SIMPLIFICATION (verified against the staging planner): an assembly's parts
# are arranged RELATIVE to its origin, so a RIGID TRANSLATION of the assembly's
# `start_config` moves the whole staging subtree (every part-delivery goal_config,
# deposit config, ...) coherently via the transform tree's parent-child chain. So
# we do NOT re-run the ring-packing solver; we only search for a new CENTER for the
# assembly's staging circle (radius known) that clears the zone and overlaps no
# other staging circle. Runtime goals read `goal_config(node)` (route_planning.jl),
# which follows the rigid move.
#
# ── 한국어 요약 ───────────────────────────────────────────────────────────────
#  이 파일이 하는 일: OOD 1-2("진입 금지 구역"이 조립체의 적치영역(staging area)을
#  덮어 빌드가 막힘)를 기하학적으로 복구한다. LLM 이나 MILP 솔버를 부르지 않고,
#  막힌 조립체의 적치영역을 구역 밖으로 "통째로 평행이동(rigid translation)"시켜서 푼다.
#  프로젝트 안에서의 역할: respec(재명세) 레이어의 ForbidZone 처리 담당 — 시간/배정
#  제약이 아니라 "공간" 제약이라, 스케줄 구조·배정(Xa)은 그대로 두고 "어디에 두느냐"만 옮긴다.
#  핵심 착상: 부품들은 조립체 원점 기준 상대배치라, 조립체 start_config 하나만 옮기면
#  변환트리(부모-자식 사슬)를 따라 모든 부품 목표점이 함께 일관되게 이동한다(재계산 불필요).
#
#  Julia 문법 참고(처음 보는 사람용):
#   · function f(a, b; kw=기본값) ... end : 세미콜론(;) 뒤는 "키워드 인자"(이름으로 넘김).
#   · `x::T` : 인자 x 가 타입 T 일 때만 이 메서드 적용(다중 디스패치 — 파이썬엔 없는 개념).
#   · `!` 로 끝나는 함수 = 인자를 직접 수정(in-place)한다는 관례(예: restage_assembly!).
#   · `:심볼` : `:restaged` 처럼 콜론으로 시작하면 Symbol(가벼운 상수 이름표).
#   · `Ref` 의 `[]` : RESTRICTION_ZONES[] 는 참조상자를 역참조해 안의 실제 딕셔너리를 꺼냄.
#   · `.` (broadcast) : `.-`, `.+` 처럼 점이 붙으면 원소별(좌표별) 연산.
#   · `∘` : 함수 합성(수학의 f∘g) — 여기선 평행이동 변환을 기존 변환에 합성할 때 씀.
# =============================================================================

"""
조립체 `aid` 의 현장 중심을 `c` 에 둘 때 걸리는 것(`nothing` = 깨끗).
`zones`: 구역 객체 목록. `placed`: 다른 조립체의 후보 중심(같은 묶음에서 함께 옮기는 것).
`origin`: 옮기기 **전** 중심. `goals`: `_site_goals(env)`(기초 도구가 넘긴다) — 주면 항법 여유와 목표 검사를 한다.

포함 관계(부모 현장의 원이 하위 현장을 품는다)는 **설계된 배치가 그대로일 때만** 겹쳐도 된다:
* 둘을 같은 Δ 로 함께 옮겼거나 둘 다 안 옮겼으면 그대로 둔다.
* 하위 현장이 조상의 원 안에서 혼자 움직이는 것은 허용한다 — 단 조상(과 다른 현장)의 **목표**를 깔고 앉으면 안 된다.
* 부모가 하위 현장을 두고 혼자 움직이면 남남처럼 떨어져야 한다(2026-10-01 실측: 부모만 옮겨 하위 현장 위에 놓자
  두 현장의 운반 유닛이 서로를 막았다 — zone tractor s3·s4).
"""
function _site_clear_reason(env, aid::AbstractID, c;
        R::Float64 = Float64(get_radius(env.staging_circles[aid])),
        zones = collect(values(RESTRICTION_ZONES[])),
        placed = Dict{AbstractID,Vector{Float64}}(), origin = Dict{AbstractID,Vector{Float64}}(),
        margin::Float64 = default_robot_radius(),
        zone_margin_frac::Float64 = try parse(Float64, get(ENV, "RESTAGE_ZONE_MARGIN_FRAC", "0.5")) catch; 0.5 end,
        goals = nothing)
    c = Vector{Float64}(c)[1:2]
    cur(id) = Vector{Float64}(get_center(world_staging_disc(env, id))[1:2])
    c0 = get(origin, aid, cur(aid)); R0 = Float64(get_radius(world_staging_disc(env, aid)))
    Δ = c .- c0
    disp(id) = get(placed, id, cur(id)) .- get(origin, id, cur(id))          # 그 현장이 (이 묶음에서) 옮겨진 만큼
    # 항법 여유: 이 현장 안 목표로 가는 가장 큰 몸체 반지름 + 로봇 반지름 하나(`_site_nav_clearance` 와 같은 식)
    nav = goals === nothing ? 0.0 :
          maximum((g.radius for g in goals if g.site == aid); init = 0.0) + Float64(default_robot_radius())
    for z in zones
        zc = Vector{Float64}(get_center(z)[1:2]); need = Float64(get_radius(z)) * (1.0 + zone_margin_frac) + R + nav
        norm(c .- zc) >= need ||
            return "overlaps a zone at $(round.(zc; digits = 3)) (needs distance ≥ $(round(need; digits = 3)), has $(round(norm(c .- zc); digits = 3)))"
    end
    for oid in sort!(collect(keys(env.staging_circles)); by = string)
        oid == aid && continue
        orad = Float64(get_radius(world_staging_disc(env, oid)))
        if norm(c0 .- get(origin, oid, cur(oid))) < R0 + orad - 1e-9             # 원래 겹치던 것 = 포함 관계
            norm(disp(oid) .- Δ) <= 1e-6 && continue                             # 같이 옮겼다(또는 둘 다 그대로) — 설계된 배치
            orad > R0 && continue                                                # 조상의 원 안에서 움직인다 — 목표는 아래서 본다
        end
        oc = get(placed, oid, cur(oid))
        norm(c .- oc) >= orad + R + margin ||
            return "overlaps the site of $(_idstr(oid)) (needs distance ≥ $(round(orad + R + margin; digits = 3)), has $(round(norm(c .- oc); digits = 3))) — a site that contains other sites must move together with them (same offset) or clear of them"
    end
    if goals !== nothing && norm(Δ) > 1e-9          # 옮긴 현장은 다른 현장(조상 포함)의 목표를 깔고 앉지 않는다
        for g in goals
            g.site == aid && continue
            if g.site === nothing                   # 어느 현장에도 안 딸린 목표를 **새로** 깔고 앉지 않는다(2026-10-08: X-wing zone 시드 124 —
                # 옮긴 현장이 로봇 두 대의 목표를 덮어 그 둘이 가장자리에서 영영 멈췄다). 옮기기 전부터 원 안에 있던 목표는 설계된 배치다.
                (norm(g.goal .- c) >= R + g.radius || norm(g.goal .- c0) < R0 + g.radius) ||
                    return "would sit on a goal that belongs to no site at $(round.(g.goal; digits = 3))"
                continue
            end
            norm(disp(g.site) .- Δ) <= 1e-6 && continue                          # 같이 옮긴 현장의 목표는 같이 간다
            gp = g.goal .+ (get(placed, g.site, cur(g.site)) .- cur(g.site))
            norm(gp .- c) >= R + g.radius ||
                return "would sit on a goal of site $(_idstr(g.site)) at $(round.(gp; digits = 3))"
        end
    end
    return nothing
end

"구역이 막을 수 있는 이동 목표마다 `(site, goal, radius)`: 그 목표가 딸린 조립 현장(없으면 nothing), 좌표, 가는 몸체의 반지름."
function _site_goals(env)
    sites = IdDict{Any,AbstractID}()
    for aid in keys(env.staging_circles)
        ac = _assembly_complete_node(env, aid); ac === nothing && continue
        sites[start_config(ac)] = aid
    end
    out = NamedTuple[]
    for t in _nav_goal_targets(env)
        cfg = goal_config(get_node(env.sched, t.vtx).node); site = nothing
        while true
            haskey(sites, cfg) && (site = sites[cfg]; break)
            p = get_parent(cfg); p === cfg && break
            cfg = p
        end
        push!(out, (site = site, goal = Vector{Float64}(t.goal)[1:2], radius = Float64(t.radius)))
    end
    return out
end

"""
현장 `aid` 가 구역에서 더 떨어져 있어야 하는 거리: 그 현장에 딸린 목표로 가는 주체(로봇·운반 유닛) 중 가장 큰 몸체
반지름 + 로봇 반지름 하나(돌아 들어갈 틈). 현장 원이 구역과 안 겹쳐도, 원 안의 목표에 선 **몸체**가 구역과 겹치면
구역 탈출 규칙이 그 주체를 계속 밀어내 도착 판정이 안 난다(2026-10-01 실측: 구역 반지름 0.074 · 운반 유닛 반지름
~0.46 — 최소 이동 자리로 옮긴 판이 옮기기 전과 같은 자리에서 멈췄다).
"""
function _site_nav_clearance(env, aid)
    r = 0.0
    for t in _nav_goal_targets(env)
        _cfg_site(env, goal_config(get_node(env.sched, t.vtx).node)) == aid && (r = max(r, Float64(t.radius)))
    end
    return r + Float64(default_robot_radius())
end

"변환 노드 `cfg` 가 딸린(부모 사슬 위의) 조립 현장 id. 어느 현장에도 안 딸렸으면 nothing."
function _cfg_site(env, cfg)
    sites = IdDict{Any,AbstractID}()        # ponytail: 호출마다 다시 만든다(조립체 수십 개). 느려지면 env 당 한 번으로
    for aid in keys(env.staging_circles)
        ac = _assembly_complete_node(env, aid); ac === nothing && continue
        sites[start_config(ac)] = aid
    end
    t = cfg
    while true
        haskey(sites, t) && return sites[t]
        p = get_parent(t); p === t && return nothing
        t = p
    end
end

"현장을 옮길 수 있는가: nothing = 가능, 아니면 사유. 몸체와 운반 유닛이 **실제로** 비어 있고 어디에도 안 붙어 있어야 한다."
function _site_movable(env, aid)
    ac = _assembly_complete_node(env, aid); ac === nothing && return "no assembly $(_idstr(aid))"
    aid == root_assembly(env) && return "$(_idstr(aid)) is the root assembly — its site is the build's reference and cannot move"
    v = get_vtx(env.sched, node_id(ac))
    (v in env.cache.closed_set || v in env.cache.active_set || _site_started(env, aid)) &&
        return "$(_idstr(aid)) has started (parts have arrived at its site) — only not-started sites can move"
    st = env.scene_tree; asm = get_node(st, aid)
    isempty(get_children(get_transform_node(asm))) || return "$(_idstr(aid))'s body already holds parts"
    isempty(Graphs.inneighbors(st, get_vtx(st, aid))) || return "$(_idstr(aid))'s body is attached to something"
    tid = node_id(TransportUnitNode(asm))
    if has_vertex(st, tid)
        # 운반 유닛의 변환 노드에는 좌석 틀(팀 크기만큼)이 늘 딸려 있다 — 점유는 씬 그래프의 간선으로 본다(실측).
        isempty(Graphs.outneighbors(st, get_vtx(st, tid))) || return "$(_idstr(aid))'s transport unit is occupied"
        isempty(Graphs.inneighbors(st, get_vtx(st, tid))) || return "$(_idstr(aid))'s transport unit is attached to something"
    end
    return nothing
end

"""
    find_clear_staging_center(env, assembly_id, R; zone_keys, margin, ...) -> center | nothing

Search for a new 2D center for a radius-`R` staging circle that is clear of every
active restriction zone in `zone_keys` AND every OTHER assembly's staging circle
(each by radius-sum + `margin`). Concentric rings of increasing radius around the
current center are scanned, so the FIRST hit is the closest valid relocation
(minimal disruption). Returns `nothing` if none is found within `max_rings`
(⟹ infeasible ⟹ caller engages the safe fallback). This is the ring solver's
"place a circle without overlap" idea reduced to a single circle plus zone
exclusion — the geometric invariant the hardcoded planner enforces, reused.
"""
# function f(a, b; kw=기본값) ... end : 세미콜론(;) 뒤는 "키워드 인자"(파이썬의 f(a, b, *, kw=...) 와 비슷).
#   호출 시 이름으로 넘김. 여기 기본값들은 호출 시점에 계산됨(예: default_robot_radius() 매번 실행).
# assembly_id::AbstractID : 두 번째 인자는 AbstractID 타입일 때만 이 메서드 사용(다중 디스패치). R::Float64 도 동일.
# 반환: 금지구역을 벗어난 새 적치원 중심좌표(찾으면) 또는 nothing(못 찾으면).
function find_clear_staging_center(env, assembly_id::AbstractID, R::Float64;
        zone_keys = collect(keys(RESTRICTION_ZONES[])),  # 검사할 제한구역 키 목록. RESTRICTION_ZONES[] = Ref 역참조(아래 설명), keys()=딕셔너리 키들, collect()=배열로
        margin::Float64 = default_robot_radius(),         # 다른 적치원 사이 여유간격(로봇 반지름) — 존 여유와 별개
        # ZONE clearance uses a margin PROPORTIONAL to the zone's own radius, so the relocation distance
        # SCALES with zone size (작은 존→작은 이동, 큰 존→큰 이동). A fixed robot-radius margin here would
        # flatten that scaling (move ≈ overlap + const). Tunable via RESTAGE_ZONE_MARGIN_FRAC.
        zone_margin_frac::Float64 = try parse(Float64, get(ENV, "RESTAGE_ZONE_MARGIN_FRAC", "0.5")) catch; 0.5 end,
        # Finer ring step so a small required move isn't floored at one robot radius (which would also
        # flatten the scaling). Tunable via RESTAGE_RING_STEP_FRAC (× robot radius).
        ring_step::Float64 = default_robot_radius() *
            (try parse(Float64, get(ENV, "RESTAGE_RING_STEP_FRAC", "0.34")) catch; 0.34 end),
        n_angles::Int = 24,                                # 각 고리에서 검사할 각도 분할 수(24등분)
        max_rings::Int = 180,                              # 바깥으로 최대 몇 개의 고리까지 탐색할지(step 축소분 보상)
        zones_override = nothing, placed = Dict{AbstractID,Vector{Float64}}(),   # B2: 가상의 구역 목록 · 같은 묶음에서 이미 잡은 다른 현장 자리
        goals = nothing)                                                          # B2: `_site_goals(env)` — 주면 항법 여유·목표 검사를 한다
    _ablation_gate(:find_clear_staging_center)   # 존 복구 base ablation(명세 §6 층 3) — 무장·차단 레벨에서만 던진다
    # RESTRICTION_ZONES[] : `[]` 는 Ref(참조상자) 역참조 — 상자 안에 든 실제 딕셔너리를 꺼냄(파이썬엔 없는 개념).
    # env.staging_circles[assembly_id] : env 의 필드 staging_circles(딕셔너리)에서 이 조립체의 적치원(공)을 꺼냄.
    # [1:2] : 1~2번째 원소(x, y). 줄리아 인덱스는 1부터 시작(파이썬은 0부터). Vector{Float64}(...) = Float64 벡터로 변환.
    w0 = world_staging_disc(env, assembly_id)                                # B1: 세계 좌표 적치원
    c0 = Vector{Float64}(get_center(w0)[1:2])                                # 현재 적치원 중심(x, y)
    R0 = Float64(get_radius(w0))                                             # 현재 적치원 반지름
    # 배열 컴프리헨션: [식 for k in 목록 if 조건] — 파이썬과 거의 동일. 존재하는 키에 해당하는 구역 객체만 모음.
    zones = zones_override === nothing ? [RESTRICTION_ZONES[][k] for k in zone_keys if haskey(RESTRICTION_ZONES[], k)] : zones_override  # 활성 제한구역 객체들
    # Staging circles are HIERARCHICALLY NESTED: a parent assembly's circle CONTAINS
    # its children's. So only avoid circles that were ORIGINALLY non-overlapping with
    # this assembly (siblings / unrelated). The ones it already overlaps (its parent,
    # which contains it; its children, which it contains) must stay overlapping — never
    # treat the natural nesting as a collision to dodge.
    # B2: 판정식은 `_site_clear_reason` 하나다(포함관계 예외·구역 여유·형제 여유 — 위 주석 그대로).
    clear_of(c) = _site_clear_reason(env, assembly_id, c; R = R, zones = zones, placed = placed, margin = margin,
                                     zone_margin_frac = zone_margin_frac, goals = goals) === nothing

    clear_of(c0) && return c0     # 현재 위치가 이미 깨끗하면 그대로 반환(방어용 — 보통은 안 깨끗함)
    # for i in 1:n : 1부터 n까지 반복(끝값 포함! 파이썬 range(1, n+1) 에 해당). 안쪽→바깥쪽 고리 순서로 탐색.
    for ring in 1:max_rings
        ρ = ring * ring_step                 # 이번 고리의 반지름(중심에서 떨어진 거리)
        for k in 0:(n_angles - 1)            # 한 고리를 n_angles 등분한 각 방향(0 ~ n-1)
            θ = 2π * k / n_angles            # 해당 각도(라디안). 2π = 한 바퀴
            c = c0 .+ [ρ * cos(θ), ρ * sin(θ)]   # 중심 c0 에서 (ρ, θ) 만큼 떨어진 후보 좌표(.+ 는 원소별 덧셈)
            clear_of(c) && return c          # 깨끗한 후보를 처음 찾으면 즉시 반환(가장 가까운 = 최소 이동)
        end
    end
    return nothing                           # 끝까지 못 찾으면 nothing(파이썬 None) — 호출자가 안전 대체동작 수행
end

# "한 줄 문자열" 을 함수 바로 위에 두면 그 함수의 docstring(문서) 이 됨. 이름 앞 `_` 는 "내부 전용" 관례(파이썬과 동일).
# 이 조립체에 해당하는 스케줄 노드 AssemblyComplete 를 찾아 반환(없으면 nothing).
function _assembly_complete_node(env, assembly_id::AbstractID)
    # try ... catch; nothing end : 예외가 나면 nothing 으로(파이썬 try/except 의 한 줄형). 노드가 없으면 안전하게 처리.
    asm = try get_node(env.scene_tree, assembly_id) catch; nothing end   # 씬트리에서 조립체 노드를 찾음
    asm === nothing && return nothing                                    # `===` : 동일 객체/값 여부(특히 nothing 검사에 사용). 없으면 종료
    return try get_node(env.sched, AssemblyComplete(asm)) catch; nothing end  # 스케줄에서 "조립완료" 노드를 찾아 반환
end

"True once any build step for `assembly_id` has become active or completed."
function _assembly_started(env, assembly_id::AbstractID)
    for v in Graphs.vertices(get_graph(env.sched))
        n = get_node(env.sched, v).node
        n isa Union{OpenBuildStep,CloseBuildStep} || continue
        node_id(n.assembly) == assembly_id || continue
        (v in env.cache.active_set || v in env.cache.closed_set) && return true
    end
    return false
end

"""
    _drift_candidates(env) -> Vector{Tuple{node, Symbol}}

`_resync_scene_drift!` 이 보는 씬 노드와 종류(`:body`/`:tu`), 방문 순서 그대로: 스케줄의 ObjectStart/
AssemblyComplete 마다 그 화물 본체(부품 object / 하위 조립체 본체), 그리고 그 화물을 나르는 운반유닛
(랑데부 지점) 씬 노드가 **있을 때만**(최종 target 조립체는 운반 안 됨). resync 와 측정(`scene_drift`)이
같은 목록을 쓴다 — 두 벌이면 "측정은 했는데 resync 는 다른 노드를 본다" 가 조용히 생긴다.
"""
function _drift_candidates(env)
    out = Tuple{Any,Symbol}[]
    for n in get_nodes(env.sched)
        if matches_template(ObjectStart, n) || matches_template(AssemblyComplete, n)
            ent = entity(n)
            push!(out, (get_node(env.scene_tree, node_id(ent)), :body))
            tid = node_id(TransportUnitNode(ent))
            has_vertex(env.scene_tree, tid) && push!(out, (get_node(env.scene_tree, tid), :tu))
        end
    end
    return out
end

"""
    scene_drift(env; tol = default_robot_radius()) -> Vector{NamedTuple}

`_resync_scene_drift!` 의 후보 노드마다 `(id, kind, free, dist, start_id, would_snap)` — **측정만** 한다(세계의
의미 상태를 안 바꾼다; 단 `global_transform` 은 변환 캐시를 갱신한다). `free` = 루트(아직 집히거나 놓이지
않음), `dist` = 스케줄 start 자세와의 XY 거리, `would_snap = free && dist > tol` — resync 가 옮기는 것은
이것뿐이다. 그래서 이 표가 resync helper 의 **범위 밖**을 드러낸다: `!free`(잡힌 cargo·놓인 부품)는 거리와
무관하게 안 옮기고, `0 < dist ≤ tol` 은 허용 오차 안이라 안 옮긴다. 로봇은 후보가 아니다(T6 검증 집행이
기하 효과의 실제 잔차 검사에 쓴다).
"""
function scene_drift(env; tol::Float64 = default_robot_radius())
    out = NamedTuple[]
    for (sn, kind) in _drift_candidates(env)
        has_vertex(env.sched, get_start_node(sn)) || continue
        st = get_start_node(sn, env.sched)
        g = global_transform(start_config(st))
        d = norm(Vector{Float64}(g.translation[1:2]) .- Vector{Float64}(global_transform(sn).translation[1:2]))
        free = has_parent(sn, sn)
        push!(out, (id = string(node_id(sn)), kind = kind, free = free, dist = d,
                    start_id = string(node_id(st)), would_snap = free && d > tol))
    end
    return out
end

"""
    zone_blocked_assemblies(env; zone_keys, margin) -> Vector{AbstractID}

Every RELOCATABLE assembly whose staging circle (its goal region) is overlapped by
an active restriction zone — i.e., the set a single `restage_assembly!` misses when
ONE zone covers SEVERAL assemblies' goals. "Relocatable" = NOT the root (the largest
staging circle encompasses the whole build; it can't be moved) and NOT yet started
(its `AssemblyComplete` is neither closed nor active — an in-progress/built assembly
can't be cleanly translated). Overlap test mirrors `_zone_clear_of_goals`
(ood_injection.jl): center distance < sum of radii + margin.
"""
# 활성 제한구역과 적치원이 겹쳐 "막힌" 조립체들의 ID 목록을 돌려준다(옮길 수 있는 것만: root 아님 + 아직 시작 안 함).
function zone_blocked_assemblies(env;
        zone_keys = collect(keys(RESTRICTION_ZONES[])),
        margin::Float64 = default_robot_radius())
    isempty(env.staging_circles) && return AbstractID[]  # 적치원이 하나도 없으면 빈 배열
    zones = [RESTRICTION_ZONES[][k] for k in zone_keys if haskey(RESTRICTION_ZONES[], k)]  # 활성 제한구역 객체들
    isempty(zones) && return AbstractID[]                # 활성 구역이 없으면 막힌 것도 없음
    # root = the assembly whose staging circle is largest (encompasses the build); never relocate it
    # argmax(f, 목록) : f 값이 가장 큰 원소를 고름. 적치원이 가장 큰 조립체 = root(빌드 전체를 품음 → 못 옮김)
    root = root_assembly(env)                            # B1: 최상위 조립체는 스케줄에서
    blocked = AbstractID[]                               # 막힌 조립체 id 를 담을 빈 배열
    for aid in keys(env.staging_circles)
        aid == root && continue                                       # root 는 옮길 수 없음 — 제외
        ac = _assembly_complete_node(env, aid); ac === nothing && continue
        ball = world_staging_disc(env, aid)                           # B1: 세계 좌표
        v = get_vtx(env.sched, node_id(ac))
        (v in env.cache.closed_set || v in env.cache.active_set ||
         _assembly_started(env, aid)) && continue   # only pristine future assemblies
        bc = Vector{Float64}(get_center(ball)[1:2]); bR = Float64(get_radius(ball))
        # 활성 zone 중 하나라도 이 적치원과 겹치면 막힌 것
        any(z -> norm(bc .- Vector{Float64}(get_center(z)[1:2])) < bR + Float64(get_radius(z)) + margin, zones) &&
            push!(blocked, aid)
    end
    return blocked
end

"""
    _count_future_goals_in_zone(env; zone_keys, margin) -> Int

How many NOT-yet-done EntityGo goals still sit INSIDE an active zone (strict — within
the bare zone radius, the radius at which TangentBug makes a robot wait forever at the
rim, route_planning.jl:673). After relocating every RELOCATABLE assembly, a nonzero
count means the zone also covers goals that CAN'T be moved — chiefly the ROOT
assembly's own delivery goals (the root encompasses the build and is never relocated).
That is a genuine infeasibility: no amount of restaging clears it, so the caller must
fall back rather than march into a guaranteed stall (which `restage_all_blocked!`
would otherwise hide behind a `:restaged_all`).
"""
# 아직 안 끝난 EntityGo 목표점 중 활성 구역 "안"에 남아있는 것의 개수를 센다(0 이 아니면 못 옮기는 root 목표가 걸린 진짜 infeasible).
function _count_future_goals_in_zone(env; zone_keys = collect(keys(RESTRICTION_ZONES[])),
        margin::Float64 = 0.0)
    zones = [RESTRICTION_ZONES[][k] for k in zone_keys if haskey(RESTRICTION_ZONES[], k)]  # 활성 제한구역 객체들
    isempty(zones) && return 0                            # 활성 구역 없으면 0
    cnt = 0                                               # 구역 안에 남은 목표 개수
    G = get_graph(env.sched)                              # 스케줄 그래프
    for v in Graphs.vertices(G)
        v in env.cache.closed_set && continue                 # 이미 끝난 건 제외(future/active 만)
        nn = get_node(env.sched, v).node
        matches_template(EntityGo, nn) || continue            # 항법으로 이동하는 노드만(RobotGo/TransportUnitGo/LiftIntoPlace)
        g = Vector{Float64}(project_to_2d(global_transform(goal_config(nn)).translation))  # 그 노드 목표점의 2D 좌표
        # 활성 구역 중 하나라도 목표점을 (구역반지름+margin) 안에 품으면 카운트 +1
        any(z -> norm(g .- Vector{Float64}(get_center(z)[1:2])) < Float64(get_radius(z)) + margin, zones) &&
            (cnt += 1)
    end
    return cnt
end

"""
    _residual_blocked_goals(env; zone_keys) -> Int

수리 사후검사의 판정 — 채점(`[score]`·`zone_blockage`)과 **같은 함수**를 부른다(2026-09-21).
대상(RVO 가 도달해야 하는 RobotGo·TransportUnitGo) · 반지름(`_agent_radius`) · 판정(`goal_engulfed`:
C-space + 포획 허용오차) · 경로 단절까지 한 벌이다.

왜: 예전 사후검사 `_count_future_goals_in_zone` 은 **목표 중심점**이 맨 반지름 안인지만 보고
LiftIntoPlace 까지 세었다 — 채점보다 느슨해서, 실측(X-wing z6)에서 `:translated` 를 보고한 뒤에도
`n_engulfed=2` 로 막힌 판이 성공으로 넘어갔다. 그 함수는 지우지 않는다(다른 계측이 쓴다).
"""
# `::Int` 로 못박는다 — `restage_all_blocked!` 의 반환 타입이 광고 산출물(world_interface.json)에
# 실리는데, `zone_blockage` 의 추론이 흐려서 안 박으면 `residual::Int64` 가 `Any` 로 샌다.
function _residual_blocked_goals(env; zone_keys = collect(keys(RESTRICTION_ZONES[])))::Int
    return Int(zone_blockage(env; zone_keys = zone_keys).n_blocked)
end

"""
    root_deposit_goals(env; root) -> Vector{Vector{Float64}}

World-frame (x,y) of every place the ROOT assembly's direct components get deposited
(`LiftIntoPlace` goal of each component the root is built from). These are the
UN-RELOCATABLE goals: the root is the build's reference frame and is never moved, so a
zone covering any of these can't be cleared by restaging — it dooms the build. Used to
keep generated forbid zones away from the root (so an injected OOD stays RECOVERABLE).
"""
# root 조립체 직속 부품들이 놓이는(LiftIntoPlace) 자리들의 (x,y) 좌표 목록 — root 는 안 옮기므로 이 목표를 덮는 구역은 복구 불가.
function root_deposit_goals(env;
        root = isempty(env.staging_circles) ? nothing : root_assembly(env))   # B1: 최상위 조립체는 스케줄에서
    root === nothing && return Vector{Float64}[]
    ac = _assembly_complete_node(env, root); ac === nothing && return Vector{Float64}[]  # root 의 "조립완료" 노드
    out = Vector{Float64}[]                                        # 결과 좌표들
    for (id, _) in assembly_components(entity(ac))                 # root 를 이루는 직속 부품들을 순회 (`_` = 값 무시, 키만 사용)
        cargo = try get_node(env.scene_tree, id) catch; continue end          # 그 부품의 씬 노드(없으면 건너뜀)
        lift = try get_node(env.sched, LiftIntoPlace(cargo)) catch; continue end  # 그 부품을 끼우는 LiftIntoPlace 노드
        push!(out, Vector{Float64}(project_to_2d(global_transform(goal_config(lift)).translation)))  # 그 목표점 2D 좌표를 추가
    end
    return out
end

"""
    zone_clears_root_goals(center, r, env; margin) -> Bool

True iff a zone of radius `r` at `center` does NOT cover any root deposit goal — i.e.
the zone is RESTAGE-RECOVERABLE (it can only block relocatable sub-assemblies, never
the immovable root). Generation guard, complementary to `_zone_clear_of_goals`
(ood_injection.jl): that one yields a pure-detour zone (clears ALL staging); this one
ALLOWS overlapping a sub-assembly's staging but forbids trapping the root's goals.
"""
# center 에 반지름 r 인 구역이 root 의 어떤 deposit 목표도 안 덮으면 true(= restage 로 복구 가능한 구역). OOD 생성 시 가드로 씀.
function zone_clears_root_goals(center, r, env; margin::Float64 = default_robot_radius())
    c = Vector{Float64}(center)[1:2]                              # 구역 중심(x,y)
    all(g -> norm(c .- g) >= r + margin, root_deposit_goals(env))  # 모든 root 목표점이 (r+margin) 밖에 있으면 true
end

# =============================================================================
#  SEVERITY-GRADED CORE ZONE  (RelocateBuild 시대의 생성 가드, 2026-08-03)
# -----------------------------------------------------------------------------
#  WHY THESE EXIST. `zone_clears_root_goals` is a BINARY gate that forbids the entire
#  interesting family: a zone that covers root deposit goals. It had to, because the only
#  spatial repair used to be `restage_all_blocked!`, which cannot move the root — so such
#  a zone was unrecoverable and every injected one just killed the build.
#
#  `translate_whole_build!` (RelocateBuild) removes that constraint: it moves the ROOT too.
#  So "covers root goals" is no longer the same thing as "unrecoverable", and the gate can
#  become a CONTINUOUS severity knob:
#
#      severity = what FRACTION of the root's delivery goals the zone swallows   (harm)
#      gate     = does a rigid whole-build translation clearing it still exist?  (recoverable)
#
#  This is what gives the zone family a HARM axis at all. Measured 2026-08-03: with the old
#  non-root zones, NOOP closed exactly the same node count at every severity (seed 301:
#  213/313 at offset 0.0, 0.9 and 1.3) — doing nothing was never punished, so the class only
#  ever measured "was intervening worth it", never "must we react".
# =============================================================================

"""
    root_goal_coverage(center, r, env; margin) -> (covered, total, frac)

How many of the ROOT assembly's delivery goals a zone of radius `r` at `center` swallows.
These are the goals no per-assembly restage can rescue (`root_deposit_goals`), so this
fraction IS the harm severity of a core zone: at `frac≈1` a do-nothing run cannot finish
the final assembly at all, because TangentBug parks a carrier at the zone rim forever
(route_planning.jl:673) instead of entering to deposit.

`margin` defaults to **0** — the STRICT test, deliberately the same one
`_count_future_goals_in_zone` uses: a goal counts as swallowed exactly when it lies inside the
BARE zone radius, which is the radius at which TangentBug parks a robot at the rim forever.
Do not default it to a robot radius: `core_zone_for_severity` sizes the radius FROM these same
distances, so a nonzero margin here would be applied twice and every rung of the severity
ladder would report full coverage (observed 2026-08-03: 8/8 at every requested fraction).
"""
# 구역이 root(최종 조립물)의 하역 목표를 몇 개나 삼키는가. 이 비율이 곧 core zone 의 harm 심각도다
# (조립체별 재적치로는 절대 못 구하는 목표들이라, 가만히 두면 그만큼 완주가 불가능해진다).
# margin 기본값 0 = 엄격 판정(_count_future_goals_in_zone 과 같은 규칙: 맨 반지름 안이면 도달 불가).
#   여기에 로봇 반지름을 기본으로 넣으면 안 된다 — core_zone_for_severity 가 **같은 거리들**로 반지름을
#   정하므로 여유가 두 번 적용돼 사다리 모든 칸이 100% 커버로 붕괴한다(2026-08-03 실측).
function root_goal_coverage(center, r, env; margin::Float64 = 0.0)
    c = Vector{Float64}(center)[1:2]
    gs = root_deposit_goals(env)
    total = length(gs)
    total == 0 && return (covered = 0, total = 0, frac = 0.0)
    covered = count(g -> norm(c .- g) < r + margin, gs)
    return (covered = covered, total = total, frac = covered / total)
end

"""
    zone_relocatable(center, r, env; margin, n_angles) -> Bool

True iff a WHOLE-BUILD rigid translation clearing a HYPOTHETICAL zone of radius `r` at
`center` exists — i.e. `RelocateBuild` could recover from it. This is the generation gate
that replaces `zone_clears_root_goals` for core zones: it permits any amount of root-goal
coverage, and forbids only the genuinely unrecoverable (a zone so large that no rigid shift
puts every remaining work disc outside it).

The zone is NOT registered in `RESTRICTION_ZONES` — this asks a question about geometry that
does not exist yet, which is exactly what a generator needs before committing to an injection.
Uses the same solver the enactment will use (`_minimum_clear_translation` over
`_future_work_discs`), so an admitted zone is recoverable BY CONSTRUCTION rather than by hope.
"""
# 아직 만들지도 않은 가상의 구역에 대해 "빌드 전체를 옮겨서 벗어날 수 있는가"를 묻는다.
# 실제 실행부(translate_whole_build!)와 **같은 솔버**로 판정하므로, 통과한 구역은 원리적으로 복구 가능하다.
# core zone 생성 가드: root 목표를 얼마나 덮든 허용하되, 어떤 강체이동으로도 못 벗어나는 것만 막는다.
function zone_relocatable(center, r, env;
        margin::Float64 = 1e-4, n_angles::Int = 96)
    _ablation_gate(:zone_relocatable)   # 존 복구 base ablation(명세 §6 층 3) — 무장·차단 레벨에서만 던진다
    ball = LazySets.Ball2(Vector{Float64}(center)[1:2], Float64(r))
    Δ = _minimum_clear_translation(_future_work_discs(env), [ball];
                                   margin = margin, n_angles = n_angles)
    return Δ !== nothing
end

"""
    zone_restageable(center, r, env) -> Bool

가상의 구역(**등록하지 않는다**)이 현장 이동만으로 풀리는가 (B2 spec E1, 개정 A11):
① 무언가를 막고, ② 막힌 이동 목표 **전부**가 옮길 수 있는 현장에 딸려 있고, ③ 그 현장들을 서로 겹치지 않게
차례로 놓을 자리가 있고, ④ 그 최종 배치에서 다시 재면 막힌 목표가 0 이다.
"""
function zone_restageable(center, r, env)
    ball = LazySets.Ball2(Vector{Float64}(center)[1:2], Float64(r))
    zs = vcat(collect(values(RESTRICTION_ZONES[])), [ball])
    navs = _nav_goal_targets(env)
    b = zone_blockage(env; zones = zs, navs = navs)
    b.n_blocked >= 1 || return false
    need = AbstractID[]
    for t in b.blocked
        site = _cfg_site(env, goal_config(get_node(env.sched, t.vtx).node))
        (site === nothing || _site_movable(env, site) !== nothing) && return false
        site in need || push!(need, site)
    end
    placed = Dict{AbstractID,Vector{Float64}}(); sg = _site_goals(env)
    for aid in sort!(need; by = string)                 # 순차 배치: 앞에서 잡은 자리를 예약한다
        c = find_clear_staging_center(env, aid, Float64(get_radius(env.staging_circles[aid]));
                                      zones_override = zs, placed = placed, goals = sg)
        c === nothing && return false
        placed[aid] = c
    end
    delta = Dict{Any,Vector{Float64}}(aid => placed[aid] .- Vector{Float64}(get_center(world_staging_disc(env, aid))[1:2])
                                      for aid in need)
    shifted = map(navs) do t                            # 옮긴 현장에 딸린 목표·(아직 안 생긴 주체의) 출발점을 Δ 만큼 옮겨 다시 잰다
        n = get_node(env.sched, t.vtx).node
        dg = get(delta, _cfg_site(env, goal_config(n)), nothing)
        dp = t.live ? nothing : get(delta, _cfg_site(env, start_config(n)), nothing)
        merge(t, (goal = dg === nothing ? t.goal : t.goal .+ dg, pos = dp === nothing ? t.pos : t.pos .+ dp))
    end
    return zone_blockage(env; zones = zs, navs = shifted).n_blocked == 0
end
export zone_restageable

"""
    core_zone_for_severity(env, frac; margin, root) -> NamedTuple

Pick a CORE zone whose root-goal coverage is as close as possible to `frac` from BELOW,
subject to remaining `zone_relocatable`. Returns
`(center, radius, covered, total, frac, relocatable)`; `relocatable=false` means even the
smallest single-goal zone cannot be escaped by a rigid shift, so the caller must not inject.

Construction: centre on the centroid of `root_deposit_goals`, then choose the radius just
BEYOND the k-th smallest goal distance, where `k = ceil(frac * N)`. Radius is therefore a
DISCRETE, physically-meaningful ladder — "this zone swallows k of the N final-assembly
delivery points" — instead of an arbitrary length, and `covered == k` by construction.
If that radius is not relocatable, k is walked down until it is (the returned `frac` is the
ACTUAL coverage, never the requested one).

`pad` is extra radius ON TOP of the k-th distance and defaults to a hair (1e-3), NOT a robot
radius: the goal-inside test is strict (`root_goal_coverage` margin 0), and padding by a robot
radius would push the next goals inside too and flatten the ladder.

TIES ARE REAL, NOT A DEFECT. Symmetric models put goals at equal radii, and one circle cannot
separate two goals the same distance out — so `covered` is "everything at or inside the k-th
distance", which can exceed k. On the tractor twin the 8 root goals sit at distances
[0.08, 0.16, 0.16, 0.179, 0.179, 0.24, 0.32, 0.32], so the ladder has FOUR distinct rungs
(1, 3, 5, 8 goals), not eight. Callers should treat the returned `frac` as authoritative and
never assume it equals the requested one.
"""
# 요청한 심각도 frac 에 가장 가까우면서 **아래쪽으로** 안전한 core zone 을 고른다.
#   중심 = root 하역 목표들의 무게중심, 반지름 = k번째로 가까운 목표 **바로 바깥**,  k=ceil(frac*N).
#   즉 반지름이 "N개 중 정확히 k개를 삼킨다"는 물리적 사다리가 된다(임의의 길이가 아니라).
#   그 반지름이 복구 불가면 k 를 하나씩 줄여 복구 가능한 최대치를 쓴다. 반환하는 frac 은 **실제** 값이다.
#   pad 를 로봇 반지름으로 키우면 다음 목표들까지 안으로 들어와 사다리가 평평해진다 → 기본은 1e-3.
function core_zone_for_severity(env, frac::Real;
        pad::Float64 = 1e-3,
        root = isempty(env.staging_circles) ? nothing : root_assembly(env))   # B1
    _ablation_gate(:core_zone_for_severity)   # 존 복구 base ablation(명세 §6 층 3) — 무장·차단 레벨에서만 던진다
    gs = root_deposit_goals(env; root = root)
    isempty(gs) && return (center = Float64[0.0, 0.0], radius = 0.0, covered = 0,
                           total = 0, frac = 0.0, relocatable = false)
    c = sum(gs) ./ length(gs)                                  # 목표들의 무게중심
    d = sort([norm(c .- g) for g in gs])                       # 중심에서 각 목표까지의 거리(오름차순)
    N = length(d)
    k = clamp(ceil(Int, clamp(Float64(frac), 0.0, 1.0) * N), 1, N)
    while k >= 1
        r = d[k] + pad                                         # k 번째 목표를 막 품는 반지름
        if zone_relocatable(c, r, env)                         # 실행부와 같은 솔버로 복구 가능성 확인
            cov = root_goal_coverage(c, r, env)                # 엄격 판정(margin 0) → covered == k
            return (center = c, radius = r, covered = cov.covered, total = cov.total,
                    frac = cov.frac, relocatable = true)
        end
        k -= 1                                                 # 못 벗어나면 한 단계 약하게
    end
    return (center = c, radius = 0.0, covered = 0, total = N, frac = 0.0, relocatable = false)
end

"""
    _build_footprint(env; root) -> (center, radius)

Bounding disc of the WHOLE build in the (x,y) plane: smallest circle about the root's
staging center that contains every staging circle AND every root deposit goal. This is
what a whole-build translation must carry clear of the zone.
"""
# 빌드 전체를 감싸는 최소원(중심, 반지름)을 구한다 — 모든 적치원과 root deposit 목표를 다 품는 원. 통째 이동이 구역 밖으로 날라야 할 대상.
# 🔴 정렬한 뒤 argmax 한다 (fix 1, 컨트롤러 minor 4): `argmax` 는 **첫** 최대값을 집고,
#    `keys(Dict)` 순서는 프로세스마다 다르다. 반지름이 같은 적치원이 둘이면 root 가, 따라서
#    `_build_footprint` 의 중심이 Dict 순서에 걸린다 — C4 가 그 값을 **수락/거부 경계와
#    프롬프트 산문 양쪽**에 올렸으므로 이제 그 비결정성은 판정을 흔든다.
function _build_footprint(env;
        root = root_assembly(env))                                      # B1: 최상위 조립체는 스케줄에서
    fc = Vector{Float64}(get_center(world_staging_disc(env, root))[1:2])  # 감싸는 원의 중심 = root 적치원 중심(세계)
    fR = 0.0                                                          # 감싸는 원의 반지름(0 에서 키워감)
    for aid in keys(env.staging_circles)                                # 모든 적치원을 품도록
        b = world_staging_disc(env, aid)                                # B1: 세계 좌표
        bc = Vector{Float64}(get_center(b)[1:2]); br = Float64(get_radius(b))
        fR = max(fR, norm(bc .- fc) + br)
    end
    for g in root_deposit_goals(env)                                   # 중앙 deposit goal 들도 품도록
        fR = max(fR, norm(Vector{Float64}(g)[1:2] .- fc))
    end
    return (fc, fR)
end

"""
    _find_clear_translation(fc, fR, env; zone_keys, margin, ...) -> Vector{Float64} | nothing

Smallest Δ (ring search out from the current footprint center `fc`) such that the
translated footprint disc `(fc+Δ, fR)` clears EVERY active zone by `margin`. `[0,0]`
if already clear, `nothing` if no spot within `max_rings` (caller falls back).
Mirrors `find_clear_staging_center`'s concentric-ring scan, but on the whole-build disc.
"""
# 감싸는 원(fc,fR)이 모든 구역을 margin 만큼 벗어나게 하는 최소 이동량 Δ 를 동심원 탐색으로 찾음. 이미 깨끗하면 [0,0], 못 찾으면 nothing.
function _find_clear_translation(fc, fR, env;
        zone_keys = collect(keys(RESTRICTION_ZONES[])),
        margin::Float64 = default_robot_radius(),
        ring_step::Float64 = default_robot_radius(),
        n_angles::Int = 24, max_rings::Int = 200)
    _ablation_gate(:_find_clear_translation)   # 존 복구 base ablation(명세 §6 층 3) — 무장·차단 레벨에서만 던진다
    zones = [RESTRICTION_ZONES[][k] for k in zone_keys if haskey(RESTRICTION_ZONES[], k)]  # 활성 제한구역들
    isempty(zones) && return [0.0, 0.0]                  # 구역 없으면 이동 불필요
    # 중심 c 가 모든 구역과 (구역반지름+감싸는반지름+여유) 이상 떨어져 있으면 true(깨끗).
    clear_of(c) = all(norm(c .- Vector{Float64}(get_center(z)[1:2])) >= Float64(get_radius(z)) + fR + margin
                      for z in zones)
    clear_of(fc) && return [0.0, 0.0]                    # 현 위치가 이미 깨끗하면 안 움직임
    for ring in 1:max_rings                              # 안쪽 고리부터 바깥으로
        ρ = ring * ring_step                             # 이번 고리의 반지름
        for k in 0:(n_angles - 1)                        # 고리를 n_angles 등분한 각 방향
            θ = 2π * k / n_angles                        # 해당 각도(라디안)
            c = fc .+ [ρ * cos(θ), ρ * sin(θ)]           # 후보 중심
            clear_of(c) && return c .- fc                # 처음 깨끗한 후보의 이동량(=후보-현재)을 반환
        end
    end
    return nothing                                       # 못 찾으면 nothing(호출자 폴백)
end

"Physical work-goal discs that the unfinished schedule still has to reach."
function _future_goal_discs(env)
    elems = Tuple{Vector{Float64},Float64}[]
    for v in Graphs.vertices(get_graph(env.sched))
        v in env.cache.closed_set && continue
        n = get_node(env.sched, v).node
        matches_template(EntityGo, n) || continue
        c = try
            Vector{Float64}(project_to_2d(global_transform(goal_config(n)).translation))
        catch
            continue
        end
        r = try
            ent = entity(n)
            sn = get_node(env.scene_tree, node_id(ent))
            Float64(get_radius(get_cached_geom(sn, HypersphereKey())))
        catch
            default_robot_radius()
        end
        push!(elems, (c[1:2], max(r, 0.0)))
    end
    return elems
end

"Unfinished physical goals plus non-root staging workspaces."
function _future_work_discs(env)
    elems = _future_goal_discs(env)
    isempty(env.staging_circles) && return elems
    # 정렬한다 (컨트롤러 minor 4): root 선택의 동률 깨기와, 아래 elems 의 **순서**가
    # `_minimum_clear_translation` 의 후보 방향 순서(=동률 시 어느 Δ 를 고르는가)를 정한다.
    _sorted_aids = sort!(collect(keys(env.staging_circles)); by = string)
    root = root_assembly(env)                                 # B1: 최상위 조립체는 스케줄에서
    for aid in _sorted_aids
        aid == root && continue  # the oversized global envelope is not occupied workspace
        ac = _assembly_complete_node(env, aid)
        ac === nothing && continue
        b = world_staging_disc(env, aid)                      # B1: 세계 좌표
        get_vtx(env.sched, node_id(ac)) in env.cache.closed_set && continue
        push!(elems, (Vector{Float64}(get_center(b)[1:2]), Float64(get_radius(b))))
    end
    return elems
end

"Count unfinished physical work discs that overlap any active restriction zone."
function _count_future_work_overlaps(env;
        zone_keys = collect(keys(RESTRICTION_ZONES[])),
        margin::Float64 = 1e-4)
    zones = [RESTRICTION_ZONES[][k] for k in zone_keys
             if haskey(RESTRICTION_ZONES[], k)]
    return count(_future_work_discs(env)) do disc
        c, r = disc
        any(z -> norm(c .- Vector{Float64}(get_center(z)[1:2])) + 1e-9 <
                 Float64(get_radius(z)) + r + margin, zones)
    end
end

"""
    _minimum_clear_translation(elems, zones; margin, n_angles)

Compute a minimum-displacement rigid translation for physical goal discs. Along
each candidate direction, circle exclusions become scalar forbidden intervals;
their union is solved analytically. Displacement therefore scales continuously
with either a small or a large forbid-zone radius, without fixed ring steps.
"""
function _minimum_clear_translation(elems, zones;
        margin::Float64 = 1e-4, n_angles::Int = 96)
    _ablation_gate(:_minimum_clear_translation)   # 존 복구 base ablation(명세 §6 층 3) — 무장·차단 레벨에서만 던진다
    (isempty(zones) || isempty(elems)) && return [0.0, 0.0]
    zc(z) = Vector{Float64}(get_center(z)[1:2])
    clear(Δ) = all(norm((c .+ Δ) .- zc(z)) + 1e-9 >=
                       Float64(get_radius(z)) + r + margin
                       for (c, r) in elems for z in zones)
    clear([0.0, 0.0]) && return [0.0, 0.0]

    dirs = [[cos(2π*k/n_angles), sin(2π*k/n_angles)] for k in 0:(n_angles-1)]
    # Include exact outward normals for overlapping pairs. This gives a tiny
    # zone a tangent-size move instead of rounding up to a search-ring radius.
    for (c, r) in elems, z in zones
        q = c .- zc(z)
        R = Float64(get_radius(z)) + r + margin
        d = norm(q)
        d < R || continue
        push!(dirs, d > 1e-10 ? q ./ d : [1.0, 0.0])
    end

    best, bestnorm = nothing, Inf
    for u in dirs
        intervals = Tuple{Float64,Float64}[]
        for (c, r) in elems, z in zones
            q = c .- zc(z)
            R = Float64(get_radius(z)) + r + margin
            b = dot(q, u)
            disc = b*b - (dot(q, q) - R*R)
            disc <= 0 && continue
            s = sqrt(max(disc, 0.0))
            lo, hi = -b-s, -b+s
            hi >= 0 && push!(intervals, (max(lo, 0.0), hi))
        end
        sort!(intervals; by=first)
        t = 0.0
        for (lo, hi) in intervals
            lo <= t + 1e-10 && t < hi + 1e-10 && (t = hi + 1e-7)
        end
        Δ = t .* u
        if t < bestnorm && clear(Δ)
            best, bestnorm = Δ, t
        end
    end
    return best
end

function _find_min_translation(env;
        zone_keys = collect(keys(RESTRICTION_ZONES[])),
        margin::Float64 = 1e-4, n_angles::Int = 96)
    _ablation_gate(:_find_min_translation)   # 존 복구 base ablation(명세 §6 층 3) — 무장·차단 레벨에서만 던진다
    zones = [RESTRICTION_ZONES[][k] for k in zone_keys if haskey(RESTRICTION_ZONES[], k)]
    return _minimum_clear_translation(_future_work_discs(env), zones;
                                      margin=margin, n_angles=n_angles)
end

"""
    _count_goals_in_nav_band(env; zone_keys, buffer) -> Int

**진단 전용**(로그에만 쓴다). 채점은 안 막혔다고 보지만 주행 계획기가 부푼 원 안이라고 보는
미완 이동 목표의 수 — `r_zone + r_agent <= d < r_zone + r_agent + buffer`. 이것이 0 이 아니면
`translated` 뒤에도 로봇이 원 가장자리에서 기다릴 수 있다(2026-09-21 실측 기전).
"""
function _count_goals_in_nav_band(env; zone_keys = collect(keys(RESTRICTION_ZONES[])),
        buffer::Float64 = Float64(staging_buffer_radius()))
    zones = [RESTRICTION_ZONES[][k] for k in zone_keys if haskey(RESTRICTION_ZONES[], k)]
    isempty(zones) && return 0
    return count(_nav_goal_targets(env)) do t
        any(zones) do z
            d = norm(t.goal .- Vector{Float64}(get_center(z)[1:2]))
            R = Float64(get_radius(z)) + t.radius
            R <= d < R + buffer
        end
    end
end
