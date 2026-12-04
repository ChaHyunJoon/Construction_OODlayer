"""self-improve 고리의 운전대 (새 평가기).  python -m selfimprove_v3.loop <run-dir> <step> [...]     (CB_ROOT = 레포 루트)

<run-dir>/loop 이 고리의 상태(큐·회전·등록부·버전), <run-dir>/runs 가 판이다. 시뮬레이션은 기다리지 않는다 — 띄우는 단계와 읽는 단계가 따로다.

  init [학습 행 파일] [--boards a,b]  새 고리를 만든다(v0 = 배터리·고장 학습 행만). 보드 기본값 tractor,xwing — 셔틀만의 고리는 --boards shuttle
  status                              현재 버전과 회전들
  vocabulary                          LLM 에 광고할 어휘를 엔진 표에서 다시 뽑아 <run-dir>/vocabulary.json 에 쓴다
  auto [--once]                       열린 회전을 끝까지 민다(이미 푸는 경험 거르기 → 생성 → 재생 → 심사 → 등록 → 버전 → 관문 → 활성)
  unsolved                            LLM 이 못 푼 경험을 현재 버전으로 다시 돌려 본다(무료; 판이 끝난 뒤 다시 부르면 unsolved.json 을 쓴다)
  rollback                            직전 버전으로 되돌린다
  service-start <version>             그 버전의 LLM 서비스 기동(포트 8120 + 버전 번호). 기록은 <run-dir>/services.json
  service-stop                        띄운 서비스 전부 정지
  online <name> <version> <shards> <defer: llm|noop> <case=seed,seed,...> ...
                                      정책 판을 띄운다. 넘긴 결정은 defer=llm 이면 LLM 레인(유료: RECOVERY_V3_PAID=1)
  final <name> <version> <shards> llm <case=seed,...> ...
                                      최종 평가: 잠금 시드(201–230)를 연다. RECOVERY_V3_FINAL=1 필요, 버전마다 한 번
  harvest <name> <version>            끝난 판 → 큐 행(결정 단위, 결정당 비용) + 판 기록(<run-dir>/online/<name>.json)
  trigger                             묶음이 차면 회전을 연다
  generate <cycle> [fixture <파일>]   일반화. 픽스처가 없으면 실제 LLM 호출(유료: RECOVERY_V3_PAID=1)
  gen-check <cycle> <name>            회전을 안 건드리고 일반화만 해 본다(유료)
  launch <replay|panel> <cycle> <shards>
  replay-judge|panel-judge|register|refit <cycle>
  gate <cycle> <부모 online 이름> <새 online 이름>      배포 관문(안전 → 완주 → 비용). 통과하면 버전을 바꾼다
"""
import glob, json, os, subprocess, sys

ROOT = os.environ["CB_ROOT"]
for d in ("tools", os.path.join("tools", "recovery")):
    sys.path.insert(0, os.path.join(ROOT, d))
from selfimprove_v3 import cycle, gate, online, panel, registry      # noqa: E402

SWAP = os.path.join(ROOT, "src", "decision", "recovery", "tools", "swap_battery_reference.json")
DEADLINE_H = 20
show = lambda x: print(json.dumps(x, ensure_ascii=False, indent=1, default=str)[:8000])


def deadline(hours=DEADLINE_H):
    import datetime
    return (datetime.datetime.now().astimezone() + datetime.timedelta(hours=hours)).isoformat()


def run_dirs(R, name):
    return sorted(d for d in glob.glob(os.path.join(R, "runs", name + "-*")) if os.path.exists(os.path.join(d, "jobs.jsonl")))


