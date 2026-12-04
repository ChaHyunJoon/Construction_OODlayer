# recovery-observation/2 — /1 의 칸에 **더하기만** 한다 (설계 2026-10-06 §4, B부). /1 의 칸은 뜻도 값도 그대로다.
#
# 늘어난 것: 시계(스텝·sim 시간) · 구역별 피해 · 목표마다 막힘 상태와 막는 구역 · 작업의 필수 여부와 막힘 ·
# 배정 관계 · 현장의 완료/구역 겹침 · 로봇의 구역·팀·견인·몸체·화물 금지 · 진행 중 복구의 단계와 남은 예산 ·
# 최근 끝난 복구 · 전역 요약 · 초점 묶음. 사고 종류별 전용 칸은 없다 — 구역은 제약의 한 종류로 적힌다.
#
# 경로 검사(목표마다 격자 채우기)는 구역이 있을 때만 켠다. 구역이 없으면 끊길 수 없다(이 검사는 구역만 장애물로 본다).
# 상한 시간을 넘기면 남은 목표는 "unmeasured" 로 남는다. 든 시간은 `coverage.path_check` 에 적는다.
# 쓰지 않는 값(설계 §4.4): 옛 "조립 시작" 판정 위의 값, 구역 진단의 평결·이동량, 구역 수명, 돌아가는 비용.
# observation.jl 다음에 include 한다. 읽기만 한다.
using LinearAlgebra: norm

const RECOVERY_OBSERVATION_SCHEMA_2 = "recovery-observation/2"
const OBS2_PATH_BUDGET_S = 30.0     # 경로 검사에 쓰는 wall 상한(결정 한 번). 시험용 세계 실측: 목표 117개에 5초 남짓
const OBS2_RECENT_RESULTS = 5

_obs2_target(t) = t === nothing ? nothing : t isa CB.AbstractID ? string(t) : Float64[t[1], t[2]]
_obs2_xy(env, t) = t isa CB.AbstractID ? CB.robot_pos(env, t) : Float64[t[1], t[2]]

