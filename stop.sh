#!/usr/bin/env bash
# Stops everything, frees the GPU, and removes the containers and the network. Safe to run again at any time.
# Models, settings, images, calibration and statistics stay. To remove more: "Remove everything" in README.md.
set -euo pipefail
cd /  # by project name only: works without a valid .env, and finds leftover one-off containers too

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
project=coding-agent-kit  # "name" in compose.yaml

docker info >/dev/null 2>&1 || die "the docker daemon does not answer for this user."
docker compose -p "$project" down --remove-orphans || die "docker compose could not stop everything: see the message above."

label="label=com.docker.compose.project=$project"
left=$(docker ps -aq --filter "$label")
# shellcheck disable=SC2086
[[ -z "$left" ]] || docker rm -f $left >/dev/null || die "could not remove these containers: $left"
left=$(docker ps -aq --filter "$label"; docker network ls -q --filter "$label")
[[ -z "$left" ]] || die "still there: $left"
echo "Everything is stopped and the GPU is free. Start again: ./start.sh"
