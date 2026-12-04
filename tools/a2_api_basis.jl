# Model-visible A2 API profile selected from the historical 120-episode corpus.
# Engine exports/implementations and the none/A1 interfaces are not pruned.
module A2APIBasis
using JSON3

const MANIFEST = joinpath(@__DIR__, "..", "src", "decision", "core", "api_basis_a2_usage.json")

function prune(blob; manifest_path = MANIFEST, withheld = Set{String}())
    usage = JSON3.read(read(manifest_path, String), Dict{String,Any})
    usage["schema"] == "a2-api-usage/1" || error("unknown A2 API usage schema")
    usage["planned_episodes"] == 120 || error("A2 basis requires the full planned corpus")
    kept = Set(String.(usage["keep_names"]))
    removed = Set(String.(usage["removed_names"]))
    original = Set(String.(usage["original_names"]))
    isempty(kept) && error("refusing an empty A2 API basis")
    isempty(intersect(kept, removed)) && union(kept, removed) == original ||
        error("A2 usage partition is invalid")
    # B1 후속(2026-09-30): 엔진이 광고를 거둔 이름(`UNADVERTISED`)은 과거에 썼어도 A2 에서도 뺀다.
    kept = setdiff(kept, withheld)
    available = Set(String(m["name"]) for m in blob["methods"])
    issubset(kept, available) || error("a historically referenced A2 API is missing from the engine interface")
    out = deepcopy(blob)
    out["methods"] = [m for m in out["methods"] if String(m["name"]) in kept]
    out["ambient"] = [a for a in out["ambient"] if first(split(String(a["accessor"]), "(")) in kept]
    # The retained event-target sensor has an example using an unused operation.
    # Remove only that example, preserving its identity and nothing-preconditions.
    for a in out["ambient"]
        haskey(a, "precondition") || continue
        if "fault_robot_and_reassign!" in removed
            a["precondition"] = replace(String(a["precondition"]),
                " (e.g. fault_robot_and_reassign!(env, ood_event_target()))" => "")
        end
    end
    # A removed function must not remain advertised in prose or ambient accessors.
    # Current names contain only identifier characters and ! (no regex metacharacters).
    rendered = JSON3.write(out)
    for name in removed
        occursin(Regex("(?<![\\w!])" * name * "(?![\\w!])"), rendered) &&
            error("removed A2 API still mentioned in interface: " * name)
    end
    return out
end
end