def main(R, step, a):
    R = os.path.abspath(R); D = os.path.join(R, "loop")
    if step == "status":
        print("current:", cycle.current(D)); [print(cy["id"], cy["state"], cy.get("kind"), cy["members"]) for cy in cycle.cycles(D)]
        from selfimprove_v3 import auto, queue
        rows = queue.read(D); u = os.path.join(R, "unsolved.json")
        print("queue: %d rows, %d used or covered, %d the LLM did not solve" % (len(rows), len(cycle.used(D)), len(auto.unsolved_rows(rows))))
        if os.path.exists(u):
            j = json.load(open(u)); print("unsolved recheck on %s: %d resolved, %d still unsolved" % (j["version"], len(j["resolved"]), len(j["unsolved"])))
    elif step == "init":               # 새 고리: 설정, 강제 팔·빈 틀, v0(부모 없는 버전), 빈 큐
        import v3_version
        bs = a[a.index("--boards") + 1].split(",") if "--boards" in a else ["tractor", "xwing"]
        a = [x for i, x in enumerate(a) if x != "--boards" and (i == 0 or a[i - 1] != "--boards")]
        if set(bs) - set(panel.BOARDS):
            raise SystemExit("unknown boards: %s" % sorted(set(bs) - set(panel.BOARDS)))
        os.makedirs(D, exist_ok=True)
        arm = dict(arm_id=-1, role="forced_template", kind="zone", impl_name="v3_forced_template!",
                   impl_code="function v3_forced_template!(env)\n    return nothing\nend\n", params={}, surface="basis", reversible=False,
                   body_names=["v3_forced_template!"], calls=[dict(primitive="v3_forced_template!", args={})])
        json.dump(arm, open(os.path.join(D, "forced_template_arm.json"), "w"), ensure_ascii=False, indent=1)
        blank = dict(schema="recovery-tool/1", name="blank_template", surface="atomic", doc="변경이 없는 틀 — 심사 패널의 대조 팔.",
                     select=[], requirements=[], changes=[], errands=[], capability=dict(ops="1", predicates="1", points="1", select="2"))
        json.dump(blank, open(os.path.join(D, "blank_template.json"), "w"), ensure_ascii=False, indent=1)
        cycle.init(D, dict(m=3, eps=0.2, tau=0.7, forced_arm=os.path.join(D, "forced_template_arm.json"), blank_tool=os.path.join(D, "blank_template.json"),
                           kind_pools=dict(zone=dict(case="zone", boards=bs, panel_seeds=list(range(101, 131)), closed_loop_seeds=[])),
                           boards=bs, locked_seeds_never_used=sorted(panel.LOCKED)))
        os.makedirs(os.path.dirname(cycle.vpath(D, "v0")), exist_ok=True)
        v3_version.build(cycle.vpath(D, "v0"), "v0", [a[0] if a else "results/recovery-v3/day4-20261007T1326/train_pool.jsonl"])
        cycle.activate(D, "v0"); print("initialized", D, "current =", cycle.current(D))
    elif step == "vocabulary":
        out = subprocess.run(["julia", "+lts", "--project=" + ROOT, os.path.join(ROOT, "tools", "recovery", "tool_check.jl"), "--vocabulary"],
                             capture_output=True, text=True, check=True).stdout
        json.loads(out); open(os.path.join(R, "vocabulary.json"), "w").write(out); print("vocabulary written,", len(out), "bytes")
    elif step == "service-start":      # 버전마다 서비스 하나(포트 = 8120 + 버전 번호, 원장 = ledgers/<버전>.jsonl)
        from selfimprove_v3 import auto
        print("service for", a[0], "on port", auto.service_for(R, a[0]))
    elif step == "service-stop":
        from selfimprove_v3 import auto
        auto.stop_services(R); print("stopped")
    elif step == "auto":               # 열린 회전을 끝까지 민다(없으면 발동). --once = 한 걸음만
        from selfimprove_v3 import auto
        auto.run(R, once="--once" in a)
    elif step == "unsolved":           # LLM 이 못 푼 경험을 현재 버전으로 다시 돌린다(무료). 끝난 뒤 한 번 더 부르면 판정을 쓴다
        from selfimprove_v3 import auto
        r = auto.unsolved_judge(R)
        show(r if r.get("judged") else dict(auto.unsolved_launch(R), judged=False))
    elif step == "rollback":
        print("rolled back to", cycle.rollback(D))
    elif step in ("online", "final"):
        name, v, n, defer = a[0], a[1], int(a[2]), a[3]
        final = step == "final"                     # 최종 평가: 잠금 시드를 연다. 버전·규칙을 동결한 뒤 버전마다 한 번(평가 규약 §3)
        fp = os.path.join(R, "final_opened.json"); opened = json.load(open(fp)) if os.path.exists(fp) else {}
        if final and (os.environ.get("RECOVERY_V3_FINAL") != "1" or v in opened):
            raise SystemExit("final refused: needs RECOVERY_V3_FINAL=1, and each version opens the locked seeds once (opened: %s)" % sorted(opened))
        cases = {c.split("=")[0]: [int(x) for x in c.split("=")[1].split(",")] for c in a[4:]}
        from selfimprove_v3 import auto
        port = auto.service_for(R, v) if defer == "llm" else None
        sts = online.states(name, cycle.vpath(D, v), port, cases, cycle.boards(D), defer, allow_locked=final)
        if final:
            opened[v] = dict(name=name, cases=cases, at=deadline(0)); json.dump(opened, open(fp, "w"), indent=1)
        show(dict(states=len(sts), shards=online.launch(os.path.join(R, "runs"), name, sts, n, deadline(), timeout_s=1800)))
    elif step == "harvest":
        h = online.harvest(D, run_dirs(R, a[0]), online.ledger_path(D, a[1]))
        os.makedirs(os.path.join(R, "online"), exist_ok=True)
        json.dump(h["runs"], open(os.path.join(R, "online", a[0] + ".json"), "w"), ensure_ascii=False, indent=1)
        show(dict(runs=len(h["runs"]), queued=[dict(q_id=q["q_id"], kind=q["kind"], defer=q["defer_reason"], cost=q["llm_cost_usd"], form=q["form"],
                                                    signature=q["signature"], complete=q["outcome"]["run_complete"]) for q in h["queued"]]))
    elif step == "trigger":
        show(cycle.trigger(D))
    elif step == "generate":
        voc = json.load(open(os.path.join(R, "vocabulary.json")))
        fx = a[2] if a[1:2] == ["fixture"] else None
        from selfimprove_v3 import llm_caller
        cy = cycle.generate(D, a[0], voc, json.load(open(SWAP)), fixture=fx, caller=None if fx else llm_caller.caller(save_dir=os.path.join(cycle.cdir(D, a[0]), "llm")))
        show(dict(state=cy["state"], last=cy["history"][-1]))
    elif step == "gen-check":          # gen-check <cycle> <name>: 회전을 안 건드리고 그 묶음으로 일반화만 해 본다(유료). 결과는 <run-dir>/gencheck/<name>
        from selfimprove_v3 import generalize, llm_caller, queue
        voc = json.load(open(os.path.join(R, "vocabulary.json")))
        by = {r["q_id"]: r for r in queue.read(D)}
        out = os.path.join(R, "gencheck", a[1])
        g = generalize.run(out, [by[q] for q in cycle.cyc(D, a[0])["members"]], voc, json.load(open(SWAP)), caller=llm_caller.caller(save_dir=os.path.join(out, "llm")))
        json.dump(g, open(os.path.join(out, "result.json"), "w"), ensure_ascii=False, indent=1, default=str)
        show({k: g.get(k) for k in ("state", "why", "attempt", "artifact", "signature", "reason", "vocabulary_request", "last_problems", "calls")})
    elif step == "launch":
        kind, c, n = a[0], a[1], int(a[2])
        sts = cycle.replay_states(D, c) if kind == "replay" else cycle.panel_states(D, c)
        show(dict(states=len(sts), shards=panel.launch(os.path.join(R, "runs"), "%s_%s" % (kind, c), sts, n, deadline())))
    elif step in ("replay-judge", "panel-judge", "register"):
        kind = "replay" if step == "replay-judge" else "panel"
        dirs = run_dirs(R, "%s_%s" % (kind, a[0]))
        r = {"replay-judge": cycle.replay_judge, "panel-judge": cycle.panel_judge, "register": cycle.register}[step](D, a[0], dirs)
        if step == "register":
            r = dict(artifact=r["row"]["artifact"], signature=r["row"]["signature"], track=r["row"]["track"], chain=registry.verify_chain(D),
                     train_rows=r["n_rows"], skipped=r["skipped"])
        show(r)
    elif step == "refit":
        show(cycle.refit(D, a[0]))
    elif step == "gate":
        c, pn, nn = a
        P, N = (json.load(open(os.path.join(R, "online", x + ".json"))) for x in (pn, nn))
        g = cycle.gate_judge(D, c, P, N)
        show({k: g.get(k) for k in ("verdict", "not_evaluated", "safety", "completion", "cost")})
        v = [h for h in cycle.cyc(D, c)["history"] if h["state"] == "VERSION_BUILT"][-1]["version"]
        try:
            cycle.activate(D, v); cycle.advance(D, c, "ACTIVE", version=v); print("activated", v)
        except RuntimeError as e:
            print("activate refused:", e, "| current =", cycle.current(D))
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    main(sys.argv[1], sys.argv[2], sys.argv[3:])