# `base` 는 방금 만든 /1 관측(호출자가 /1 파일을 따로 남길 때 다시 재지 않으려고 넘긴다). 그 Dict 를 고쳐서 돌려준다.
function observe_recovery2(env, context::AbstractDict = Dict{String,Any}(); base = observe_recovery(env, context))
    obs = base
    cov = obs["coverage"]
    obs["schema"] = RECOVERY_OBSERVATION_SCHEMA_2
    k = Int(CB.SIM_STEP[]); rr = Float64(CB.default_robot_radius())
    copies = isdefined(Main, :RECOVERY_PLAN_COPIES) ? getfield(Main, :RECOVERY_PLAN_COPIES) : nothing
    plan_of(id) = copies === nothing ? nothing : get(copies, id, nothing)
    cov["plan_copies"] = copies === nothing ? "off (계획 해석기가 안 실렸다 — plan_hash 는 null)" : "interpreter"

    # ---- 시계 ----
    obs["clock"]["step"] = k
    if obs["clock"]["sim_time"] === nothing
        obs["clock"]["sim_time"] = try Float64(CB.sim_time(env.dt)) catch e
            cov["sim_time"] = "failed: $(sprint(showerror, e))"; nothing end
        obs["clock"]["sim_time"] === nothing || (cov["sim_time"] = "engine")
    end

    # ---- 구역과 목표: 덮임(닫힌 식) → 구역이 있으면 경로(격자) ----
    zs = sort!(collect(CB.RESTRICTION_ZONES[]); by = p -> string(first(p)))
    zc(z) = Vector{Float64}(CB.get_center(z)[1:2]); zr(z) = Float64(CB.get_radius(z))
    zall = [last(p) for p in zs]
    cell = max(0.5 * rr, 1e-3)
    navs = CB.nav_goals(env)
    status = Dict{Int,String}(); by = Dict{Int,Vector{String}}(); trapped = Set{Int}()
    t0 = time(); n_path = 0
    for g in navs
        eng = [string(zk) for (zk, z) in zs if CB.goal_engulfed(g.goal, g.radius, [z])]
        if !isempty(eng)
            status[g.vtx] = "engulfed"; by[g.vtx] = eng
        elseif isempty(zs)
            status[g.vtx] = "open"
        elseif time() - t0 > OBS2_PATH_BUDGET_S
            status[g.vtx] = "unmeasured"
        else
            n_path += 1
            st = CB.free_space_status(g.from, g.goal, zall, g.radius; cell = cell)
            st === :agent_trapped && push!(trapped, g.vtx)          # 갇힌 것은 움직이는 쪽이다 — 목표는 열려 있다
            status[g.vtx] = st === :engulfed ? "engulfed" : st === :disconnected ? "disconnected" : "open"
            if status[g.vtx] != "open"                               # 어느 구역이 막는가: 구역 하나씩 다시 잰다
                one = length(zs) == 1 ? [string(first(zs[1]))] :
                      [string(zk) for (zk, z) in zs if CB.free_space_status(g.from, g.goal, [z], g.radius; cell = cell) === st]
                by[g.vtx] = isempty(one) ? [string(first(p)) for p in zs] : one     # 하나로는 안 막힌다 = 합쳐서 막는다
            end
        end
    end
    path_wall = time() - t0
    n_unmeasured = count(==("unmeasured"), values(status))
    cov["path_check"] = isempty(zs) ? "not applicable (구역 없음 — 끊길 수 없다)" :
        Dict{String,Any}("wall_s" => path_wall, "goals" => length(navs), "goals_path_checked" => n_path,
                         "goals_unmeasured" => n_unmeasured, "budget_s" => OBS2_PATH_BUDGET_S, "cell" => cell,
                         "limits" => "구역만 장애물로 본다(로봇·현장은 아니다). 격자보다 좁은 틈은 열린 것으로 읽힐 수 있다. 돌아가는 길이는 재지 않는다")
    cov["path_blockage"] = isempty(zs) ? "not applicable (구역 없음)" : n_unmeasured == 0 ? "measured" : "partial (상한 시간 초과)"
    blocked = sort!([v for (v, s) in status if s in ("engulfed", "disconnected")])
    for (i, g) in enumerate(navs)        # /1 의 nav_relations 와 같은 순서(둘 다 CB.nav_goals)
        r = obs["nav_relations"][i]
        r["kind"] = string(g.kind); r["status"] = status[g.vtx]; r["blocked_by"] = get(by, g.vtx, String[])
        r["mover_in_zone"] = g.vtx in trapped
    end

    # ---- 작업: 완주에 필수인가 · 막혔는가 · 막힌 것을 기다리는가 ----
    cl = try CB._downstream_closure(env, blocked) catch e
        cov["downstream"] = "failed: $(sprint(showerror, e))"; nothing end
    required = try
        seen = Set{Int}(CB._project_completion_vtxs(env)); stack = collect(seen)
        while !isempty(stack)
            for u in CB.basis_predecessors(env, pop!(stack)); u in seen || (push!(seen, u); push!(stack, u)); end
        end
        seen
    catch e
        cov["completion_requirements"] = "failed: $(sprint(showerror, e))"; nothing
    end
    required === nothing || (cov["completion_requirements"] = "measured (완료 노드의 조상)")
    bset = Set(blocked)
    for t in obs["tasks"]
        v = t["id"]
        t["required"] = required === nothing ? nothing : v in required
        t["blocked"] = v in bset
        t["waits_on_blocked"] = cl === nothing ? nothing : (!t["closed"] && v in cl.seen && !(v in bset))
    end
    obs["assignment_edges"] = [e for e in obs["edges"] if CB.basis_assignment_edge(env, e[1], e[2])]

    # ---- 구역 · 현장 · 로봇 ----
    robots = CB.robots(env)
    inzone(pos, rad) = [string(zk) for (zk, z) in zs if norm(pos .- zc(z)) < zr(z) + rad]
    site_of = Dict(g.vtx => (g.site === nothing ? nothing : string(g.site)) for g in navs)
    as = CB.assemblies(env)
    for (i, a) in enumerate(as)          # /1 의 sites 와 같은 순서(둘 다 CB.assemblies)
        s = obs["sites"][i]
        s["done"] = a.done
        s["overlaps_zone"] = inzone(a.site, a.radius)
        s["blocked_goals"] = count(v -> site_of[v] == s["id"], blocked)
    end
    teams = CB.teams(env)
    tow = CB.TOW_LINKS[]; towed_by = Dict(v => c for (c, v) in tow)
    for (i, r) in enumerate(robots)      # /1 의 resources 와 같은 순서(둘 다 CB.robots)
        x = obs["resources"][i]
        body = CB.robot_body(env, r.id)
        x["body_radius"] = body.radius
        x["in_zone"] = inzone(body.center, body.radius)
        x["teams"] = [Dict{String,Any}("cargo" => string(t.cargo), "stage" => string(t.stage), "members" => length(t.members))
                      for t in teams if t.stage !== :future && r.id in t.members]     # 지금 묶여 있는 팀·화물
        x["towing"] = haskey(tow, r.id) ? string(tow[r.id]) : nothing
        x["towed_by"] = haskey(towed_by, r.id) ? string(towed_by[r.id]) : nothing
        x["cargo_ban"] = get(CB.STANDING_CARGO_BANS[], r.id, nothing)
    end
    for (i, (zk, z)) in enumerate(zs)    # /1 의 zones 와 같은 순서(둘 다 열쇠 글자순)
        zo = obs["zones"][i]; id = string(zk)
        zo["engulfed_goals"] = count(v -> status[v] == "engulfed" && id in by[v], blocked)
        zo["disconnected_goals"] = count(v -> status[v] == "disconnected" && id in by[v], blocked)
        zo["robots_inside"] = [x["id"] for x in obs["resources"] if id in x["in_zone"]]
        zo["sites_overlapped"] = [s["id"] for s in obs["sites"] if id in s["overlaps_zone"]]
    end

    # ---- 진행 중 복구 · 최근 결과 ----
    obs["pending_recovery"] = [begin
            s = e.steps[e.index]; running = e.status === :running
            tgt = s.kind === :goto ? s.target : e.station
            pc = plan_of(e.id)
            Dict{String,Any}("errand_id" => e.id, "actor" => string(r), "status" => string(e.status),
                "step_index" => e.index, "step_count" => length(e.steps), "step_kind" => string(s.kind),
                "target" => _obs2_target(tgt),
                "distance_to_target" => (running && tgt !== nothing) ? norm(CB.robot_pos(env, r) .- _obs2_xy(env, tgt)) : nothing,
                # 아직 한 스텝도 안 돈 심부름은 시계가 0 이다 — 예산이 통째로 남아 있다
                "step_budget_left" => running ? s.max_steps - (e.entered == 0 ? 0 : k - e.entered) : nothing,
                "total_budget_left" => running ? e.deadline - (e.started == 0 ? 0 : k - e.started) : nothing,
                "return_budget_left" => e.status === :returning ? CB.RETURN_MAX_STEPS - (k - e.entered) : nothing,
                "event" => e.event === nothing ? nothing : string(e.event),
                "plan_hash" => pc === nothing ? nothing : pc["plan_hash"],
                "plan_errand_no" => pc === nothing ? nothing : pc["plan_errand_no"],
                "decision_index" => pc === nothing ? nothing : pc["decision_index"])
        end for (r, e) in sort!(collect(CB.ERRANDS[]); by = p -> string(first(p)))]
    cov["pending_execution"] = "measured (심부름마다 단계·남은 예산·대상)"
    res = CB.errand_results(env)
    obs["recent_results"] = [begin
            pc = plan_of(x.id)
            Dict{String,Any}("errand_id" => x.id, "actor" => string(x.robot), "outcome" => string(x.outcome), "why" => x.why,
                "event" => x.event === nothing ? nothing : string(x.event), "step_index" => x.step_index, "ended_step" => x.ended,
                "plan_hash" => pc === nothing ? nothing : pc["plan_hash"])
        end for x in res[max(1, length(res) - OBS2_RECENT_RESULTS + 1):end]]

    # ---- 전역 ----
    g = obs["global"]
    fleet = [(r, obs["resources"][i]) for (i, r) in enumerate(robots) if r.role === :fleet]
    g["engulfed_goals"] = count(==("engulfed"), values(status))
    g["disconnected_goals"] = isempty(zs) ? 0 : count(==("disconnected"), values(status))
    g["unmeasured_goals"] = n_unmeasured
    g["nav_goals"] = length(navs)
    g["downstream_stalled"] = cl === nothing ? nothing : (isempty(blocked) ? 0 : cl.n_unfinished)
    # 완주가 막혔는가: 막힌 목표 뒤에 완료 노드가 있으면 예. 없는데 못 잰 목표가 남았으면 "안 잼"(null).
    g["completion_blocked_now"] = cl === nothing ? nothing : cl.n_completion_blocked >= 1 ? true : n_unmeasured > 0 ? nothing : false
    g["required_open"] = required === nothing ? nothing : count(t -> t["required"] === true && !t["closed"], obs["tasks"])
    g["required_blocked"] = (required === nothing || cl === nothing) ? nothing :
        count(t -> t["required"] === true && !t["closed"] && t["id"] in cl.seen, obs["tasks"])
    g["robots_in_zone"] = count(x -> !isempty(x["in_zone"]), obs["resources"])
    g["min_zone_clearance"] = (isempty(zs) || isempty(fleet)) ? nothing :
        minimum(norm(r.pos .- zc(z)) - zr(z) - x["body_radius"] for (r, x) in fleet for (_, z) in zs)
    g["build_area_radius"] = CB.build_area(env).radius
    g["robot_radius"] = rr
    g["pending_recoveries"] = length(obs["pending_recovery"])

    # ---- 초점 묶음: 이번 사고가 건드린 것(사고 이름이 아니다). /1 의 `focus`(로봇 id 또는 null)는 그대로 둔다 ----
    fr = obs["focus"]
    fz = get(context, "focus_zone", nothing)
    fzs = fz !== nothing ? [string(fz)] : String[z for x in obs["resources"] if x["id"] == fr for z in x["in_zone"]]
    ftasks = fr !== nothing ? [t["id"] for t in obs["tasks"] if !t["closed"] && fr in t["owners"]] :
             [v for v in blocked if any(z -> z in by[v], fzs)]
    fsites = sort!(unique!([site_of[v] for v in ftasks if get(site_of, v, nothing) !== nothing]))
    obs["focus_set"] = Dict{String,Any}("robots" => fr === nothing ? String[] : [fr], "zones" => fzs,
                                        "sites" => fsites, "tasks" => ftasks)
    return obs
end
