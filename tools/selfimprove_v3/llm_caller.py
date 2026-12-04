"""일반화 단계의 실제 LLM 호출: `generalize.run(..., caller=caller())`.

프롬프트는 `generalize.prompt` 가 만든 글 그대로다. 모델·전송 방식은 LLM 서비스의 기동 설정(`selfimprove.service.LLM_ENV`)과 같다
(responses 전송, temperature 없음, 출력 상한 16000, 캐시 끔). 서비스 폴더는 건드리지 않는다 — 그 폴더의 `/generalize` 는
Julia 코드를 내는 옛 형식이고, 여기서 받는 것은 틀(JSON) 하나다.
유료 관문(`RECOVERY_V3_PAID=1`)과 호출 전 기록은 `generalize.run` 이 한다.
"""
import json, os


def caller(model=None, max_tokens=16000, save_dir=None):
    import dspy
    model = model or os.environ.get("DSPY_MODEL", "gpt-5.6-sol")
    lm = dspy.LM("openai/%s" % model, model_type="responses", temperature=None, max_tokens=max_tokens, cache=False)

    def call(prompt):
        out = lm(prompt)
        text = out[0] if isinstance(out[0], str) else out[0].get("text", "")
        h = lm.history[-1]
        meta = dict(model=model, cost_usd=h.get("cost"), response_id=getattr(h.get("response"), "id", None),
                    usage=json.loads(json.dumps(dict(h.get("usage") or {}), default=str)))     # usage 안에 직렬화 안 되는 객체가 있다
        if save_dir:                                                                          # 돈 낸 답은 원문으로 남긴다
            os.makedirs(save_dir, exist_ok=True)
            n = len([f for f in os.listdir(save_dir) if f.startswith("answer_")]) + 1
            open(os.path.join(save_dir, "answer_%d.txt" % n), "w", encoding="utf-8").write(text)
            open(os.path.join(save_dir, "prompt_%d.txt" % n), "w", encoding="utf-8").write(prompt)
        return text, meta
    return call
