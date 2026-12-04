# Self-Improving Failure Recovery for Multi-Robot Assembly with a Hybrid Surrogate–LLM Policy

Hyun Joon Cha, Michelle Ho, Mykel J. Kochenderfer

Code for the paper (CoDIT 2027 draft). A multi-robot assembly plan assumes that every robot, battery and region of the
floor stays available until the build ends. This repository injects **robot faults, battery depletion and exclusion
zones** into the execution of such a plan and recovers from them with a policy that improves itself after deployment.

| Before: an exclusion zone blocks four navigation goals | After: an LLM-written tool moves the unstarted build site |
|---|---|
| ![before](paper/figures/fig1_zone_before.png) | ![after](paper/figures/fig1_zone_after.png) |

## What this adds

The nominal planner is [ConstructionBots.jl](https://github.com/sisl/ConstructionBots.jl) (LEGO model → assembly tree →
site layout → team assignment → decentralized navigation). On top of it, this repository contributes:

| Contribution | What it does | Where |
|---|---|---|
| **Failure events + sMDP** | Faults, battery depletion and exclusion zones fire at random times; each one opens a decision epoch of a semi-Markov decision process. A power model charges every robot's battery and gives the energy term of the cost. | `src/respec/ood_injection.jl`, `src/smdp/`, `src/navigator/battery.jl` |
| **Observation** | Summarizes the full simulator state into 18 numbers: impact on the build, the affected robot, and the zone geometry. | `src/decision/recovery/state_v3.py`, `observation*.jl` |
| **Surrogate evaluator** | Gradient-boosted models predict completion probability, building time, energy and unfinished work for every admissible action and pick the lowest expected cost. A handoff rule declines decisions that lie far from the training data or have no feasible action. | `src/decision/recovery/` (`evaluator.py`, `selector.py`, `handoff.py`, `policy_v3.jl`) |
| **Three LLM agents** | For handed-off (out-of-distribution) failures: agent 1 diagnoses, agent 2 designs a recovery, agent 3 writes it as a Julia tool over a small basis of verified primitives. | `src/respec/llm_service/`, `src/basis/` |
| **Verification** | A tool may change only the layout of unstarted sites and the tasks of spare robots. It runs on a copy of the state and is committed only if all nine invariants hold; otherwise the reasons go back for a rewrite. | `src/verification/`, `tools/monitor/invariants.jl`, `tools/monitor/enact.jl` |
| **Self-improvement loop** | Between deployments: clusters recurring handoffs into one reusable tool (checked on a judge panel), labels uncertain states by replaying every action without LLM calls, retrains the surrogate, and passes a deployment gate. | `tools/selfimprove_v3/`, `tools/selfimprove/` |

`paper/versions/v0…v3/version.json` are the four frozen policy versions produced by the loop.

## Results

Completed runs out of 30 on the comparison seeds 201–230 (Table I):

| Event | Tractor: Rule | Surrogate | Surr.–LLM v0 | Surr.–LLM v1 | X-wing: Rule | Surrogate | Surr.–LLM v0 | Surr.–LLM v1 |
|---|---|---|---|---|---|---|---|---|
| Robot fault | 30 | 30 | 30 | 30 | 30 | 30 | 30 | 30 |
| Battery | 30 | 30 | 30 | 30 | 30 | 30 | 30 | 30 |
| Exclusion zone | 3 | 3 | 28 | 30 | 14 | 14 | 24 | 30 |
| All three | 3 | 1 | 23 | 22 | 10 | 4 | 25 | 26 |

Frozen versions on unseen seeds 701–730, zone and all-three events, both boards (Table II):

| Version | Training rows | Completed | LLM handoffs | API cost |
|---|---|---|---|---|
| v0 | 198 | 102/120 | 143/240 | $47.52 |
| v1 | 318 | 105/120 | 69/240 | $23.87 |
| v2 | 438 | 119/120 | 3/240 | $0.96 |
| v3 | 558 | 120/120 | 2/240 | $0.63 |

Every run behind these numbers is in `paper/data/`; `python paper/make_figures.py` rebuilds the tables and Figs. 5–6
from those CSVs.

## Setup

Tested on Linux x86-64 with Julia 1.10 and Python 3.12.

1. **Julia 1.10 (LTS).** `Manifest.toml` is resolved for 1.10; newer Julia versions break the build.
   ```bash
   juliaup add lts
   julia +lts --project=. -e 'using Pkg; Pkg.instantiate()'
   ```
