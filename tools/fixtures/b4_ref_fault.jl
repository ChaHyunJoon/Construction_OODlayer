function b4_ref_fault!(env)
    r = event_target()
    r === nothing && return (; status = :no_target)
    p = robot_pos(env, r)
    busy = [e.robot for e in errands(env)]
    sp = sort([(id, s.slot[i]) for s in spares(env) for (i, id) in enumerate(s.ids) if !(id in busy) && s.slot[i] !== nothing];
              by = x -> (sum(abs2, robot_pos(env, first(x)) .- p), string(first(x))))
    isempty(sp) && return (; status = :no_spare)
    c = first(sp[1])
    changes = [start_errand(c, [goto(r), act(e -> [swap_body(c, r)])])]
    if length(sp) >= 2
        c2, slot = sp[2]
        d = slot .- p
        drop = slot .- 1.0 .* d ./ sqrt(sum(abs2, d))
        push!(changes, start_errand(c2, [wait_until(e -> any(x -> x.id == c && x.faulted, robots(e))),
                                         goto(c), act(e -> [tow_robot(c2, c)]),
                                         goto(drop), act(e -> [drop_tow(c2)])]))
    end
    return apply!(env; changes = changes)
end
