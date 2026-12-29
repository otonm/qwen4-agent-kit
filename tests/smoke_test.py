"""Smoke test (stdlib only). argv: [base_url [api_key]]; else env LLM_URL, API_KEY."""
import json, os, sys, time, urllib.request, urllib.error

BASE = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("LLM_URL") or "http://127.0.0.1:8080"
KEY = sys.argv[2] if len(sys.argv) > 2 else os.environ.get("API_KEY") or "local"
fails = 0

def post(path, body, timeout=600):
    req = urllib.request.Request(BASE + path, json.dumps(body).encode(),
                                 {"Content-Type": "application/json", "Authorization": "Bearer " + KEY, "x-api-key": KEY, "anthropic-version": "2023-06-01"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r), time.time() - t0

def check(name, cond, info=""):
    global fails
    print(f"  {'PASS' if cond else 'FAIL'} {name} {info}")
    fails += 0 if cond else 1

TOOL = {"type": "function", "function": {"name": "get_weather", "description": "Get the current weather for a city.",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}}
OFF, ON = {"enable_thinking": False}, {"enable_thinking": True}

print("== health / models")
try:
    with urllib.request.urlopen(urllib.request.Request(BASE + "/v1/models", headers={"Authorization": "Bearer " + KEY}), timeout=10) as r:
        models = json.load(r)
    check("GET /v1/models", bool(models.get("data")), models["data"][0]["id"] if models.get("data") else "")
except Exception as e:
    check("GET /v1/models", False, str(e)); sys.exit(1)

print("== plain chat (thinking off)")
r, dt = post("/v1/chat/completions", {"messages": [{"role": "user", "content": "Reply with exactly one word: pong"}], "max_tokens": 32, "chat_template_kwargs": OFF})
m = r["choices"][0]["message"]
check("chat answers", "pong" in (m.get("content") or "").lower(), repr(m.get("content")))
check("no reasoning when off", not m.get("reasoning_content"))

print("== tool call")
r, dt = post("/v1/chat/completions", {"messages": [{"role": "user", "content": "What is the weather in Oslo? Use the tool."}], "tools": [TOOL], "max_tokens": 256, "chat_template_kwargs": OFF})
c = r["choices"][0]
tc = (c["message"].get("tool_calls") or [{}])[0]
args = json.loads(tc["function"]["arguments"]) if tc else {}
check("tool_calls finish", c["finish_reason"] == "tool_calls" and tc.get("function", {}).get("name") == "get_weather", f"finish={c['finish_reason']} args={args}")
check("tool args valid", "oslo" in str(args.get("city", "")).lower())

print("== thinking on/off via chat_template_kwargs.enable_thinking")
q = [{"role": "user", "content": "What is 17*23? Answer briefly."}]
ron, _ = post("/v1/chat/completions", {"messages": q, "max_tokens": 1500, "chat_template_kwargs": ON})
roff, _ = post("/v1/chat/completions", {"messages": q, "max_tokens": 1500, "chat_template_kwargs": OFF})
con, coff = ron["usage"]["completion_tokens"], roff["usage"]["completion_tokens"]
check("thinking ON produces reasoning", bool(ron["choices"][0]["message"].get("reasoning_content")), f"{con} tokens")
check("thinking OFF has none and is shorter", not roff["choices"][0]["message"].get("reasoning_content") and coff < con, f"{coff} tokens")
check("answer correct (391)", "391" in (roff["choices"][0]["message"].get("content") or ""))

print("== Anthropic /v1/messages tool_use")
a, _ = post("/v1/messages", {"model": "x", "max_tokens": 256, "messages": [{"role": "user", "content": "What is the weather in Oslo? Use the tool."}],
            "tools": [{"name": "get_weather", "description": "Get the current weather for a city.", "input_schema": TOOL["function"]["parameters"]}],
            "chat_template_kwargs": OFF})
blocks = [b for b in a.get("content", []) if b.get("type") == "tool_use"]
check("tool_use block", bool(blocks) and a.get("stop_reason") == "tool_use", f"stop_reason={a.get('stop_reason')} {blocks[:1]}")

print("== speed (single request, thinking off)")
for rep in (1, 2, 3):   # decode speed rises over the first requests while Strata moves hot experts into VRAM
    prompt = ("The quick brown fox jumps over the lazy dog. " * 250)  # ~2.5k tokens, stamp at the start defeats the prefix cache
    body = {"messages": [{"role": "user", "content": f"[run {time.time()}] " + prompt + "\nWrite a 150-word story about a fox."}], "max_tokens": 200, "stream": True,
            "stream_options": {"include_usage": True}, "chat_template_kwargs": OFF}
    req = urllib.request.Request(BASE + "/v1/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json", "Authorization": "Bearer " + KEY})
    t0 = t1 = None; usage = {}
    with urllib.request.urlopen(req, timeout=600) as r:
        t0 = time.time()
        for line in r:
            line = line.decode().strip()
            if not line.startswith("data:") or line.endswith("[DONE]"):
                continue
            ch = json.loads(line[5:])
            if ch.get("usage"): usage = ch["usage"]
            d = (ch.get("choices") or [{}])[0].get("delta", {})
            if t1 is None and (d.get("content") or d.get("reasoning_content")): t1 = time.time()
    t2 = time.time()
    pt, ct = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
    print(f"  run {rep}: prefill: {pt} tok in {t1 - t0:.2f}s TTFT = ~{pt / (t1 - t0):.0f} tok/s | decode: {ct} tok in {t2 - t1:.2f}s = {ct / (t2 - t1):.1f} tok/s")
    dec = ct / (t2 - t1)
check("decode > 20 tok/s (last run)", dec > 20)
sys.exit(1 if fails else 0)
