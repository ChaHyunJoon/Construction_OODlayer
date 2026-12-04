# Atomic composition interface: BASIS_NAMES are primitives, BASIS_EXECUTORS run
# their records, and TOOL_NAMES preserves the older completed-tool interface.
include("stores.jl")
include("views.jl")
include("fingerprint.jl")
include("apply.jl")
include("errands.jl")
include("changes.jl")
include("atomic.jl")
# Compatibility tools remain callable by existing code, but are not primitives
# offered to the model in the atomic composition experiment.
const TOOL_NAMES = Symbol[
    :robots, :robot_pos, :event_target, :zones, :build_area, :assemblies, :blocked_assemblies, :zone_facts,
    :pending_work, :teams, :spares, :errands, :errand_results, :progress,
    :nearest_spare, :in_reach,
    :cargo_ban, :lift_cargo_ban, :ban_robot, :unban_robot, :release_work, :activate_spare, :move_site, :swap_battery,
    :start_errand, :cancel_errand, :goto, :wait_until, :act, :tow_robot, :drop_tow, :swap_body,
    :blocked_goals, :site_clear, :apply!,
]
# 2026-10-02 사용자 결정: 고르거나 판정하던 여섯 보기(nearest_spare · in_reach · blocked_assemblies · blocked_goals ·
#   zone_facts · site_clear)는 basis 에서 뺐다 — 함수는 남지만(시험·엔진이 쓴다) 모델에게는 안 보인다. 그 자리는
#   한 가지 사실만 읽는 넷(robot_radius · robot_body · nav_goals · path_status)이 채운다.
const VIEW_BASIS_NAMES = Symbol[
    :robots, :robot_pos, :robot_radius, :robot_body, :event_target, :zones, :build_area, :assemblies,
    :nav_goals, :path_status,
    :pending_work, :teams, :spares, :errands, :errand_results, :progress,
]
const BASIS_NAMES = vcat(VIEW_BASIS_NAMES, ATOMIC_BASIS_NAMES)
const BASIS_EXECUTORS = Symbol[:apply!]
const COMPOSITE_TOOL_NAMES = setdiff(TOOL_NAMES, vcat(VIEW_BASIS_NAMES, BASIS_EXECUTORS))
export robots, robot_pos, robot_radius, robot_body, nav_goals, path_status, event_target, zones, build_area, assemblies, blocked_assemblies, pending_work, teams, spares,
       progress, nearest_spare, in_reach,
       BasisChange, apply!, cargo_ban, lift_cargo_ban, ban_robot, unban_robot, release_work, activate_spare, move_site, blocked_goals, site_clear, swap_battery,
       errands, errand_results, start_errand, cancel_errand, goto, wait_until, act, tow_robot, drop_tow, swap_body, errand_step!
