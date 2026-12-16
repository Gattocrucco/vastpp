---
name: vastpp
description: Rent and use cloud GPU machines on vast.ai. Use when a task needs an NVIDIA GPU or CUDA, which this machine lacks, or when the user mentions vast.ai, vastai, vastpp, or a vast-* ssh host.
---

# vast.ai with vastpp

`vastpp` is a CLI on top of the vast.ai SDK; the stock `vastai` CLI is needed
alongside it for renting non-interactively. Read the source when this skill or
`--help` don't answer something: it's small, and with uv it's under
`$(uv tool dir)/vastpp/lib/python*/site-packages/vastpp/`.

| Command       | Does |
|---------------|------|
| `vastpp`      | Dashboard: instances, monthly spend, credit runway, templates to rent with, cheapest suitable offers. Interactive rent/stop/start/destroy menu only on a TTY. |
| `vastpp sync` | Probes every instance (SSH, GPU/CUDA, copies between GPUs, AVX, internet speed) and writes a `Host` entry per healthy box to the ssh config file (default `~/.ssh/config_vastpp`). Destroys and blocklists freshly rented duds. |
| `vastpp push` | Pushes the current branch to `/workspace/<repo>` on a host and runs `.vastpp/bootstrap.sh` there. |
| `vastpp lease` | Shows or sets when each instance destroys itself (a timer on the instance). |
| `vastpp config` | Shows the config file's path and the settings in effect. |

Typical flow: `vastpp` → rent with `vastai` → `vastpp sync` →
`vastpp lease <host> <time>` → `vastpp push` → work over `ssh` / `git push` →
copy results → destroy with `vastai` → `vastpp sync`.

## Things to be careful about

- DO NOT destroy instances you didn't rent, only destroy yours.
- Cost: a cheap vm is one that costs 0.10 $/hour or less, something like 1 $/hour is expensive. Use the cheapest thing that fits, and destroy it when done. Ask for explicit permission before renting expensive stuff.
    - Right after `vastpp sync` registers your instance, set its lease to how long you expect to need it, plus a margin: `vastpp lease <host> 2h`. The instance destroys itself when the lease ends, even if your session dies; extend the lease while you work. `vastpp sync` may already have given it the default lease from the config, which is usually longer than needed.
    - If you need to keep something alive after using it (for example, if you ask the user "should I also run benchmark so-and-so on the same machine?"), estimate the value of keeping it on and the cost to keep it on, and set the lease to balance them. Tell the user you left something running, and when its lease ends.
    - Never extend or remove the lease of an instance you didn't rent.
- Disk space: the dashboard prices offers with 32 GiB of disk unless the config
  says otherwise, which is typically plenty; consider if you need more when
  renting to avoid bad surprises later.
- `vastpp push --replace` wipes `/workspace/<repo>` on the host.
- Never print the API key (`VAST_API_KEY`, or `~/.config/vastai/vast_api_key`),
  and don't pass `--explain` to `vastai`: it echoes request URLs that contain
  the key. Never print an instance's own secrets either: its API key
  (`instance_api_key` in the response of `vastai create instance`,
  `CONTAINER_API_KEY` on the instance) and the token of its web portal
  (`jupyter_token` in `vastai show instances --raw`).
- The config file is the user's: read it, but don't change it unless asked.

## `vastpp`: dashboard

```sh
vastpp < /dev/null                                   # defaults from the config file
vastpp --num-gpus 2 --min-gpu-ram 40 --disk 100 < /dev/null
```

Without a TTY on stdin it only prints, it never acts. Sections:

- **Current instances** incl. spend rate
- **Monthly outflow, credit remaining, runway.**
- **Templates** to create the vm: the user's own plus those in the config; if
  there are none, vast.ai's recommended ones
- **Top offers** cheapest first: offer id, price per hour (header `/hr`, in
  cents like `8.5c` or `12c` below $1, else in dollars like `1.2$`), $/mo, GPU,
  VRAM, dlperf, compute capability, architecture, vCPUs, CPU model, RAM, location.
  vCPUs and RAM show as `ours/machine total`. Prices include the `--disk` storage.
