"""recovery-observation/1·/2 검증기(/2 는 /1 에 칸을 더하기만 한 판이라 /1 계약을 그대로 본다). 관측 파일 하나가 계약을 지키는지 본다(없는 값은 null, 0 으로 채우지 않는다).

    .venv/bin/python src/decision/recovery/contracts.py <obs.json> [...]     # 문제 목록을 찍고, 있으면 rc 1
"""
import json, sys

SCHEMAS = ("recovery-observation/1", "recovery-observation/2")
TOP = ("schema", "tasks", "edges", "resources", "sites", "nav_relations", "zones", "global", "clock", "focus",
       "coverage", "metadata")
RESOURCE = ("id", "position", "soc", "faulted", "banned", "role", "stage", "pending_work", "spare_batteries", "errand")
GLOBAL = ("closed", "total", "active_tasks", "fleet_count", "usable_fleet", "spare_count", "blocked_goals",
          "completion_blocked")


def problems(obs):
    out = [k for k in TOP if k not in obs]
    if out:
        return ["missing top-level: %s" % out]
    if obs["schema"] not in SCHEMAS:
        out.append("schema %r" % obs["schema"])
    for r in obs["resources"]:
        miss = [k for k in RESOURCE if k not in r]
        miss and out.append("resource %s missing %s" % (r.get("id"), miss))
        if not (isinstance(r.get("soc"), (int, float)) and 0.0 <= r["soc"] <= 1.0):
            out.append("resource %s soc %r" % (r.get("id"), r.get("soc")))
    out += ["global missing %s" % k for k in GLOBAL if k not in obs["global"]]
    ids = {r["id"] for r in obs["resources"]}
    if obs["focus"] is not None and obs["focus"] not in ids:
        out.append("focus %r is not a resource id" % obs["focus"])
    g = obs["global"]
    if not out and g["fleet_count"] != sum(r["role"] == "fleet" for r in obs["resources"]):
        out.append("fleet_count disagrees with resources")
    if not out and g["closed"] != sum(t["closed"] for t in obs["tasks"]) and g["total"] == len(obs["tasks"]):
        out.append("closed disagrees with tasks")
    # 못 잰 값은 coverage 에 이유가 있어야 한다
    if obs["clock"].get("sim_time") is None and "sim_time" not in obs["coverage"]:
        out.append("sim_time is null without a coverage reason")
    return out


if __name__ == "__main__":
    bad = 0
    for p in sys.argv[1:]:
        ps = problems(json.load(open(p)))
        bad += bool(ps)
        print(p, "ok" if not ps else ps)
    sys.exit(1 if bad else 0)
