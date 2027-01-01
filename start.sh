#!/usr/bin/env bash
# Checks this machine, then builds and starts everything and waits until the model answers.
# Safe to run again at any time: it only recreates what changed. Options: ./start.sh --help
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

usage() {
  cat <<'EOF'
Usage: ./start.sh [--check] [--yes] [--test]
  --check   only check the machine and the settings, change nothing
  --yes     do not ask before a model download
  --test    run the smoke test after the start
Settings are in .env (created on the first run); README.md explains them.
EOF
}

check_only=0 yes=0 smoke=0
for arg in "$@"; do
  case "$arg" in
    --check) check_only=1 ;;
    --yes) yes=1 ;;
    --test) smoke=1 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
done

failed=0
step() { printf '\n== %s\n' "$*"; }
ok()   { printf '  ok    %s\n' "$*"; }
note() { printf '  note  %s\n' "$*"; }
warn() { printf '  WARN  %s\n' "$*"; }
bad()  { printf '  FAIL  %s\n' "$*"; failed=1; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# Folder and first shard of the models the llm container knows (see prepare_model in llm/entrypoint.sh).
model_dir()   { case "$1" in unsloth) echo qwen4/UD-Q4_K_M ;; atomic) echo atomic-qwen4 ;; esac; }
model_shard() { case "$1" in unsloth) echo Qwen4-35B-A3B-UD-Q4_K_M ;; atomic) echo Qwen4-35B-A3B-Uncensored-AD-IQ4_XS ;; esac; }
has_model()   { [[ -f "$1/$(model_dir "$2")/$(model_shard "$2")-00001-of-00002.gguf" && -f "$1/$(model_dir "$2")/$(model_shard "$2")-00002-of-00002.gguf" ]]; }
running()     { [[ "$(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null)" == true ]]; }
# Rootless containers lose the groups of the user, so access from this shell proves nothing.
gpu_in_container() { docker run --rm --pull never --network none --device /dev/dri --entrypoint bash codingkit/llm -c 'for n in /dev/dri/renderD*; do [[ -r "$n" && -w "$n" ]] && exit 0; done; exit 1'; }
no_gpu="the llm container cannot open /dev/dri/renderD*. With rootless docker the group 'render' is not enough: see 'GPU access with rootless docker' in README.md."
free_gb()     { local d=$1; while [[ ! -e "$d" ]]; do d=$(dirname "$d"); done; df -Pk "$d" | awk 'NR==2{printf "%d",$4/1048576}'; }

step "Docker"
command -v docker >/dev/null || die "docker is not installed: https://docs.docker.com/engine/install/debian/"
docker info >/dev/null 2>&1 || die "the docker daemon does not answer for this user. Start it, or add yourself to the 'docker' group."
compose=$(docker compose version --short 2>/dev/null) || die "the docker compose plugin is missing (package docker-compose-plugin)."
rootless=0; [[ "$(docker info -f '{{.SecurityOptions}}')" == *rootless* ]] && rootless=1
ok "docker $(docker version -f '{{.Server.Version}}'), compose $compose$( ((rootless)) && echo ', rootless')"

step "Settings"
settings=.env
if [[ ! -f .env ]]; then
  found=""
  for dir in ./models ../models; do
    for m in atomic unsloth; do [[ -n "$found" ]] || ! has_model "$dir" "$m" || found="$m $(realpath "$dir")"; done
  done
  settings=$(mktemp)
  trap 'rm -f "$settings"' EXIT
  cat .env.example >"$settings"
  [[ -z "$found" ]] || printf '\n# Found by start.sh\nMODEL=%s\nMODELS_DIR="%s"\n' "${found%% *}" "${found#* }" >>"$settings"
  if ((check_only)); then note "no .env yet: ./start.sh will create it with these settings."
  else
    cat "$settings" >.env
    ok "created .env from .env.example${found:+, with the model found in ${found#* }}"
  fi
fi
# As compose sees them: the shell wins over .env.
resolved=$(docker compose --env-file "$settings" config --no-env-resolution --environment) || die ".env is not valid: see the message above."
setting() { local v; v=$(sed -n "s/^$1=//p" <<<"$resolved" | tail -n 1); echo "${v:-$2}"; }
model=$(setting MODEL unsloth) models_dir=$(setting MODELS_DIR ./models) profile=$(setting PROFILE 500k)
port=$(setting PORT 8080) monitor_port=$(setting MONITOR_PORT 8081) two=$(setting TWO_AGENT_SYSTEM false)
ok "MODEL=$model MODELS_DIR=$models_dir PROFILE=$profile TWO_AGENT_SYSTEM=$two"

