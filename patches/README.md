# Patches for RustingStrata
Modifications of [RustingStrata](https://github.com/RustingStudio/RustingStrata) by Vasyl Trefilov, applied while the `llm` image is built.
They make an abandoned prompt stop, and they give the monitor exact data instead of guesses.

**Base:** `main` at `6204c2edd0159ebd983fb3fbc692f23f9556945d` (2026-12-28, v1.9.1 + 113 commits). They fit this commit; any other needs the
steps under "Moving to a newer RustingStrata". Each file is one git commit (`git format-patch`): its header says what it does, why, which
functions it touches, what it does not cover, and what to check when it no longer applies. Later patches need the earlier ones.

| patch | what it does | if it is missing |
|---|---|---|
| `0001` stop reading a prompt | a client that disconnects while its prompt is read stops the reading at the next chunk (seconds). What was read is kept, and a retry continues there | the server reads to the end, up to 24 minutes at 500K tokens, and blocks everyone else |
| `0002` per-request statistics | `active` in `GET /api/stats`; id, tag, slot, waiting time, tokens really read, origin of the cached tokens, expert and draft counts per request | the monitor matches requests by time and size |
| `0003` conversation cache | `cache` in `GET /api/stats`: which conversations are kept in RAM, their size, how many were dropped | no "Conversation cache" card |
| `0004` build label | `--version` and `/props` name the commit and "kit patches" | the page shows only the version |

About 400 added lines, most of them in two new files (`src/active.rs`, `src/cache_report.rs`), so that few of upstream's lines change.
`0001` is the one that changes behaviour. The others only report.

## What the engine reports
Chat requests may carry the header `X-Request-Tag` (1 to 64 of `A-Z a-z 0-9 _ -`; the proxy sets it). Nothing that existed changes.

`GET /api/stats` has two new fields:
```
"active": [ { "id", "tag", "state": "queued" | "reading" | "generating", "slot", "stream", "arrived", "started",
              "prompt_tokens", "cached_tokens", "read_tokens", "reply_tokens", "prefill_tok_s", "decode_tok_s" } ]   by arrival
"cache":  { "ram_used", "ram_cap", "evicted", "states": [ { "tokens", "bytes", "system" } ] }   newest first, at most 32; or null
```
Its `recent` entries and the lines of `--usage-log` also have:

| field | meaning |
|---|---|
| `id`, `tag`, `slot` | the request number in the log and in `chatcmpl-<id>`, the client's tag, the slot |
| `queue_ms` | waiting time before the model took the request |
| `read_tokens` | prompt tokens really read; less than prompt minus cached when the client left |
| `reuse` | where the cached tokens came from: `continued` (still in the GPU), `parked` (from RAM), `branch` (an earlier point), `system` (only the system prompt), `none` |
| `experts`, `drafts` | `[hits, misses]` and `[proposed, accepted]` of this request; null with `--parallel`, where they cannot be separated |

A client that left has `"finish": "client_gone"`. If that happened while the prompt was read, upstream writes the time into `decode_ms`.

## Is it working?
```bash
docker compose exec llm rustingstrata --version        # rustingstrata 1.9.1 (6204c2e, kit patches)
curl -s -H "Authorization: Bearer local" http://127.0.0.1:8080/api/stats | python3 -m json.tool | grep -A3 -E '"(active|cache)"'
```
For `0001`: send a long prompt (more than 10,000 tokens), stop the client after a few seconds, and look at `docker compose logs llm`.
`prefill cancelled: the client left, N of M tokens read` must appear within seconds. Send the same prompt again: about N tokens are cached,
and the answer is right. This is the check that matters after every update, because a mistake here would give wrong answers, not an error.

## Moving to a newer RustingStrata
There are no nightly builds; `main` moves daily. You need git and docker. `KIT` is this kit's folder.

1. **Look first.** Read the upstream release notes and check the table above: a patch that upstream has taken over is no longer needed.
   ```bash
   git clone https://github.com/RustingStudio/RustingStrata.git strata && cd strata
   git log --oneline 6204c2e..origin/main -- src/serve.rs src/main.rs src/gpu_model.rs src/gpu_model/prefill.rs
   ```
2. **Rebase the patches.** They are normal git commits, so git can merge most changes by itself:
   ```bash
   git checkout -b kit 6204c2edd0159ebd983fb3fbc692f23f9556945d
   git am KIT/patches/*.patch
   git rebase --onto <new commit> 6204c2edd0159ebd983fb3fbc692f23f9556945d kit
   ```
   On a conflict: open the files git names, keep upstream's version and put the patch's lines back in, then `git add` and
   `git rebase --continue`. `git rebase --skip` drops a patch that upstream already has. The header of the patch says what its
   lines must achieve and what to check.
3. **Test the code** (needs about 10 GB of free disk):
   ```bash
   docker run --rm -v "$PWD":/src -w /src -e CARGO_TARGET_DIR=/tmp/t rust:1-trixie cargo test --release --locked
   ```
4. **Write the patches back** and pin the new commit:
   ```bash
   rm KIT/patches/*.patch && git format-patch <new commit> -o KIT/patches
   ```
   Change the commit in `llm/Dockerfile` (`ARG STRATA_REF`), `compose.yaml` (`STRATA_REF`), `.env.example`, and in this file.
5. **Build and check.** Keep the working image, so that you can go back:
   ```bash
   cd KIT && docker tag codingkit/llm codingkit/llm:previous
   ./start.sh --test
   ```
   Then do the checks under "Is it working?".

**Going back:** `docker tag codingkit/llm:previous codingkit/llm && docker compose up -d`.
**In a hurry:** `STRATA_REF=<new commit>` and `STRATA_PATCHES=0` in `.env` build plain upstream. The proxy and the monitor work without the
patches and show less.

## Known limits
* `0001` works between chunks (4096 tokens, 2048 with `PROFILE=500k`), so the stop takes up to one chunk. It does not cover image prompts,
  a model split over several GPUs or `--rpc`: those are read to the end as before.
* Without `--parallel`, a request that waits in the queue and whose client has left stays in `active` until its turn.
* The branches that the engine keeps for rewinding a conversation are not in `cache`.

## License
RustingStrata is under the RustingStrata License 1.0, and so are these patches: [LICENSE.md](LICENSE.md). Copyright (c) 2026 Vasyl Trefilov for RustingStrata. If you pass on
a patched copy or image, keep that license, name Vasyl Trefilov as the original author, and describe the modifications: this folder does that, and the image holds a
copy in `/usr/share/licenses/rustingstrata/`.