- **Example rent command**

Offers are pre-filtered: verified hosts, reliability >= 0.99, enough
CPU/RAM/disk/PCIe bandwidth, >= 2 direct ports, no AVX-less CPUs, no blocklisted
machines or hosts, enough per-tenant download bandwidth, and NVLink when
`--num-gpus > 1`, plus any `extra_criteria` in the config. It runs two searches,
a broad one and one capped at the 10th cheapest price, because a single vast.ai
search leaves out some cheap offers; so it finds cheaper ones than a plain
`vastai search offers`.

## Renting and managing instances with `vastai`

The interactive menu needs a TTY, so call `vastai` directly:

```sh
vastai create instance <offer_id> --template_hash <hash> --disk <GiB> --cancel-unavail --raw | jq '{success, new_contract, error, msg}'
vastai stop instance <id>
vastai start instance <id>
vastai destroy instance <id> -y
vastai show instances --raw | jq '[.[] | {id, machine_id, host_id, cur_state, label}]'
```

- Keep the `jq` filters: create's full response holds the new instance's API
  key, and each instance in `show instances` holds its portal token and the
  template's environment variables. Add the fields you need to the filter.
- `--cancel-unavail` makes create fail cleanly if the offer is gone instead of
  leaving a half-created instance. If create still answers `"success": false`,
  destroy the `new_contract` id it returns.
- After any of these, run `vastpp sync` (the interactive dashboard does that by
  itself).

## `vastpp sync`: health check and ssh config

```sh
vastpp sync                 # default: destroy bad fresh rentals
vastpp sync --no-destroy    # only report what it would destroy
```

- Polls booting instances for up to 5 minutes, plus probe time: give it a
  ~10 minute Bash timeout or run it in the background.
- Each healthy box becomes `Host vast-<gpuslug>-<id>` (`vast-<id>` without a GPU)
  in the ssh config file, which `~/.ssh/config` includes. User `root`; the
  host key is pinned per instance, so "REMOTE HOST IDENTIFICATION HAS CHANGED"
  means a different server answered: stop and tell the user, don't remove the
  pin yourself. List hosts with
  `grep '^Host ' ~/.ssh/config_vastpp` (or the `ssh.config_file` from the config).
- A fresh rental (no previous `Host` entry, under 1 h old) that fails (no SSH,
  broken GPU/CUDA, copies between its GPUs that fail, hang or corrupt the data,
  no AVX, internet under 200 Mbps or over 250 ms latency) is destroyed and its
  machine blocklisted, so the dashboard stops offering it.
  Hosts that were already registered are never destroyed or dropped over a
  transient failure.
- Exit status 1 means at least one instance is not a usable host; the reasons are
  in the `note:` / `warning:` lines on stderr.
- Concurrent runs serialize on a lock and wait for each other.

## `vastpp lease`: the instance destroys itself when its lease ends

```sh
vastpp lease                 # time left on every host
vastpp lease <host> 2h       # the lease ends 2 hours from now (12h, 1h30m, 2d)
vastpp lease <host> off      # no lease
```

- The timer runs on the instance and deletes it with that instance's own key,
  so it fires even if your session or this computer is gone.
- The end shows in the instance's vast.ai label, so the dashboard lists it.
- "its timer is NOT running" (e.g. after a container restart): set the lease
  again, or run `vastpp sync`, to start it.

## `vastpp push`: push the repo and bootstrap

Run inside the repo, on a branch (not detached HEAD), after `vastpp sync`.
Needs git `user.name`/`user.email` and a `.vastpp/bootstrap.sh`: the version
committed on HEAD wins; if HEAD has none, the working-tree file is used, so it
may stay untracked.

1. Picks a host from the ssh config file: automatic when there is only one,
   otherwise it prompts for its number (order of the `Host` lines). Without a
   TTY, pipe the choice: `echo 2 | vastpp push`. Empty input or EOF exits 0
   without doing anything.
2. Adds a git remote named after the host and prunes those of hosts that no
   longer exist, as a convenience for the user only: where `.git/config` is
   read-only (e.g. in a sandbox) it warns and goes on. Don't rely on it.
