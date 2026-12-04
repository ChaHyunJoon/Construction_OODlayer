"""recovery-v3 objective variant: base J (core/objective.json, unchanged) + cost of dispatched recoveries.
See objective_resource.json. Always report it next to the base J; the two have different hashes."""
import hashlib, json, os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "core"))
import objective  # noqa: E402

PATH = os.path.join(HERE, "objective_resource.json")


def load(path=PATH):
    return json.load(open(path, encoding="utf-8"))


def variant_hash(cfg=None):
    cfg = cfg or load()
    body = json.dumps([objective.objective_hash(), cfg["variant"], cfg["c_battery_swap"], cfg["c_robot_replace"]])
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def J_resource(base_J, n_battery_swaps, n_robot_replacements, cfg=None):
    cfg = cfg or load()
    return base_J + cfg["c_battery_swap"] * n_battery_swaps + cfg["c_robot_replace"] * n_robot_replacements


if __name__ == "__main__":
    c = {"variant": "t", "c_battery_swap": 3.0, "c_robot_replace": 6.0}
    assert J_resource(22.0, 0, 0, c) == 22.0 and J_resource(22.0, 1, 0, c) == 25.0 and J_resource(13500.0, 1, 1, c) == 13509.0
    assert variant_hash(c) != variant_hash(dict(c, c_battery_swap=3.1)) and variant_hash() != objective.objective_hash()
    print("ok", variant_hash(), "base", objective.objective_hash())
