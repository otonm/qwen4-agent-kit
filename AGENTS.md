# qwen4-agent-kit
Local LLM server for coding agents as a docker compose app: `llm` (patched RustingStrata), `proxy` (public API), `monitor` (web page). README.md explains
everything for users; `patches/README.md` the engine changes.

## Commands
```bash
./start.sh --check                       # check the machine and .env, change nothing
./start.sh --test                        # build, start, smoke test
docker compose build monitor && docker compose up -d --no-deps monitor   # one service; the model keeps running
docker run --rm -v "$PWD/proxy":/w:ro -w /w -e PYTHONDONTWRITEBYTECODE=1 python:3.13-alpine python -m unittest   # same for monitor/
docker run --rm -v "$PWD":/w:ro koalaman/shellcheck /w/start.sh /w/stop.sh /w/llm/entrypoint.sh   # SC2034 for `gpu` is a false alarm
```

## Rules
- **Never start `llm` without the user's `.env`**, and do not weaken that check: the default model is a 35 GB download. Never commit `.env`.
- Recreating `llm` or `proxy` ends running requests. Check first that nobody is using them.
- Python: standard library only. The proxy and monitor containers are read-only, non-root, and without capabilities.
- `proxy/proxy.py`: forward first, capture second. An error in the capture must never reach the forwarding. Never log or store the API key or prompt text.
- `monitor/index.html`: one file, no external requests. Everything from the server is untrusted: only `textContent` or `esc()`. Every block keeps its size in every
  state: fixed rows with "–" for a missing value, text scrolls inside its box. Colours are `light-dark()` pairs.
- A new option needs four places: `.env.example`, `compose.yaml`, `llm/entrypoint.sh` (the only place for defaults), and README.md.
- The files in `patches/` fit exactly one upstream commit. Do not edit them by hand: follow "Moving to a newer RustingStrata" in `patches/README.md`. After a change to
  `0001`, compare the answers after an abandoned prompt with those of a fresh server: a mistake there gives wrong answers, not errors.
- The unit tests use fakes. Check changes to the API or the statistics against the real engine too.
