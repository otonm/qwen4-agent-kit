#!/usr/bin/env bash
# serve (default): checks -> model -> calibration -> pi config -> Strata. calibrate: redo the calibration and exit.
# Anything else is passed to rustingstrata. Env variables: see .env.example (empty means unset).
set -euo pipefail

log()  { echo "$*"; }
warn() { echo "WARNING: $*" >&2; }
die()  { echo "ERROR: $*" >&2; exit 1; }

case "${1:-serve}" in
  serve|calibrate) cmd=${1:-serve} ;;
  *) exec rustingstrata "$@" ;;
esac
# This shell is PID 1 until the exec: without a trap `docker stop` waits for SIGKILL.
trap 'exit 143' TERM INT

: "${MODEL:=unsloth}" "${PROFILE:=500k}" "${API_KEY:=local}" "${PORT:=8080}"
: "${TWO_AGENT_SYSTEM:=false}" "${KV:=q8}" "${DEVICE:=0}" "${DOWNLOAD:=1}" "${CALIBRATE:=1}"
CTX=${CTX:-} KV_HOST=${KV_HOST:-} CHUNK=${CHUNK:-}

configure() {
  case "$MODEL" in
    unsloth|atomic) ;;
    *.gguf) [[ "/$MODEL/" != */../* ]] || die "MODEL=$MODEL contains '..': use a path inside /models (MODELS_DIR)." ;;
    *) die "MODEL must be unsloth, atomic or a .gguf path relative to /models, not '$MODEL'." ;;
  esac
  [[ "$PROFILE" == 500k || "$PROFILE" == default ]] || die "PROFILE must be 500k or default, not '$PROFILE'."
  [[ "$MODEL$API_KEY" != *[[:cntrl:]]* ]] || die "MODEL and API_KEY must not contain control characters: fix them in .env."
  [[ "$PORT" =~ ^[1-9][0-9]*$ ]] || die "PORT must be a number, not '$PORT'."

  [[ "$TWO_AGENT_SYSTEM" == true || "$TWO_AGENT_SYSTEM" == false ]] || die "TWO_AGENT_SYSTEM must be true or false, not '$TWO_AGENT_SYSTEM'."
  [[ "$TWO_AGENT_SYSTEM" != true || ! " ${EXTRA_ARGS:-} " =~ [[:space:]]--parallel[=[:space:]] ]] ||
    die "TWO_AGENT_SYSTEM=true already sets --parallel 2: remove --parallel from EXTRA_ARGS, or set TWO_AGENT_SYSTEM=false."

  local ram_gb
  ram_gb=$(awk '/MemTotal/{printf "%d",$2/1048576+0.5}' /proc/meminfo)
  if [[ "$PROFILE" == 500k && "$ram_gb" -lt 20 && "${FORCE:-}" != 1 ]]; then
    warn "PROFILE=500k needs >= 20 GiB RAM (KV cache 5.3 GB in host RAM + ~12 GB expert page cache); this machine has ${ram_gb} GiB."
    warn "falling back to PROFILE=default (CTX=131072). Add RAM, or set FORCE=1 in .env and run 'docker compose up -d' to run 500k anyway (measured at 15 GiB, no KV_HOST: prefill 2x slower)."
    PROFILE=default
  fi
  if [[ "$PROFILE" == 500k ]]; then
    : "${CTX:=512000}" "${KV_HOST:=all}" "${CHUNK:=2048}"
  else
    : "${CTX:=131072}"
  fi
  [[ "$CTX" =~ ^[1-9][0-9]*$ ]] || die "CTX must be a number, not '$CTX'."

  # CTX is the total; with two agents it becomes the context of each. Strata has no MTP drafts with --parallel.
  if [[ "$TWO_AGENT_SYSTEM" == true ]]; then
    CTX=$((CTX / 2))
    : "${MTP:=0}"
  else
    : "${MTP:=1}"
  fi
}

check_host() {
  local flags f miss="" node gpu="" vk
  flags=" $(grep -m1 '^flags' /proc/cpuinfo) "
  for f in avx2 fma bmi1 bmi2 f16c movbe; do [[ "$flags" == *" $f "* ]] || miss+=" $f"; done
  [[ "$flags" == *" abm "* || "$flags" == *" lzcnt "* ]] || miss+=" lzcnt/abm"
  [[ -z "$miss" ]] || die "CPU lacks x86-64-v3 flags:$miss. This image cannot run here; use a newer CPU (or enable these flags in the VM)."
  for node in /dev/dri/renderD*; do [[ -r "$node" && -w "$node" ]] && gpu=$node; done
  [[ -n "$gpu" ]] || die "no readable and writable /dev/dri/renderD*. Pass /dev/dri into the container. With rootless docker the group 'render' is not enough: see 'GPU access with rootless docker' in README.md."
  vk=$(vulkaninfo 2>/dev/null || true)
  [[ "$vk" == *VK_KHR_cooperative_matrix* ]] || warn "no Vulkan device with VK_KHR_cooperative_matrix: prefill will be much slower (check 'docker compose run --rm --entrypoint vulkaninfo llm')."
  log "driver: $(pacman -Q vulkan-radeon)"
}

file_size() { stat -Lc %s "$1" 2>/dev/null || echo 0; }

hf_auth() { [[ -z "${HF_TOKEN:-}" ]] || printf 'Authorization: Bearer %s\n' "$HF_TOKEN"; }

# fetch URL FILE SIZE SHA256: resumable download to FILE.part, renamed to FILE only when verified.
fetch() {
  local url=$1 file=$2 want=$3 sha=$4 part=$2.part have pid secs tries=0 got
  while have=$(file_size "$part"); (( have < want )); do
    log "downloading $file ($have / $want bytes done)"
    curl -fsSL --connect-timeout 30 --speed-limit 1024 --speed-time 120 -C - -H @<(hf_auth) -o "$part" "$url" &
    pid=$! secs=0
    while kill -0 "$pid" 2>/dev/null; do
      sleep 1
      (( ++secs % 30 )) || log "$file: $(file_size "$part") / $want bytes"
    done
    wait "$pid" && break
    if (( $(file_size "$part") > have )); then tries=0; else tries=$((tries + 1)); fi
    (( tries < 10 )) || die "download of $url keeps failing (see the curl errors above). Check the network and HF_TOKEN, then restart: it resumes from $part."
    sleep 5
  done
  log "verifying $file (sha256, can take minutes)"
  have=$(file_size "$part")
  got=$(sha256sum "$part")
  if [[ "$have" != "$want" || "${got%% *}" != "$sha" ]]; then
    rm -f "$part"
    die "$part is corrupt (size $have, expected $want; sha256 ${got%% *}, expected $sha). Deleted it: restart to download again."
  fi
  mv "$part" "$file"
  log "$file: sha256 OK"
}

# Sets model_path (shard 1); downloads the known models if allowed.
prepare_model() {
  local repo rev sub dir f i have need=0 free
  local -a files sizes shas missing=()
  case "$MODEL" in
    unsloth)
      repo=unsloth/Qwen4-35B-A3B-GGUF rev=main sub=UD-Q4_K_M/ dir=/models/qwen4/UD-Q4_K_M
      files=(Qwen4-35B-A3B-UD-Q4_K_M-0000{1,2}-of-00002.gguf)
      sizes=(23664328800 11520258240)
      shas=(d37d19099ff3c2eebc58c0bea9e0919fb4a1a4697d61e6081660762489b5f433
            419b93856e79a6f2338160d98d3b6b75042c57786af92c3010405b7b808dc4b4) ;;
    atomic)  # shard 2 holds the n-gram table (--ple not needed: Strata finds it next to shard 1); HF LFS oids (2026-12-26)
      repo=AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF rev=v6 sub="" dir=/models/atomic-qwen4
      files=(Qwen4-35B-A3B-Uncensored-AD-IQ4_XS-0000{1,2}-of-00002.gguf)
      sizes=(22629933344 12800286912)
      shas=(75b95aff33b71cbe5d90eb971aa3e98864f77eb46bb27321ff096f10f5f51135
            e9fc67c0527a3c4f3e38f58da39378a276bd32f9b4583968964c75e45ac0b1f4) ;;
    *)
      model_path=/models/$MODEL
      [[ -f "$model_path" ]] || die "model $model_path not found. Put the file under MODELS_DIR or fix MODEL."
      return ;;
  esac
  model_path=$dir/${files[0]}

  for i in "${!files[@]}"; do
    f=$dir/${files[i]}
    if [[ -e "$f" || -L "$f" ]]; then
      have=$(file_size "$f")
      [[ "$have" == "${sizes[i]}" ]] || die "$f has size $have, expected ${sizes[i]}. It is left untouched: move or delete it yourself (under MODELS_DIR), then restart."
    else
      missing+=("$i")
      need=$((need + sizes[i] - $(file_size "$f.part")))
    fi
  done
  (( ${#missing[@]} )) || return 0

  [[ "$DOWNLOAD" != 0 ]] || die "model file $dir/${files[missing[0]]} is missing and DOWNLOAD=0. Copy both shards into that directory (under MODELS_DIR), or set DOWNLOAD=1."
  mkdir -p "$dir" && [[ -w "$dir" ]] || die "cannot write to $dir: mount MODELS_DIR read-write and make it writable for the docker user."
  free=$(( $(df -Pk "$dir" | awk 'NR==2{print $4}') * 1024 ))
  (( free >= need + 2000000000 )) || die "not enough disk space in $dir: $free bytes free, need $need for the model plus 2 GB. Free some space or point MODELS_DIR at a larger disk."
  for i in "${missing[@]}"; do
    fetch "https://huggingface.co/$repo/resolve/$rev/$sub${files[i]}" "$dir/${files[i]}" "${sizes[i]}" "${shas[i]}"
  done
}

# Same name as calibration_path() in Strata's src/main.rs.
calibration_file() {
  local stem=${model_path##*/} sfx=-vulkan
  [[ "$DEVICE" != *,* ]] || sfx+=-dev${DEVICE//,/-}
  echo "/cache/rusting_strata/strata-${stem%.gguf}$sfx.json"
}

# Strata writes no json when nothing beats its defaults, so success is remembered separately.
calibrated_marker() {
  local f
  f=$(calibration_file)
  echo "${f%.json}.calibrated"
}

calibrate() {
  log "calibrating for this machine (several minutes)"
  # background + wait so the TERM trap runs at once
  rustingstrata calibrate --model "$model_path" --ctx 32768 --kv q8 --backend vulkan --device "$DEVICE" &
  wait $! || return
  mkdir -p /cache/rusting_strata
  touch "$(calibrated_marker)"
}

json_string() {
  local s=${1//\\/\\\\}
  printf '"%s"' "${s//\"/\\\"}"
}

pi_config() {
  local id=${model_path##*/}
  id=${id%.gguf}
  id=${id%-[0-9][0-9][0-9][0-9][0-9]-of-[0-9][0-9][0-9][0-9][0-9]}
  log "== pi coding agent config (merge into ~/.pi/agent/models.json)"
  cat <<JSON
{
  "\$schema": "https://pi.dev/schemas/models.schema.json",
  "providers": {
    "local-qwen4": {
      "name": "Local Qwen4 (Strata)",
      "baseUrl": "http://127.0.0.1:$PORT/v1",
      "api": "openai-completions",
      "apiKey": $(json_string "$API_KEY"),
      "compat": {"supportsDeveloperRole": false, "supportsReasoningEffort": false, "thinkingFormat": "chat-template",
                 "chatTemplateKwargs": {"enable_thinking": {"\$var": "thinking.enabled"}, "preserve_thinking": true,
                                        "reasoning_effort": {"\$var": "thinking.effort", "omitWhenOff": true}}},
      "models": [{"id": $(json_string "$id"), "name": "Qwen4 35B-A3B local ($((CTX / 1000))K)", "reasoning": true, "input": ["text"],
                  "contextWindow": $CTX, "maxTokens": 16384,
                  "thinkingLevelMap": {"minimal": null, "medium": null, "xhigh": "xhigh"}}]
    }
  }
}
JSON
  log "On another machine, replace 127.0.0.1 with this server's address."
}

configure
check_host
prepare_model

if [[ "$cmd" == calibrate ]]; then
  calibrate || die "calibration failed: see the messages above."
  exit 0
fi
if [[ "$CALIBRATE" != 0 && ! -f "$(calibration_file)" && ! -f "$(calibrated_marker)" ]]; then
  calibrate || warn "calibration failed: serving uncalibrated. Fix the cause and run 'docker compose run --rm llm calibrate' with the server stopped."
fi

args=(serve --model "$model_path" --addr 0.0.0.0:8080 --ctx "$CTX" --kv "$KV" --mtp "$MTP" --gpu --backend vulkan --device "$DEVICE" --no-webui)
[[ -z "${VRAM_MARGIN:-}" ]] || args+=(--vram-margin "$VRAM_MARGIN")
[[ -z "${THREADS:-}" ]] || args+=(--threads "$THREADS")
[[ -z "$KV_HOST" ]] || args+=(--kv-host "$KV_HOST")
[[ -z "$CHUNK" ]] || args+=(--chunk "$CHUNK")
read -r -d '' -a extra <<<"${EXTRA_ARGS:-}" || true

# One line per finished, cut or failed request, shown by the monitor. Trimmed here so that it cannot grow forever.
usage=/usage/requests.jsonl
mkdir -p /usage || warn "cannot create /usage"
if [[ -f "$usage" ]]; then
  { tail -n 5000 "$usage" >"$usage.tmp" && mv "$usage.tmp" "$usage"; } || { warn "cannot trim $usage"; rm -f "$usage.tmp" || true; }
fi
args+=(--usage-log "$usage")
slots=""
if [[ "$TWO_AGENT_SYSTEM" == true ]]; then
  args+=(--parallel 2)
  slots=2x
fi

log "PROFILE=$PROFILE MODEL=$MODEL TWO_AGENT_SYSTEM=$TWO_AGENT_SYSTEM CTX=$slots$CTX KV=$KV KV_HOST=${KV_HOST:-off} CHUNK=${CHUNK:-default} MTP=$MTP"
pi_config
export STRATA_API_KEY=$API_KEY STRATA_VERBOSE=1
[[ -z "${QSA_GATHER:-}" ]] || export STRATA_VK_QSA_GATHER=$QSA_GATHER
exec rustingstrata "${args[@]}" ${extra[@]+"${extra[@]}"}