step "Machine"
flags=" $(grep -m1 '^flags' /proc/cpuinfo || true) " missing=""
for f in avx2 fma bmi1 bmi2 f16c movbe; do [[ "$flags" == *" $f "* ]] || missing+=" $f"; done
if [[ -z "$missing" ]]; then ok "CPU: $(nproc) threads, x86-64-v3"
else bad "the CPU lacks$missing. In a VM, set its CPU type to 'host'."; fi

nodes=0 usable=0
for n in /dev/dri/renderD*; do
  [[ -e "$n" ]] || continue
  nodes=$((nodes + 1)); [[ -r "$n" && -w "$n" ]] && usable=$((usable + 1))
done
if ((nodes == 0)); then bad "no /dev/dri/renderD*: the amdgpu driver is not loaded, or the GPU is not passed through to this VM."
elif ((usable == 0 && rootless)); then bad "$no_gpu"
elif docker image inspect codingkit/llm >/dev/null 2>&1 && ! gpu_in_container; then bad "$no_gpu"; fi
vram=0 vram_used=0
for d in /sys/class/drm/card*/device; do
  [[ -r "$d/mem_info_vram_total" ]] || continue
  v=$(($(<"$d/mem_info_vram_total") / 1048576))
  if ((v > vram)); then vram=$v vram_used=$(($(<"$d/mem_info_vram_used") / 1048576)); fi
done
if ((vram >= 15000)); then ok "GPU: AMD with $vram MiB VRAM"
elif ((vram > 0)); then warn "the GPU has only $vram MiB VRAM (16 GB tested): expect it to be slow."
elif ((nodes > 0)); then warn "no AMD GPU found in /sys: only AMD cards were tested."; fi
if ! running coding-agent-llm && ((vram_used > 2000)); then warn "$vram_used MiB VRAM are used by something else: the model needs nearly all of it."; fi

# Rounded as in llm/entrypoint.sh, which makes the decision.
ram=$(awk '/MemTotal/{printf "%d",$2/1048576+0.5}' /proc/meminfo)
if ((ram < 15)); then warn "RAM: $ram GiB. 15 are needed for good speed: experts will be read from the disk."
else ok "RAM: $ram GiB"; fi
if [[ "$profile" == 500k && "$(setting FORCE 0)" != 1 ]] && ((ram < 20)); then
  note "500k context needs 20 GiB RAM: the server will use 131072 tokens instead."
fi
if compgen -G '/sys/bus/virtio/drivers/virtio_balloon/virtio*' >/dev/null; then
  note "this VM has a memory balloon: the host may take RAM away while the server runs. Give the VM a fixed amount."
fi

step "Model and disk"
download=0
case "$model" in
  unsloth|atomic)
    if has_model "$models_dir" "$model"; then ok "model: $models_dir/$(model_dir "$model")"
    elif [[ "$(setting DOWNLOAD 1)" == 0 ]]; then bad "model $model is not in $models_dir/$(model_dir "$model"), and DOWNLOAD=0 forbids the download."
    else
      download=1 free=$(free_gb "$models_dir")
      # A download that was interrupted continues.
      have=$(du -sk "$models_dir/$(model_dir "$model")" 2>/dev/null | awk '{printf "%d",$1/1048576}' || true) need=$((36 - ${have:-0}))
      if ((free >= need)); then note "model $model is not complete in $models_dir: about $((need - 2)) GB will be downloaded ($free GB free)."
      else bad "model $model must be downloaded: $models_dir has $free GB free, $need are needed."; fi
    fi ;;
  *.gguf) if [[ -f "$models_dir/$model" ]]; then ok "model: $models_dir/$model"; else bad "$models_dir/$model does not exist."; fi ;;
  *) bad "MODEL must be unsloth, atomic or a .gguf path under MODELS_DIR, not '$model'." ;;
esac
if ! docker image inspect codingkit/llm >/dev/null 2>&1; then
  free=$(free_gb "$(docker info -f '{{.DockerRootDir}}')")
  if ((free >= 15 + download * 35)); then ok "docker: $free GB free for the images"
  else warn "docker has only $free GB free: building the images needs about 15 GB$( ((download)) && echo ', and the model 35 GB')."; fi
fi

