# recovery-observation/1 — 결정 시점의 세계를 **읽기만** 해서 적는다 (계획 2026-10-05 §4, P1).
#
# `observe_recovery(env, context)` 는 사건 종류를 인자로 받지 않는다. 사건 이름·시드·원본 ID 는
# `metadata` 에만 실리고 학습 입력에서 빠진다(`features.py` 가 `metadata` 를 읽지 않는다).
# `focus` 는 "계획이 손대려는 자원"이다 — 사건 이름이 아니라 후보 계획의 인자다.
#
# 정당화 규칙(사용자 원칙 4): 여기 실린 필드는 J(완주·시간·에너지) 또는 전이에 영향을 주는 것만이다.
# 근거 표는 `observation_field_sources.json`.
#
# 못 잰 값은 0 이 아니라 `nothing`(null) 이고 `coverage` 에 이유를 남긴다.
# 이 파일은 `ConstructionBots` 를 `CB` 로 부르는 스크립트(render_demo.jl)가 최상위에서 include 한다.

const RECOVERY_OBSERVATION_SCHEMA = "recovery-observation/1"

function observe_recovery(env, context::AbstractDict = Dict{String,Any}())
    cov = Dict{String,Any}()
    rs = CB.robots(env)
    prog = CB.progress(env)
    spare_stock(id) = try CB.is_spare(id) ? CB.spare_batteries(id) : nothing catch; nothing end
    resources = [Dict{String,Any}(
        "id" => string(r.id), "position" => r.pos, "soc" => r.soc, "faulted" => r.faulted,
        "banned" => r.banned, "role" => string(r.role), "stage" => string(r.stage),
        "pending_work" => CB.pending_work(env, r.id), "spare_batteries" => spare_stock(r.id),
        "errand" => r.errand === nothing ? nothing : string(r.errand)) for r in rs]
    tasks = [let n = CB.basis_node(env, v)
                 Dict{String,Any}("id" => v, "operation" => string(nameof(typeof(n))),
                     "closed" => v in env.cache.closed_set, "active" => v in env.cache.active_set,
                     "owners" => sort!(string.(CB._responsible_robots(n))))
             end for v in sort!(CB.basis_vertices(env))]
    sites = [Dict{String,Any}("id" => string(a.id), "position" => a.site, "radius" => a.radius,
                 "started" => a.started, "movable" => a.movable, "root" => a.is_root)
             for a in CB.assemblies(env)]
    navs = [Dict{String,Any}("task" => g.vtx, "site" => string(g.site), "from" => g.from,
                "goal" => g.goal, "body_radius" => g.radius) for g in CB.nav_goals(env)]
    zs = [Dict{String,Any}("id" => string(z.key), "center" => z.center, "radius" => z.radius)
          for z in CB.zones(env)]
    # goal engulfment 만 잰다. 경로 차단은 재지 않았으므로 "열림" 이 아니라 미측정이다.
    blk = try CB.zone_blockage(env; check_paths = false) catch e
        cov["zone_blockage"] = "failed: $(sprint(showerror, e))"; nothing end
    cov["path_blockage"] = "unmeasured (check_paths=false)"
    energy = try CB.battery_report().total_energy_J catch e
        cov["energy_so_far_J"] = "failed: $(sprint(showerror, e))"; nothing end
    cov["sim_time"] = haskey(context, "sim_time") ? "context" : "missing (호출자가 안 줌)"
    cov["completion_requirements"] = "unsupported (required sink 구분을 아직 안 읽는다)"
    cov["pending_execution"] = "partial (errand status 문자열만)"
    fleet = filter(r -> r.role == :fleet, rs)
    return Dict{String,Any}(
        "schema" => RECOVERY_OBSERVATION_SCHEMA,
        "tasks" => tasks,
        "edges" => sort!(CB.basis_edges(env)),
        "resources" => resources,
        "sites" => sites,
        "nav_relations" => navs,
        "zones" => zs,
        "global" => Dict{String,Any}(
            "closed" => prog.closed, "total" => prog.total,
            "active_tasks" => length(env.cache.active_set),
            "fleet_count" => length(fleet),
            "usable_fleet" => count(r -> !r.banned && !r.faulted, fleet),
            "spare_count" => count(r -> r.role == :spare, rs),
            "blocked_goals" => blk === nothing ? nothing : blk.n_blocked,
            "completion_blocked" => blk === nothing ? nothing : blk.n_completion_blocked),
        "clock" => Dict{String,Any}("sim_time" => get(context, "sim_time", nothing),
                                    "energy_so_far_J" => energy),
        "focus" => get(context, "focus", nothing),      # 후보 계획이 손대려는 자원 id (없으면 null)
        "coverage" => cov,
        "metadata" => get(context, "metadata", Dict{String,Any}()))
end
