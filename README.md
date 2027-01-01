# qwen4-agent-kit
A local LLM server for coding agents. It runs **Qwen4-35B-A3B** on an AMD graphics card and consists of three docker containers:

- **llm**: the model on a patched [RustingStrata](https://github.com/RustingStudio/RustingStrata) (Vulkan)
- **proxy**: the API on port 8080, compatible with OpenAI and Anthropic clients. It keeps waiting clients connected
- **monitor**: a web page on port 8081 with live prompts and replies, statistics, and hardware

Contents: [Quickstart](#quickstart) · [Requirements](#requirements) · [How it works](#how-it-works) · [The start script](#the-start-script) ·
[All options](#all-options) · [Which settings to choose](#which-settings-to-choose) · [The patches](#the-patches) · [Everyday commands](#everyday-commands) · [Connecting clients](#connecting-clients) ·
[Monitor](#monitor) · [Interrupted sessions](#interrupted-sessions) · [Troubleshooting](#troubleshooting) · [Measured speed](#measured-speed) ·
[Development](#development) · [License](#license)

## Quickstart
```bash
git clone https://github.com/otonm/qwen4-agent-kit.git && cd qwen4-agent-kit
./start.sh
```
It checks the machine, creates your settings file `.env`, builds everything, and waits until the model answers. At the end it prints the addresses and the
configuration for pi. If something is missing, it says what, and starts nothing. Details: [The start script](#the-start-script).

Your model is somewhere else than in `./models` or `../models`? Then set `MODEL` and `MODELS_DIR` first: `cp .env.example .env`, and edit it.

| the first start | time |
|---|---|
| building the images | 2 to 10 minutes |
| downloading the model, if there is none | 35 GB; continues after an interruption; checked with sha256 |
| calibrating for this machine | about 7 minutes |

Later starts skip all three and take about 15 seconds.

## Requirements
| | needed | notes |
|---|---|---|
| GPU | AMD with 16 GB VRAM, `amdgpu` driver, `/dev/dri/renderD*` | tested only with an RX 9070 XT. No ROCm needed. The model uses nearly all of the VRAM |
| CPU | x86-64-v3 (AVX2) | in a VM, set the CPU type to "host" |
| RAM | 15 GiB for 131K context, 20 GiB or more for 500K | in a VM, give it a **fixed** amount (no ballooning) |
| Disk | about 60 GB | model 35 GB, images and build about 15 GB; an SSD |
| System | Linux with docker and a current docker compose plugin | tested with Debian 13, rootless docker, in a KVM guest |

### GPU access with rootless docker
The container runs as your user but without your groups, so being in the group `render` is not enough. Open the render node with a udev rule:
```bash
echo 'SUBSYSTEM=="drm", KERNEL=="renderD*", MODE="0666"' | sudo tee /etc/udev/rules.d/99-render.rules
sudo udevadm control --reload && sudo udevadm trigger --subsystem-match=drm
```
Every local user can then use the GPU for rendering and compute. To allow only your user, install `acl` and replace `MODE="0666"` in the rule with
`RUN+="/usr/bin/setfacl -m u:YOUR_USER:rw $env{DEVNAME}"`.

## How it works
```
 pi / other client                                           browser
        | :8080                                                 | :8081
 +------v-------- proxy --+   :8082, not published   +----------v---- monitor --+
 | passes requests on,    |<-------------------------| live view, statistics,   |
 | keeps the last 20      |                          | hardware                 |
 +------+-----------------+                          +----------+---------------+
        | :8080, not published                                  |
 +------v---------- llm --+<------------------------------------+
 | rustingstrata  (GPU)   |   statistics, tokenizer
 +------------------------+
```
- **llm** checks the GPU, downloads the model if it is missing, calibrates once, then starts the engine. Part of the model (the "experts" that do not
  fit in the VRAM) stays in RAM and is computed on the CPU.
- **proxy** passes every byte on unchanged. If a streamed request has to wait more than 10 seconds, it sends keep-alives, so that the client does not
  give up. It keeps the text of the last 20 requests in memory for the monitor, never on disk.
- **monitor** only reads. It has no access to docker and cannot change anything.

If a container crashes, docker starts it again.

| path | content |
|---|---|
| `start.sh` | check and start everything |
| `stop.sh` | stop everything and remove the containers; models, settings and statistics stay |
| `.env`, `.env.example` | your settings, and the template |
| `compose.yaml` | the three containers and the smoke test |
| `llm/` | image and start logic of the engine (`entrypoint.sh`) |
| `patches/` | changes to the engine, and [how to move to a newer version](patches/README.md) |
| `proxy/`, `monitor/` | the two Python programs (standard library only) with their tests |
| `pi/local-qwen4.ts` | extension for pi: takes the context size from the running server |
| `tests/smoke_test.py` | test of a running server |

| docker volume | content | if you delete it |
|---|---|---|
| `coding-agent-kit_cache` | calibration, learned placement of the experts, shader cache | the next start calibrates again |
| `coding-agent-kit_usage` | numbers of the last 5000 requests, no text | the request history is empty |

## The start script
`./start.sh` is safe to run at any time: for the first start, after every change in `.env`, and after an update of this folder.

| option | effect |
|---|---|
| none | check, build, start, wait |
| `--check` | only check; nothing is changed or started |
| `--yes` | do not ask before the download of a model (needed when no one can answer, for example in a script) |
| `--test` | run the smoke test at the end: chat, tool call, thinking on and off, Anthropic API, speed |
| `--help` | show the options |

What it does, in this order:

| step | what is checked or done | if it is not right |
|---|---|---|
| Docker | docker answers for your user; the compose plugin is there | stops |
| Settings | reads `.env`. If there is none, it copies `.env.example`, and enters a model that it finds in `./models` or `../models` | stops if the file is not valid |
| Machine | CPU instructions, access to the GPU, VRAM, RAM, memory balloon of a VM | FAIL for CPU and GPU access; the rest only warns |
| Model and disk | the model files are there; if not, there is room for the download (their size is checked at the start of `llm`) | FAIL if a file is missing and `DOWNLOAD=0`, or the disk is too small |
| Network | both ports are free, or already used by this kit | FAIL |
| Download | asks before it loads 35 GB | stops at "no" |
| Build | builds the three images. Nothing changed: a few seconds | stops, your running containers stay as they are |
| Start | creates or renews only the containers that changed. **That ends their running requests** | stops |
| Wait | shows download, calibration, and loading until the model answers. Ctrl+C ends only the waiting | if the server keeps stopping, shows its error |
| Ready | prints all addresses, also the one of Tailscale, the configuration for pi, and how to switch between one and two agents | |

The lines begin with `ok`, `note` (good to know), `WARN` (works, but slowly or not tested) or `FAIL`. All checks run before the script gives up, so you see every
problem at once. It ends with 0 when all is well, with 1 after a problem, and with 2 after a wrong option.

## All options
All settings are in `.env`; `.env.example` is its template and holds the same options with short comments. A missing or empty value means the default. A variable that is set in your shell wins over `.env`.
Apply changes with `./start.sh` (`docker compose restart` does **not** read `.env`).

### Model
| option | default | values and effect |
|---|---|---|
| `MODEL` | `unsloth` | `unsloth`: Qwen4-35B-A3B UD-Q4_K_M. `atomic`: the uncensored variant of AtomicChat, AD-IQ4_XS. Or the path of a `.gguf` file under `MODELS_DIR`, which is never downloaded |
| `MODELS_DIR` | `./models` | folder on this machine with the models. `unsloth` is expected in `qwen4/UD-Q4_K_M/`, `atomic` in `atomic-qwen4/` |
| `DOWNLOAD` | `1` | `0`: stop with a message instead of downloading a missing model |
| `HF_TOKEN` | none | Hugging Face token, only if a download asks for one |

### Context and agents
| option | default | values and effect |
|---|---|---|
| `PROFILE` | `500k` | `500k`: 512,000 tokens, with the KV cache in RAM. `default`: 131,072 tokens. Below 20 GiB RAM, `500k` falls back to `default` with a warning |
| `FORCE` | off | `1`: keep `500k` with less than 20 GiB RAM. It works, but slowly |
| `CTX` | from `PROFILE` | context size in tokens. With two agents this is the total of both |
| `TWO_AGENT_SYSTEM` | `false` | `true`: two requests are answered at the same time, each with half of the context (2 x 256,000 or 2 x 65,536) |

### Speed and memory
You rarely need these. The defaults are the fastest settings that were measured.

| option | default | values and effect |
|---|---|---|
| `QSA_GATHER` | off | a token position such as `16384`: from there on, long prompts are read faster. Experimental in RustingStrata |
| `MTP` | `1`; `0` with two agents | tokens guessed ahead per step (speculative decoding). `0` turns it off, about a third slower. The engine cannot use it with two agents |
| `KV` | `q8` | format of the KV cache: `f16`, `q8`, `q5`, `q4`, `q2`, `turbo4`, `turbo3`, `turbo2`, or a pair such as `f16-q8`. Smaller formats save VRAM; f16, q8 and q4 are equally fast |
| `KV_HOST` | `all` with `500k`, else off | KV cache in RAM instead of VRAM: `all`, or a number N for the layers from N on. Makes room for more experts in the VRAM |
| `CHUNK` | `2048` with `500k`, else calibrated | tokens read per step. Smaller values need less VRAM and are slower |
| `VRAM_MARGIN` | engine's choice (512) | MB of VRAM to leave free. Raise it only if the card also drives a screen |
| `THREADS` | calibrated | CPU threads for the experts that are not in the VRAM |
| `DEVICE` | `0` | number of the GPU, or several such as `0,1` (not tested) |
| `CALIBRATE` | `1` | `0`: skip the calibration on the first start |
| `EXTRA_ARGS` | none | more arguments for `rustingstrata serve`, in quotes. Values cannot contain spaces |

Useful in `EXTRA_ARGS`: `--think false` (no thinking unless a request asks for it), `--cache-ram 8192` (MB of RAM for the conversations that are kept,
default 4096), `--temp 0.7`, `--auto-unload 600` (free the GPU after 600 seconds without a request).
All of them: `docker compose exec llm rustingstrata serve --help`.

### Network
| option | default | values and effect |
|---|---|---|
| `API_KEY` | `local` | the key that clients must send. `local` is no real protection |
| `PORT` | `8080` | port of the API |
| `MONITOR_PORT` | `8081` | port of the monitor page |

Both ports listen on **all** network interfaces, without encryption. The monitor has **no login: anyone who can reach it can read your prompts and
replies** (never the key). Use the kit only in a trusted network or through a VPN such as Tailscale.

### Building the engine
| option | default | values and effect |
|---|---|---|
| `STRATA_REF` | the commit that the patches are made for | commit or tag of RustingStrata. Read [patches/README.md](patches/README.md) before you change it |
| `STRATA_PATCHES` | `1` | `0`: build without the patches. The monitor then shows less, and a prompt whose client has left is read to its end |

### Fixed inside the containers
`LLM_URL` (proxy, monitor, smoke test) and `PROXY_URL` (monitor) say where the other containers are. Compose does not set them; they are only useful
if you run a container on its own.

### Examples
```bash
# One agent, model files in ../models/atomic-qwen4 (then this is all you need)
MODEL=atomic
MODELS_DIR=../models
```
```bash
# Two agents at the same time, another API port, no thinking unless a request asks for it
TWO_AGENT_SYSTEM=true
PORT=9000
EXTRA_ARGS="--think false"
```
```bash
# Very long prompts on a machine with 32 GB RAM: 512,000 tokens are the default there
QSA_GATHER=16384
EXTRA_ARGS="--cache-ram 8192"
```

## Which settings to choose
**One or two agents?** With one agent slot, requests take turns. That is usually faster for everybody: with two short jobs started together (10K prompt,
500-token reply), one slot finished them after 13 and 25 seconds, two slots after 26 and 32. The engine keeps several conversations in RAM, so agents
that take turns do not start from zero. In real work with pi, one agent wrote
85 tokens per second, and two at the same time 38 each.
Choose `TWO_AGENT_SYSTEM=true` if two agents often work at the same time and one should not wait while the other writes. Only writing runs in parallel:
while one agent reads a long prompt, the other waits (a short request waited 54 seconds for a 40K prompt).

**Switching between them:** `TWO_AGENT_SYSTEM=false ./start.sh` starts one agent with 512,000 tokens, `TWO_AGENT_SYSTEM=true ./start.sh` two with 256,000
each. This holds until the next `./start.sh`, which reads `.env` again; to keep it, change `.env`. A switch restarts the model and **ends all running
requests**.

**How much context?** 500K needs 20 GiB RAM. A larger context does not make short prompts slower to read, but it takes memory from the experts. If the RAM
is just enough, `CTX=262144` with `PROFILE=500k` is a compromise (not tested as a single slot).

**Very long prompts?** Try `QSA_GATHER=16384`. A prompt of 124K tokens was read at 1882 instead of 1148 tokens per second, and the answer was right.

## The patches
The engine is RustingStrata at a fixed commit, with four changes that are applied while the image is built. They are in `patches/`, one file each.

| patch | why | what it changes |
|---|---|---|
| `0001` stop reading a prompt when its client is gone | the engine read an abandoned prompt to its end. At 500K tokens that blocked everybody for up to 24 minutes | it stops at the next chunk, after about 3 seconds, and keeps what it has read. A retry continues there. This is the only patch that changes behaviour |
| `0002` statistics for each request | the engine only had sums for the whole server, so the monitor had to guess which numbers belong to which request | reports every waiting and running request, and for finished ones: waiting time, tokens really read, where the cached ones came from, hit rate of the experts, correct guesses. The proxy marks each request with a tag, which makes the match exact |
| `0003` report the conversation cache | whether a turn takes one second or minutes depends on the cache, and nothing showed it | reports which conversations are kept in RAM, their size, and how many were dropped |
| `0004` build label | a changed engine called itself like the original | the version names the commit and "kit patches" |

Checked with the real model: after an abandoned prompt, the answers were the same as those of a fresh server, also with two agents. The patches cost no speed.

**Without them:** `STRATA_PATCHES=0` builds the original. Everything still works, but the monitor shows less, and abandoned prompts are read to their end.

**A newer RustingStrata:** the patches fit exactly one commit, so a change of `STRATA_REF` alone usually ends in a build error, and your running server stays as it is.
[patches/README.md](patches/README.md) shows step by step how to move them, how to test the result, and how to go back. It also describes the new fields.

## Everyday commands
```bash
./start.sh                            # start, or apply a changed .env
docker compose ps                     # state of the containers
docker compose logs -f llm            # log of the engine
./stop.sh                             # stop, and free the GPU
docker compose run --rm smoke         # test the running server
```
**Calibrate again**, for example after a change of hardware:
```bash
docker compose stop llm && docker compose run --rm llm calibrate && ./start.sh
```
**Start at boot** with rootless docker: `loginctl enable-linger $USER && systemctl --user enable docker`. Containers that were running start again.

**Move to another machine:** copy this folder without `.env`, copy the models or let them download, and run `./start.sh` there.

**Update the engine:** see [patches/README.md](patches/README.md).

**Remove everything:** `docker compose down -v --remove-orphans`, then `docker image rm codingkit/llm codingkit/proxy codingkit/monitor`. The models stay in `MODELS_DIR`.

## Connecting clients
In the examples, replace `<server>` with the address of the server, and `local` with your `API_KEY` if you set one. They fit the default model and
`PROFILE=500k`; with another context size, change 512000 too (see the table at the end of this section).

### pi
`./start.sh` prints a block for `~/.pi/agent/models.json`, with the Tailscale address of the server, or else its LAN address. Merge it into the file, then choose the model with
`/model`. Pi must know the context size to shorten long conversations in time. Copy `pi/local-qwen4.ts` to `~/.pi/agent/extensions/` on the client, and pi asks the server
for it at every start; the block stays as it is, and its size is used when the server does not answer at the start. After a switch, wait until `./start.sh` has
finished, then type `/reload` in a pi that is already open. Without the extension, merge the block again whenever the context size changes.

The thinking levels in pi are off, low, high and xhigh, as in the engine. pi's default level `medium` becomes high; for faster replies, set
`"defaultThinkingLevel": "low"` in `~/.pi/agent/settings.json`.

```json
{
  "$schema": "https://pi.dev/schemas/models.schema.json",
  "providers": {
    "local-qwen4": {
      "name": "Local Qwen4 (Strata)",
      "baseUrl": "http://<server>:8080/v1",
      "api": "openai-completions",
      "apiKey": "local",
      "compat": {"supportsDeveloperRole": false, "supportsReasoningEffort": false, "thinkingFormat": "chat-template",
                 "chatTemplateKwargs": {"enable_thinking": {"$var": "thinking.enabled"}, "preserve_thinking": true,
                                        "reasoning_effort": {"$var": "thinking.effort", "omitWhenOff": true}}},
      "models": [{"id": "Qwen4-35B-A3B-UD-Q4_K_M", "name": "Qwen4 35B-A3B local (512K)", "reasoning": true, "input": ["text"],
                  "contextWindow": 512000, "maxTokens": 16384,
                  "thinkingLevelMap": {"minimal": null, "medium": null, "xhigh": "xhigh"}}]
    }
  }
}
```

### opencode
Merge this into `~/.config/opencode/opencode.json`, or put it into `opencode.json` in a project. The variants are the thinking levels:
`opencode run -m "local-qwen4/qwen4#low" "your prompt"`.
```json
{
  "$schema": "https://opencode.ai/config.json",
  "model": "local-qwen4/qwen4",
  "providers": {
    "local-qwen4": {
      "name": "Local Qwen4 (Strata)",
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {"baseURL": "http://<server>:8080/v1", "apiKey": "local"},
      "models": {
        "qwen4": {
          "modelID": "Qwen4-35B-A3B-UD-Q4_K_M",
          "name": "Qwen4 35B-A3B local",
          "capabilities": {"tools": true, "input": ["text"], "output": ["text"]},
          "limit": {"context": 512000, "output": 16384},
          "variants": [
            {"id": "off", "body": {"chat_template_kwargs": {"enable_thinking": false}}},
            {"id": "low", "body": {"chat_template_kwargs": {"enable_thinking": true, "reasoning_effort": "low"}}},
            {"id": "high", "body": {"chat_template_kwargs": {"enable_thinking": true, "reasoning_effort": "high"}}},
            {"id": "xhigh", "body": {"chat_template_kwargs": {"enable_thinking": true, "reasoning_effort": "xhigh"}}}
          ]
        }
      }
    }
  }
}
```

### Claude Code
Put this function into `~/.bashrc` or `~/.zshrc` and start `claude-local`; plain `claude` keeps using your account (tested with 2.1.357: a prompt with a tool
call). Anthropic does not support Claude Code with other models, so an update can break this.
```bash
claude-local() {
  local model=Qwen4-35B-A3B-UD-Q4_K_M
  ANTHROPIC_BASE_URL=http://<server>:8080 ANTHROPIC_AUTH_TOKEN=local \
  ANTHROPIC_MODEL=$model ANTHROPIC_DEFAULT_OPUS_MODEL=$model ANTHROPIC_DEFAULT_SONNET_MODEL=$model ANTHROPIC_DEFAULT_HAIKU_MODEL=$model \
  CLAUDE_CODE_MAX_CONTEXT_TOKENS=512000 CLAUDE_CODE_MAX_OUTPUT_TOKENS=16384 CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
  claude "$@"
}
```

### Other clients

| setting | value |
|---|---|
| OpenAI base URL | `http://<server>:8080/v1` |
| Anthropic base URL | `http://<server>:8080` |
| API key | `API_KEY`, by default `local` |
| Model | any name |
| Context | 512000 or 131072, half of it per agent with two agents |

```bash
curl http://<server>:8080/v1/chat/completions -H "Authorization: Bearer local" -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"Hello"}],"chat_template_kwargs":{"enable_thinking":false}}'
```

## Monitor
`http://<server>:8081`, from top to bottom:

| part | what it shows |
|---|---|
| Header | state of the server, version of the engine, and warnings, for example after a crash |
| Now, Context window | what is running, and how full the context is |
| Speed and load history | the last minute to 12 hours, chosen with the buttons. Longer ranges show mean values; "max" is the real peak. The history starts again when the monitor restarts |
| Hardware | CPU per core, RAM and cache, space and activity of the disk that holds docker's data, and the GPU: load, VRAM, clocks, power, temperatures, fan, throttling, PCIe |
| Conversation cache, Engine, Totals | conversations kept in RAM, share of the experts found in the VRAM, share of correct guesses |
| Agent | the prompt that came in, and the reply as it is written. With two agents one panel each. "Show tokens" marks the single tokens |
| Requests | about the last 100: how long each waited, what came from the cache, what was read again and why. Press a time to open the text of one of the last 20 |
| Raw JSON | everything the page knows |

- The button in the upper right corner switches between light, dark, and the setting of your system. The browser remembers it.
- Every part keeps its place and size while the model works. A dash means that there is no value at the moment; long texts scroll inside their box.
- The texts are only in the memory of the proxy and are gone when it restarts. The numbers survive.
- In a virtual machine, the clock, power, and temperature of the CPU are not visible: only the host knows them. The GPU values were checked against
  `amdgpu_top`.
- "Reuse" of a request: *continued* (still in the GPU), *parked* (brought back from RAM), *branch* (an earlier point of the conversation), *system* (only the
  system prompt matched), *none*.

For scripts: `GET /api/data` (all statistics), `/api/history/<seconds>` (60, 300, 1800, 3600 or 43200), `/api/live` (the last 20 requests), `/api/live/<id>` (one with its text), `/healthz`. The engine's own
`/health`, `/metrics` (Prometheus) and `/api/stats` are on port 8080; the last two need the API key.

## Interrupted sessions
| the monitor shows | meaning and next step |
|---|---|
| `INTERRUPTED: the client closed the connection` | often the client's own time limit. pi: `httpIdleTimeoutMs` in `~/.pi/agent/settings.json`, by default 300000 (5 minutes), `"disabled"` turns it off. The server stops reading an abandoned prompt within seconds, and a retry continues there |
| `INTERRUPTED: the server closed the connection`, or a restart warning | the engine crashed or was restarted. Before you start it again: `docker compose logs llm`, and `docker inspect -f '{{.State.OOMKilled}} {{.RestartCount}}' coding-agent-llm` |
| `FAILED: the server reported an error` | the message is in the request, more in `docker compose logs llm` |
| `Waiting for its turn` | another request is running. Streamed requests get keep-alives meanwhile; a client that does not stream gets nothing until its reply is complete |
| `Done: hit the token limit or the context` | the reply was cut short by a limit, not by the connection |

## Troubleshooting
| problem | what to do |
|---|---|
| `start.sh` shows FAIL | follow the line, then run it again |
| `llm` keeps restarting | the `ERROR:` line in `docker compose logs llm` says what to correct in `.env` |
| only 131,072 tokens although the RAM is enough | the RAM was below 20 GiB when the server started. In a VM the cause is often ballooning: watch `grep MemTotal /proc/meminfo`, and give the VM a fixed amount |
| suddenly very slow, the disk is busy | too little RAM: experts are read from the disk. Close other programs; do not copy large files during a long prompt |
| slow from the start | another program uses the VRAM, or the log says `cooperative matrix f16 no` (its `driver:` line should show Mesa 26 or newer) |
| no GPU in the container | `docker compose run --rm --entrypoint vulkaninfo llm`; check the GPU passthrough and [the access to the GPU](#gpu-access-with-rootless-docker). `vdrm_device_connect failed` in the log is harmless |
| "prompt is too long" | longer than the context of one agent. pi shortens the conversation by itself |
| `.env not found` | run `./start.sh`. The file is required, so that the wrong model is never downloaded by accident |
| port is used by another program | change `PORT` or `MONITOR_PORT` |

## Measured speed
RX 9070 XT, 8 CPU threads, 15 GiB RAM, `MODEL=atomic`, tokens per second.

| | reading | writing |
|---|---|---|
| prompt of 10K | 1500 | 74 |
| prompt of 38K | 1450 to 1600 | 77 to 92 |
| prompt of 124K | 1148, with `QSA_GATHER` 1882 | 85 to 92 |
| pi at work, one agent: 177 requests up to 114K tokens | 98 % came from the cache | 85 (63 to 99) |
| pi at work, two agents, 2 x 65K: 111 requests | 97 % came from the cache | 38 each (22 to 53) |
| prompt of 498K, 22 GiB RAM (RustingStrata 1.8.9) | 347 (24 minutes), the next turn 3.5 s | 35 |
| prompt of 492K, one agent, `MODEL=unsloth`, 22 GiB RAM (RustingStrata 1.9.1) | 371 (22 minutes) | |
| two prompts of 241K sent together, 2 x 256K, `MODEL=unsloth`, 22 GiB RAM | 501 and 537, one after the other (8 and 15.5 minutes) | |
| two agents, 4 turns each from 11K tokens, `MODEL=unsloth`, 22 GiB RAM | | one slot: about 77, taking turns, 90 s in total; two slots: 30 to 40 each, 85 s in total |

The proxy adds about 2 ms per request.

## Development
```bash
docker run --rm -v "$PWD/proxy":/w:ro -w /w -e PYTHONDONTWRITEBYTECODE=1 python:3.13-alpine python -m unittest
docker run --rm -v "$PWD/monitor":/w:ro -w /w -e PYTHONDONTWRITEBYTECODE=1 python:3.13-alpine python -m unittest
docker run --rm -v "$PWD":/w:ro koalaman/shellcheck /w/start.sh /w/stop.sh /w/llm/entrypoint.sh
```
shellcheck may report SC2034 for `gpu` in `entrypoint.sh`: a false alarm.
A new option needs four places: `.env.example`, `compose.yaml`, `llm/entrypoint.sh`, and this file. The defaults are only in `entrypoint.sh`.

## License
The files of this kit are under the [MIT license](LICENSE), except `patches/`.

**Uses RustingStrata by Vasyl Trefilov.** `patches/` contains modifications of it and is under the [RustingStrata License 1.0](patches/LICENSE.md): use and
redistribution are allowed, also commercial, but it may not be sold as an inference engine. The sources of RustingStrata are not in this repository; the build
fetches them. If you pass on the built image, keep its license and the description of the changes, both in `/usr/share/licenses/rustingstrata/` in the image.
This kit is not affiliated with or endorsed by RustingStrata, Qwen, Unsloth or AtomicChat.

The models are not included. The GGUF of `unsloth` is Apache-2.0 according to its Hugging Face page; the license of `atomic` was not checked.
