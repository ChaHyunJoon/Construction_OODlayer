# src/basis/stores.jl — B2 세계 저장소 (spec §6.2–6.4). 쓰는 곳은 changes.jl / errands.jl / apply.jl 뿐이다.
"로봇 사용 금지 집합(운영 규칙). 고장 집합(`FAULTED_ROBOTS`)과 별개다(spec F4)."
const ROBOT_BANS = Ref(Set{AbstractID}())
"예비 로봇이 들고 있는 여분 배터리 수. 키가 없으면 1(등록 시 값)."
const SPARE_BATTERIES = Ref(Dict{AbstractID,Int}())
"진행 중 심부름: 로봇 id → `Errand`(errands.jl). 이 표에 있는 동안 심부름이 그 로봇의 제어권을 갖는다."
const ERRANDS = Ref(Dict{AbstractID,Any}())
"끝난 심부름의 결과(원 사건과 이어진다)."
const ERRAND_RESULTS = Ref(NamedTuple[])
"`apply!` 호출별 결과 기록."
const APPLY_LOG = Ref(NamedTuple[])
"견인줄: 견인 로봇(심부름 중인 예비) → 끌려가는 고장 로봇. 줄이 걸린 동안 고장 로봇은 견인 로봇 뒤를 따라온다(errands.jl `_tow_step!`)."
const TOW_LINKS = Ref(Dict{AbstractID,AbstractID}())
spare_batteries(rid) = get(SPARE_BATTERIES[], rid, 1)
reset_basis_stores!() = (empty!(ROBOT_BANS[]); empty!(SPARE_BATTERIES[]); empty!(ERRANDS[]);
                         empty!(ERRAND_RESULTS[]); empty!(APPLY_LOG[]); empty!(TOW_LINKS[]);
                         ERRAND_SEQ[] = 0; empty!(ERRAND_STATS[]); nothing)
"""
배터리 함대(navigator 는 런타임 include 다 — 안 실렸거나 회계가 꺼졌으면 `nothing`).
상자를 **호출할 때마다** 바인딩에서 읽는다(`invokelatest`): navigator 를 다시 include 하면 `const BATTERY_FLEET` 가 새 상자로
바뀌는데, `BATTERY_FLEET[]` 라고 적으면 컴파일된 코드가 옛 상자를 붙잡아 옛 세계의 배터리를 읽고, 그 상자가 수거되면
프로세스가 죽는다(2026-10-01 실측: 스위트에서 세그폴트, `test/b2_views.jl [9]`).
"""
_fleet() = isdefined(@__MODULE__, :BATTERY_FLEET) ? Base.invokelatest(getglobal, @__MODULE__, :BATTERY_FLEET)[] : nothing
"정점 v 가 MILP 의 새 배정 간선 출발점이 될 수 없는가: 금지 로봇·고장 로봇·풀의 예비인 RobotGo."
function _excluded_source(sched, v)
    get_node(sched, v).node isa RobotGo || return false
    own = _edge_owner_id(sched, v)
    own === nothing && return false
    return own in ROBOT_BANS[] || own in FAULTED_ROBOTS[] || is_spare(own)
end
"id 를 한 줄로(`RobotID(3)`·`AssemblyID(2)`) — 기본 show 는 여러 줄이라 거절 사유·로그에 못 쓴다."
_idstr(x) = x isa BotID ? "RobotID($(get_id(x)))" : x isa AbstractID ? "$(nameof(typeof(x)))($(get_id(x)))" : string(x)