step "Network"
for p in "$port coding-agent-proxy API" "$monitor_port coding-agent-monitor monitor"; do
  read -r number container what <<<"$p"
  if running "$container" && [[ "$(docker port "$container")"$'\n' == *":$number"$'\n'* ]]; then ok "port $number: $what, running"
  elif (exec 3<>"/dev/tcp/127.0.0.1/$number") 2>/dev/null; then bad "port $number ($what) is used by another program. Change it in .env."
  else ok "port $number: $what"; fi
done
if ((rootless)) && [[ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != yes ]]; then
  note "to start the server at boot: loginctl enable-linger $USER && systemctl --user enable docker"
fi

((failed == 0)) || die "fix the FAIL lines above, then run ./start.sh again. Nothing was started."
if ((check_only)); then printf '\nAll checks passed.\n'; exit 0; fi

if ((download && !yes)); then
  [[ -t 0 ]] || die "a 35 GB download is needed. Run ./start.sh --yes to allow it, or set MODEL and MODELS_DIR in .env."
  read -r -p $'\nDownload the model now (35 GB)? [y/N] ' answer
  [[ "$answer" == [yY]* ]] || die "stopped. Set MODEL and MODELS_DIR in .env if you already have a model."
fi

step "Building the images (the first time takes 2 to 10 minutes)"
docker compose build || die "the build failed: see the messages above."
gpu_in_container || die "$no_gpu"

step "Starting"
docker compose up -d || die "docker compose could not start the containers: see the message above."
since=$(docker inspect -f '{{.State.StartedAt}}' coding-agent-llm)
restarts=$(docker inspect -f '{{.RestartCount}}' coding-agent-llm)  # a container that kept running still counts its old failures
echo "Waiting for the model. Ctrl+C stops only the waiting."
# Only the lines that tell how far it is.
docker logs -f --since "$since" coding-agent-llm 2>&1 |
  grep --line-buffered -E '^(WARNING: |ERROR|downloading|verifying|/models/.* bytes|/models/.*sha256|calibrating|PROFILE=)|sample [0-9]+/|\] load(ing|ed) ' |
  sed -uE '/radv is not/d; s/^(.{200}).*/\1/; s/^/  /' &
follower=$!
stop_following() { pkill -P $$ -f 'docker logs -f --since' 2>/dev/null || true; kill "$follower" 2>/dev/null || true; }
trap 'stop_following; [[ "$settings" == .env ]] || rm -f "$settings"' EXIT
until [[ "$(docker inspect -f '{{.State.Health.Status}}' coding-agent-llm)" == healthy ]]; do
  if (($(docker inspect -f '{{.RestartCount}}' coding-agent-llm) > restarts + 1)); then
    sleep 1
    printf '\n' >&2
    docker logs --since "$since" --tail 15 coding-agent-llm 2>&1 | uniq >&2
    die "the server keeps stopping: see the ERROR above. Correct .env, then run ./start.sh again (./stop.sh stops the attempts)."
  fi
  sleep 2
done
sleep 1; stop_following; wait 2>/dev/null || true

if ((smoke)); then step "Smoke test"; docker compose run --rm smoke || die "the smoke test failed."; fi

step "Ready"
addresses=$(hostname -I 2>/dev/null | tr ' ' '\n' | grep -E '^[0-9.]+$' | grep -vE '^172\.(1[6-9]|2[0-9]|3[01])\.' || true)
tailscale=$(tailscale ip -4 2>/dev/null | grep -m1 -E '^[0-9.]+$' || true)
host=${tailscale:-$(head -n 1 <<<"$addresses")}  # for pi: Tailscale if present, else the LAN
addresses+=$'\n'$tailscale
# shellcheck disable=SC2013
for a in $(sort -u <<<"$addresses"); do
  printf '  monitor http://%s:%s   API http://%s:%s/v1\n' "$a" "$monitor_port" "$a" "$port"
done
echo "  API key: API_KEY in .env (default: local). The monitor has no login: anyone who can reach it can read your sessions."
echo
docker logs --since "$since" coding-agent-llm 2>&1 | sed -n '/^== pi coding agent config/,/^}/p' |
  sed "/\"baseUrl\"/s/127\.0\.0\.1/${host:-127.0.0.1}/"
echo "  Copy pi/local-qwen4.ts to ~/.pi/agent/extensions/ on the client too: pi then follows the context size of the running server."
echo
echo "Stop: ./stop.sh    Logs: docker compose logs -f llm    After a change in .env: ./start.sh"
echo "Running with TWO_AGENT_SYSTEM=$two. Switch once: TWO_AGENT_SYSTEM=$([[ "$two" == true ]] && echo false || echo true) ./start.sh    For good: change it in .env"