3. On the host: `git init` in `/workspace/<repo>` with
   `receive.denyCurrentBranch updateInstead`, the same git identity, and copies
   of the local network remotes such as `origin` (the box usually has no
   credentials to reach them).
4. Pushes to the address `<host>:/workspace/<repo>` the current branch, the
   default branch (when `origin/HEAD` is set) and all tags. Only commits travel:
   uncommitted changes stay behind with a warning, so copy them separately if
   needed.
5. Copies the script to `/workspace/<repo>/bootstrap.sh` and runs it there with
   `bash` as root over `ssh -t`, streaming its output; `vastpp push` exits with
   its status.

It refuses if `/workspace/<repo>` already exists; `--replace` deletes it first
(and errors if it doesn't exist, so it can't silently hit the wrong host).
Bootstrap can take many minutes (venv, CUDA wheels): run it in the background
or with a long timeout. Under the Bash tool, ssh's "Pseudo-terminal will not be
allocated" warning is harmless.

## Working on the host afterwards

- Run commands: `ssh <host> 'cd /workspace/<repo> && <cmd>'`. Start anything long
  detached on the host (for example, `tmux new -d -s run '<cmd> 2>&1 | tee log'`, or
  `nohup <cmd> > log 2>&1 &`) so it survives a dropped connection, then poll the log.
- Git to and from the host always goes by address, `<host>:/workspace/<repo>`,
  never by remote name (the remote `vastpp push` tries to add may not exist).
- Update the code: copy dirty files, or commit locally then
  `git push <host>:/workspace/<repo> <branch>`. The host's checkout updates in
  place; the push is refused if tracked files there have uncommitted edits.
  Re-running bootstrap needs `vastpp push --replace`.
- Fetch results: copy them back, e.g., `rsync -av <host>:/workspace/<repo>/<path> <dest>`, or commit
  on the host and `git fetch <host>:/workspace/<repo> <branch>` (lands in `FETCH_HEAD`).

## Writing `.vastpp/bootstrap.sh`

It runs as root, with bash, in `/workspace/<repo>`, on the template's image.
It usually builds the environment and installs the project. A minimal one:

```sh
#!/bin/sh
set -ex
# CUDA major version reported by the driver ("12", "13", ...); empty if no GPU
CUDA_VERSION=$(nvidia-smi 2>/dev/null | grep -o 'CUDA Version: [0-9]*' | cut -d' ' -f3)
uv venv --python=3.14 --clear
if [ -n "$CUDA_VERSION" ]; then
    uv pip install -e ".[cuda${CUDA_VERSION}]"
else
    uv pip install -e .
fi
```

Known gotchas:

- Some images put an old system CUDA on `LD_LIBRARY_PATH`, which shadows the pip
  CUDA wheels (`import jax` fails with e.g. "Unable to load cuSPARSE"). Fix: strip
  `/usr/local/cuda*` from `LD_LIBRARY_PATH`, also in `/etc/environment`.
- On multi-GPU boxes, a broken interconnect makes collectives hang or crawl.
  `vastpp sync` checks only that copies between GPUs deliver the data, not their
  speed: a quick timed all-reduce in bootstrap catches the rest.

## Config file

`vastpp config` prints its path (`$XDG_CONFIG_HOME/vastpp/config.toml`, by
default `~/.config/vastpp/config.toml`) and every setting, marking the defaults:
the ssh key and ssh config file, the dashboard's default flags, extra offer
search criteria, and extra templates.

## Blocklist

`~/.local/state/vastpp/blocklist.json` (under `$XDG_STATE_HOME` if set), read
by the dashboard and written by `vastpp sync`. The schema is strict, with exact
keys only; any deviation makes both error out:

```json
{
  "machines": {"<machine_id>": {"reason": "…", "added": "<ISO-8601 UTC>", "host_id": 123, "instance_id": 456}},
  "hosts": {"<host_id>": {"reason": "…", "added": "<ISO-8601 UTC>"}}
}
```

To ban a whole host by hand, add a `hosts` entry; get the `host_id` from
`vastai show instances` (above).
