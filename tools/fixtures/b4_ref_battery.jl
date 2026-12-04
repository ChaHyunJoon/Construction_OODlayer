function b4_ref_battery!(env)
    r = event_target()
    r === nothing && return (; status = :no_target)
    cands = [id for s in spares(env) for id in s.ids if !any(e -> e.robot == id, errands(env))]
    isempty(cands) && return (; status = :no_spare)
    p = robot_pos(env, r)
    c = first(sort(cands; by = id -> (sum(abs2, robot_pos(env, id) .- p), string(id))))
    return apply!(env; changes = [start_errand(c, [goto(r), wait_until(e -> in_reach(e, c, r)), act(e -> [swap_battery(c, r)])])])
end