2. **Python environment at the repository root.** The simulator calls `.venv/bin/python`, so the environment must be
   `./.venv`.
   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```
3. **RVO2 (collision avoidance)** — the [sisl/Python-RVO2](https://github.com/sisl/Python-RVO2) fork with agent
   priorities, built into the same environment, and PyCall bound to it:
   ```bash
   REPO=$PWD
   git clone https://github.com/sisl/Python-RVO2 /tmp/Python-RVO2
   (cd /tmp/Python-RVO2 && $REPO/.venv/bin/python setup.py build && $REPO/.venv/bin/python setup.py install)
   julia +lts --project=. -e 'ENV["PYTHON"]=abspath(".venv/bin/python"); using Pkg; Pkg.build("PyCall")'
   julia +lts --project=. -e 'using PyCall; pyimport("rvo2"); println("rvo2 OK")'
   ```
4. **LDraw parts library.** Download the [complete library](https://library.ldraw.org/updates?latest) and unzip it to
   `~/Documents/ldraw` (the default of LDrawParser). The two models used in the paper are in `LDraw_files/`.
5. **Training data of the frozen versions.** Unpacks `paper/versions/training_closure.tar.gz` into `results/` and checks
   that v0–v3 open:
   ```bash
   .venv/bin/python experiments/setup_data.py        # prints "v0..v3 OK"
   ```
6. **LLM key** (only for the surrogate–LLM methods): `export OPENAI_API_KEY=...`. All LLM calls use `gpt-5.6-sol`.
   Runs that call the LLM also require `RECOVERY_V3_PAID=1`, so nothing is billed by accident.

## Reproducing the paper

Each run is a fresh simulator process (about 3–15 minutes; 3–5 GB of RAM). `--shards` sets how many run in parallel.

**Quick check (free, ~5 min).** Rule-based recovery on one seed reproduces the paper's row exactly:
```bash
.venv/bin/python experiments/comparison.py run --methods rule --boards tractor --events battery --seeds 203 --out runs/check
.venv/bin/python experiments/comparison.py collect --out runs/check
cat runs/check/runs_methods.csv          # Rule-based,battery,Tractor,203,True,,rule,22.9...,84.47...
```

**Comparison experiment — Table I, Fig. 5** (960 runs):
```bash
.venv/bin/python experiments/comparison.py run --methods rule,surr --shards 8                  # free
RECOVERY_V3_PAID=1 .venv/bin/python experiments/comparison.py run --methods v0,v1 --shards 8    # paid
.venv/bin/python experiments/comparison.py collect                    # -> runs/comparison/runs_methods.csv
```

**Version study — Table II, Fig. 6** (960 runs, paid; v0–v3 on seeds 701–730):
```bash
export CB_ROOT=$PWD PYTHONPATH=tools
.venv/bin/python -m selfimprove_v3.version_compare prepare runs/versions
RECOVERY_V3_PAID=1 .venv/bin/python -m selfimprove_v3.version_compare run runs/versions   # resumable
.venv/bin/python -m selfimprove_v3.version_compare collect runs/versions                  # -> runs/versions/runs.csv
```

**Tables and figures from your runs:**
```bash
.venv/bin/python paper/make_figures.py --methods-csv runs/comparison/runs_methods.csv --versions-csv runs/versions/runs.csv
```

What reproduces how:
- **Exactly, by seed:** rule-based and surrogate-only runs, and every robot-fault and battery run (these never call the LLM).
- **Statistically:** runs that call the LLM. The model's answers differ between calls, so a re-run gives a different
  tool and possibly a different outcome on individual seeds. In the paper, the comparison experiment's LLM runs cost
  $19.46 (v0) and $1.21 (v1) on zone events, $26.59 and $21.26 on all-three events; the version study cost $73 in total.
- **Not covered:** regenerating v1–v3 from scratch. The loop code is in `tools/selfimprove_v3/`, but each cycle calls the
  LLM and produces a different version; the paper's versions are shipped frozen instead.

## Repository layout

```
src/                     simulator (ConstructionBots.jl, modified) + recovery layer (see "What this adds")
tools/monitor/           one simulation run (render_demo.jl) and the recovery hooks it loads
tools/recovery/          run supervisor and the surrogate's scorer / version loader
tools/selfimprove_v3/    self-improvement loop, deployment gate, frozen-version comparison
experiments/             setup_data.py, comparison.py
paper/                   per-run CSVs (data/), tables, figures, frozen versions v0–v3, make_figures.py
LDraw_files/             Tractor and X-wing mini models
```

## Built on ConstructionBots.jl

The simulator and nominal planner come from [ConstructionBots.jl](https://github.com/sisl/ConstructionBots.jl)
(MIT license). Its source files at the top level of `src/` were modified for this work; `NOTICE` lists them. If you use
this code, please also cite:

```bibtex
@article{brown2025constructionbots,
  title   = {Large-scale multi-robot assembly planning for autonomous manufacturing},
  author  = {Brown, Kyle and Asmar, Dylan M. and Schwager, Mac and Kochenderfer, Mykel J.},
  journal = {Robotics and Autonomous Systems},
  volume  = {194},
  pages   = {105179},
  year    = {2025}
}
```

## License

MIT (see `LICENSE`).
