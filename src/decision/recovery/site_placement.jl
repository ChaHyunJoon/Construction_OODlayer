# site_placement/1 — 현장들을 옮길 자리를 가까운 곳부터 찾는 엔진 쪽 부품 (설계 2026-10-06 §3.5). 읽기만 한다.
#
# 틀은 이것을 이름과 인자로 부른다(`"grounder": "site_placement/1"`). 탐색 순서·검사는 여기 하나에 있고 틀에는 없다.
# 규칙: 큰 현장부터, 제자리(고리 0)에서 시작해 고리를 넓혀 가며 고리마다 `ring_points` 방향을 본다. 그 현장 안에 설계된
# 작은 현장은 같은 이동량으로 함께 옮긴다. 자리 하나의 검사는 엔진의 `CB.site_clear`(작업 구역 안 · 구역과의 여유 ·
# 다른 현장·다른 현장의 목표와의 여유 · 옮긴 뒤 자기 목표가 안 막힘)이고, 앞에서 정한 자리를 본 채로 다음 현장을 찾는다.
# 처음 통과한 자리가 답이다(최소 이동을 증명하지 않는다). 사람이 쓴 구역 기준 해법(tools/fixtures/b4_ref_zone.jl)과
# 같은 순서·같은 식이다 — 자체 시험이 같은 자리를 내는지 본다.
const SITE_PLACEMENT_BUDGET_S = 300.0

"""
    site_placement_1(env, sites; step_site_radii, ring_points, max_rings, take = 1, budget_s) ->
        (status, alternatives, wall_s, candidates_checked)

`sites` 는 옮기려는 현장 id 목록. `status`: `:found` · `:no_site`(상한 고리까지 통과한 자리가 없다) ·
`:budget_exceeded`(시간 상한에 걸림 — 못 찾은 것과 다르다). `alternatives` 는 자리 배치 후보(최대 `take` 개)이고
후보 하나는 `[(site = id, position = [x, y]), …]`(id 글자순, 함께 옮기는 안쪽 현장 포함)이다.
j 번째 후보는 가장 큰 현장에 j 번째로 통과한 자리를 쓰고 나머지는 처음 통과한 자리를 쓴다.
"""
function site_placement_1(env, sites; step_site_radii::Real, ring_points::Integer, max_rings::Integer,
                          take::Integer = 1, budget_s::Real = SITE_PLACEMENT_BUDGET_S)
    as = CB.assemblies(env); want = Set(string.(sites))
    inside(a) = [x for x in as if x.id != a.id && !x.started && !x.done && !x.is_root && x.radius < a.radius &&
                 sqrt(sum(abs2, x.site .- a.site)) < a.radius + x.radius - 1e-9]
    t0 = time(); n = 0; over = false
    function find_sites(a, with, skip)
        grp = vcat(a, [x for x in inside(a) if !haskey(with, x.id)])
        for ring in 0:max_rings, k in 0:(ring == 0 ? 0 : ring_points - 1)
            time() - t0 > budget_s && (over = true; return nothing)
            delta = ring * step_site_radii * a.radius .* [cos(2pi * k / ring_points), sin(2pi * k / ring_points)]
            cand = merge(with, Dict{CB.AbstractID,Vector{Float64}}(x.id => x.site .+ delta for x in grp))
            n += 1
            all(x -> CB.site_clear(env, x.id, cand[x.id]; with = cand).ok, grp) || continue
            skip == 0 && return cand
            skip -= 1
        end
        return nothing
    end
    order = sort([a for a in as if string(a.id) in want]; by = x -> (-x.radius, string(x.id)))
    alts = Vector{Any}()
    for j in 0:(take - 1)
        with = Dict{CB.AbstractID,Vector{Float64}}(); ok = true
        for (i, a) in enumerate(order)
            haskey(with, a.id) && continue
            found = find_sites(a, with, i == 1 ? j : 0)
            found === nothing && (ok = false; break)
            with = found
        end
        ok || break
        push!(alts, [(site = id, position = xy) for (id, xy) in sort(collect(with); by = q -> string(first(q)))])
    end
    return (status = !isempty(alts) ? :found : over ? :budget_exceeded : :no_site, alternatives = alts,
            wall_s = time() - t0, candidates_checked = n)
end
