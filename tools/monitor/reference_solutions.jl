# tools/monitor/reference_solutions.jl — 사람 기준 해법 (B2 spec §8). **기초 도구만** 쓴다(test/b2_reference.jl [1]·[2]).
# 사람이 쓴 것이라 사건 종류를 안다. 탐색(자리 찾기)은 여기 사람이 쓴다 — basis 에는 없다(D1).
const _CBR = ConstructionBots
_ref_no(why) = (status = :rejected, why = [why], resolve = :none)

function reference_fault!(env)
    r = _CBR.event_target()
    r === nothing && return _ref_no("no event target")
    p = _CBR.robot_pos(env, r)
    busy = [e.robot for e in _CBR.errands(env)]
    sp = sort([(id, s.slot[i]) for s in _CBR.spares(env) for (i, id) in enumerate(s.ids) if !(id in busy) && s.slot[i] !== nothing];
              by = x -> (sum(abs2, _CBR.robot_pos(env, first(x)) .- p), string(first(x))))
    isempty(sp) && return _ref_no("no pooled spare")
    c = first(sp[1])
    # 예비 하나가 가서 몸체를 맞바꾼다 — 고장 로봇의 팀 자리·쥔 화물·남은 배정은 그대로 이어진다(어느 단계에서 고장 났든).
    changes = [_CBR.start_errand(c, [_CBR.goto(r), _CBR.act(e -> [_CBR.swap_body(c, r)])])]
    # 맞바꾼 뒤 그 옆에 남는 죽은 몸체(이제 c)를 다른 예비가 끌고 가 치운다. 치울 자리 = 그 예비의 창고 자리 1.0 앞.
    if length(sp) >= 2
        c2, slot = sp[2]
        d = slot .- p
        drop = slot .- 1.0 .* d ./ sqrt(sum(abs2, d))
        push!(changes, _CBR.start_errand(c2, [_CBR.wait_until(e -> any(x -> x.id == c && x.faulted, _CBR.robots(e))),
                                              _CBR.goto(c), _CBR.act(e -> [_CBR.tow_robot(c2, c)]),
                                              _CBR.goto(drop), _CBR.act(e -> [_CBR.drop_tow(c2)])]))
    end
    return _CBR.apply!(env; changes = changes)
end

function reference_battery!(env; skip = _CBR.AbstractID[])
    r = _CBR.event_target()
    r === nothing && return _ref_no("no event target")
    cands = [(s, id) for s in _CBR.spares(env) for id in s.ids
             if !(id in skip) && !any(e -> e.robot == id, _CBR.errands(env))]
    isempty(cands) && return _ref_no("no pooled spare")
    p = _CBR.robot_pos(env, r)
    c = last(first(sort(cands; by = x -> (sum(abs2, _CBR.robot_pos(env, last(x)) .- p), string(last(x))))))
    steps = [_CBR.goto(r), _CBR.wait_until(e -> _CBR.in_reach(e, c, r)), _CBR.act(e -> [_CBR.swap_battery(c, r)])]
    return _CBR.apply!(env; changes = [_CBR.start_errand(c, steps)])
end

"a 의 원과 겹치는 더 작은 현장(하위 현장) 중 아직 옮길 수 있는 것 — 부모를 옮길 때 같은 만큼 함께 옮겨야 설계된 배치가 유지된다."
_ref_inside(as, a) = [x for x in as if x.id != a.id && !x.started && !x.done && !x.is_root && x.radius < a.radius &&
                      sqrt(sum(abs2, x.site .- a.site)) < a.radius + x.radius - 1e-9]

"사람이 쓴 자리 찾기: 고리를 넓혀 가며, a 와 그 하위 현장들을 같은 Δ 로 옮긴 배치가 전부 `site_clear` 를 통과하는 첫 Δ."
function _ref_find_sites(env, as, a, with)
    grp = vcat(a, [x for x in _ref_inside(as, a) if !haskey(with, x.id)])
    for ring in 0:300, k in 0:(ring == 0 ? 0 : 23)
        Δ = ring * 0.1 * a.radius .* [cos(2π * k / 24), sin(2π * k / 24)]
        cand = merge(with, Dict{_CBR.AbstractID,Vector{Float64}}(x.id => x.site .+ Δ for x in grp))
        all(x -> _CBR.site_clear(env, x.id, cand[x.id]; with = cand).ok, grp) && return cand
    end
    return nothing
end

function reference_zone!(env)
    goals = _CBR.blocked_goals(env)
    isempty(goals) && return _ref_no("no blocked goal")
    stuck = [g for g in goals if !g.movable]
    isempty(stuck) || return _ref_no("unsupported: $(length(stuck)) blocked goals are not on a movable site (root, started, or free-standing)")
    as = _CBR.assemblies(env)
    with = Dict{_CBR.AbstractID,Vector{Float64}}()
    blocked = [only(x for x in as if x.id == aid) for aid in unique([g.site for g in goals])]
    for a in sort(blocked; by = x -> (-x.radius, string(x.id)))        # 큰(부모) 현장부터 — 하위 현장은 그때 함께 잡힌다
        haskey(with, a.id) && continue
        found = _ref_find_sites(env, as, a, with)
        found === nothing && return _ref_no("no clear site for $(a.id)")
        with = found
    end
    changes = [_CBR.move_site(id, xy) for (id, xy) in sort(collect(with); by = p -> string(first(p)))]
    return _CBR.apply!(env; changes = changes)
end

"심부름이 실패·시간 초과로 끝났을 때의 재결정: 그 예비를 빼고 한 번 더 보낸다(사건당 한 번)."
function reference_errand_failed!(env, result)
    result.event === nothing && return nothing
    count(x -> x.event == result.event && x.outcome !== :done, _CBR.errand_results(env)) > 1 && return nothing
    r = reference_battery!(env; skip = [result.robot])
    println("[reference] errand_retry after id=", result.id, " status=", r.status,
            isempty(r.why) ? "" : " why=" * join(r.why, " | "))
    return nothing
end

function reference_solve!(env, truth)
    tgt = _CBR.event_target()
    stage = tgt === nothing ? :none : only(x.stage for x in _CBR.robots(env) if x.id == tgt)
    h0 = _CBR.world_hash(env); n0 = length(_CBR.APPLY_LOG[])
    r = truth isa _CBR.FaultTruth   ? reference_fault!(env) :
        truth isa _CBR.BatteryTruth ? reference_battery!(env) :
        truth isa _CBR.ZoneTruth    ? reference_zone!(env) : _ref_no("unknown truth $(typeof(truth))")
    off = _CBR.off_apply_writes(h0, _CBR.APPLY_LOG[][n0+1:end], _CBR.world_hash(env))
    println("[reference] ", nameof(typeof(truth)), " stage=", stage, " status=", r.status,
            " resolve=", r.resolve, " off_apply=", off, " residual=", length(_CBR.blocked_goals(env)),
            isempty(r.why) ? "" : " why=" * join(r.why, " | "))
    return r
end
