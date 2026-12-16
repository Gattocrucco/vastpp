Written by Claude Opus 5.5.

# vastpp

Command-line helpers for renting and using GPU machines on
[vast.ai](https://vast.ai), built on the official `vastai` SDK.

- **`vastpp`**: dashboard of your instances, spend, credit runway, templates,
  and the cheapest offers that pass a set of quality filters. On a terminal it
  then lets you rent, stop, start or destroy.
- **`vastpp sync`**: health-checks every instance (SSH, GPU and CUDA, copies
  between GPUs, AVX, the machine's own internet speed) and writes an ssh `Host` entry for each usable
  one. A freshly rented machine that fails is destroyed and blocklisted, so the
  dashboard stops offering it.
- **`vastpp push`**: pushes the current git branch to `/workspace/<repo>` on an
  instance and runs the repo's `.vastpp/bootstrap.sh` there.
- **`vastpp lease`**: a timer on each instance that destroys it when its lease
  ends, so a forgotten instance stops billing even if your computer is off.

Linux and macOS only. Needs Python 3.14 or later.

## Install

```sh
uv tool install vastpp        # or: pipx install vastpp
```

The `vastai` CLI is handy alongside it, for setting the API key and for anything
vastpp doesn't do: `uv tool install vastai`.

If you use Claude Code, `vastpp skill install` adds the skill that teaches it
to use vastpp (see [Claude Code skill](#claude-code-skill) below).

From a clone of this repository, `make install` installs both the command and
the skill, with the dependency versions pinned in `uv.lock`.

## Setup

1. **API key.** Create one on vast.ai and store it with
   `vastai set api-key <key>`; vastpp reads it the way the `vastai` SDK does
   (the `VAST_API_KEY` environment variable, else
   `~/.config/vastai/vast_api_key`).
2. **SSH key.** Add your public key to your vast.ai account. If its private key
   isn't one ssh uses by default (or loaded in your agent), point
   `ssh.identity_file` at it in the config file (below).
3. **ssh config.** `vastpp sync` writes its `Host` entries to
   `~/.ssh/config_vastpp`. Pull that in by putting this line at the top of
   `~/.ssh/config`, before any `Host` block:

   ```
   Include config_vastpp
   ```

4. **A template** (optional). The dashboard rents with the templates you created
   on vast.ai, plus any listed in `rent.templates`. If there are none, it offers
   vast.ai's recommended ones instead.

## Usage

A typical session:

```sh
vastpp                  # pick an offer and a template, rent (or use vastai create instance)
vastpp sync             # wait for the instance, check it, add `Host vast-<gpu>-<id>`
vastpp push             # in your repo: push the branch and run .vastpp/bootstrap.sh
ssh vast-rtx3060-12345678 'cd /workspace/<repo> && ...'
vastpp                  # destroy the instance when done (or vastai destroy instance)
```

Run `vastpp <subcommand> --help` for the details of each.

### Dashboard

```sh
vastpp                                          # 1 GPU, any VRAM, 32 GiB disk
vastpp --num-gpus 2 --min-gpu-ram 40 --disk 100
```

Offers are sorted by price, which includes the `--disk` storage. Built-in
filters: verified hosts, reliability of at least 0.99, enough CPU cores, RAM,
disk speed, PCIe bandwidth and internet speed (also per tenant, on machines
split among several renters), at least 2 directly mapped ports, no CPUs without
AVX, no blocklisted machines or hosts, and NVLink when asking for several GPUs.
vastpp also runs two searches instead of one, because a single vast.ai search
leaves out some cheap offers.

Without a terminal on stdin (e.g. `vastpp < /dev/null`) the dashboard only
prints, ending with an example `vastai create instance` command.

### sync

`vastpp sync` polls instances that are still booting for up to 5 minutes, or
until vast.ai reports that the container failed to start (e.g. an image that
can't be pulled). Each running instance must accept SSH, pass a GPU check (nvidia-smi, CUDA
initialisation, AVX, and with several GPUs, copies between them that deliver the
data) and download at 200 Mbps or more with at most 250 ms
latency. The internet check runs on the instance itself, against Cloudflare's
speed test and PyPI.

- A usable instance gets a `Host vast-<gpu>-<id>` entry, with user `root`. Its
  host key is pinned to the instance, not to its address, which vast.ai reuses
  across rentals: sync's first connection records it in
  `$XDG_STATE_HOME/vastpp/known_hosts`, and later connections must present the
  same key, even if the address changes. sync forgets the keys of instances
  that no longer exist.
- An instance that fails and was rented in the last hour, with no `Host` entry
  yet, is destroyed (unless `--no-destroy`) and its machine blocklisted.
- An instance that already had a `Host` entry is never destroyed or dropped
  over a failure, which may be transient.
- A failed connection only counts against an instance if this computer's own
  internet works.
- Checking the copies between GPUs takes a little memory on each, which could
  make your jobs run out: on GPUs that already hold memory, or too busy to spare
  it, sync skips the check and the instance passes, with a note saying so.

It exits with status 1 if some instance isn't a usable host. The interactive
dashboard runs it by itself after any change.

### lease

```sh
vastpp lease                          # time left on every host
vastpp lease vast-rtx3060-12345678 2h # the lease ends 2 hours from now
vastpp lease vast-rtx3060-12345678 off
```

A lease is a timer that runs on the instance itself and destroys it when the
lease ends, with the key vast.ai gives each container for that instance only
(your account's key stays on your computer). It fires even if your computer is
off or the session that rented the instance is gone. With `lease.default` in
the config file, `vastpp sync` gives every new usable instance a lease that
long; extend it with `vastpp lease HOST DURATION` while you work.

The end of the lease is stored on the instance, by its clock, in
`/root/.vastpp/lease`, and shown in the instance's vast.ai label (in the
dashboard and the vast.ai console). A container restart stops the timer;
`vastpp sync` starts it again. A stopped instance can't destroy itself, but
then it only bills its storage.

### push

Run in a git repository, on a branch, after `vastpp sync`. It picks a host
(asks if there are several), then on that host:

1. creates `/workspace/<repo>` as a git repository that accepts pushes to its
   checked-out branch, with your git name and email, and with copies of your
   network remotes (such as `origin`);
2. pushes the current branch, the default branch and all tags (only commits
   travel: uncommitted changes stay behind, with a warning);
3. copies `.vastpp/bootstrap.sh` (the version committed on HEAD, else the file
   on disk) to `/workspace/<repo>/bootstrap.sh` and runs it as root.

It refuses if `/workspace/<repo>` already exists; `--replace` deletes it first.
Later, push more commits with `git push <host>:/workspace/<repo> <branch>`.

`.vastpp/bootstrap.sh` typically creates the environment and installs the
project. See [`examples/bootstrap.sh`](https://github.com/Gattocrucco/vastpp/blob/main/examples/bootstrap.sh).

## Configuration

`$XDG_CONFIG_HOME/vastpp/config.toml`, by default
`~/.config/vastpp/config.toml`. Every key is optional; an unknown key is an
error. Command-line flags override it. `vastpp config` prints the file's path
and the settings in effect. All keys, with their defaults:

```toml
[ssh]
identity_file = ""                    # private key for the instances; "" lets ssh choose
config_file = "~/.ssh/config_vastpp"  # where sync writes the Host entries

[offers]                              # defaults of the dashboard's flags
num_gpus = 1
min_gpu_ram = 0                       # GB
disk = 32                             # GiB
extra_criteria = []                   # more search criteria, see below

[rent]
templates = []                        # hashes of templates to offer besides your own

[lease]
default = ""                          # lease sync gives new instances, e.g. "12h"; "" none
```

`extra_criteria` takes criteria in the syntax of `vastai search offers` and adds
them to the built-in ones. One on the same field and operator as a built-in
criterion replaces it:

```toml
[offers]
extra_criteria = ["reliability >= 0.995", "gpu_ram <= 24"]
```

## Blocklist

`$XDG_STATE_HOME/vastpp/blocklist.json` (by default
`~/.local/state/vastpp/`). `vastpp sync` adds machines to it, the dashboard
hides them. To ban a whole host by hand, add it under `hosts`; the format is
strict, any other key is an error:

```json
{
  "machines": {"<machine_id>": {"reason": "...", "added": "<ISO-8601 UTC>", "host_id": 123, "instance_id": 456}},
  "hosts": {"<host_id>": {"reason": "...", "added": "<ISO-8601 UTC>"}}
}
```

## Claude Code skill

A [skill](https://github.com/Gattocrucco/vastpp/blob/main/src/vastpp/claude_skill/SKILL.md) that teaches Claude Code to use
vastpp comes with it. `vastpp skill install` installs it as
`~/.claude/skills/vastpp` (`--dir` for another skills directory). Run it again
after upgrading vastpp; delete the directory to remove the skill.

## Similar tools

Of the thirty or so vast.ai tools on PyPI in December 2026, these overlap most
with vastpp:

- [gpubox](https://github.com/tridao/gpubox) rents GPU machines for CI and
  development on vast.ai and several other clouds. It checks each one (GPU
  model and memory, CUDA, a matrix multiplication), replaces those that fail,
  and keeps failed machines out for a while. It can write ssh config entries,
  and an instance destroys itself when its lease ends.
- [vastly](https://github.com/seamus-fallows/vastly) connects to instances you already
  rented: an ssh config entry for each, your repository cloned and set up
  there, and your editor opened on it. It doesn't rent or check instances.
- [gpuhire](https://github.com/SERGIUSH-UA/gpuhire) runs jobs on vast.ai and other
  services. Before using a vast.ai machine it measures what the machine
  really offers (CPU and memory limits, free GPU memory, download speed), and
  bans bad machines for a time that depends on the failure.
- [gpu4agents](https://github.com/jambuai/gpu4agents) lets coding agents rent
  GPUs on vast.ai, RunPod or Lambda to serve models or run jobs, through a
  skill and MCP tools, and stops idle instances.
- [rungpu](https://pypi.org/project/rungpu/) runs a single job on the
  cheapest suitable vast.ai offer: it uploads your code, runs it, fetches the
  results and destroys the instance.
- [dstack](https://github.com/dstackai/dstack) and
  [SkyPilot](https://github.com/skypilot-org/skypilot) run workloads on many clouds,
  vast.ai among them.

vastpp is for interactive work on vast.ai machines. What it adds:

- Offer filters for what goes wrong on cheap machines: CPUs without AVX, slow
  PCIe, and the bandwidth left to each renter of a machine shared by several.
- After renting, the instance's own internet speed and latency are measured
  from the instance, along with the GPU and CUDA checks; a new instance that
  fails is destroyed and its machine blocklisted.
- From a checked instance to working code: an ssh `Host` entry, then
  `vastpp push` sends your repository with git and runs its bootstrap script.
- A dashboard with your spend, how long your credit lasts, and the cheapest
  offers that pass the filters.
- A Claude Code skill.
- Your account's API key stays on your computer; an instance only ever uses
  its own key, to destroy itself.

## Acknowledgements

Some of vastpp's features follow other tools:

- The lease follows [gpubox](https://github.com/tridao/gpubox): a timer on the
  instance reads when the lease ends from a file, deletes the instance with
  the key vast.ai gives each container, and the instance's label shows the
  end. [rungpu](https://pypi.org/project/rungpu/),
  [gpuhire](https://github.com/SERGIUSH-UA/gpuhire) and
  [vastsparks](https://github.com/kristopolous/spark-vast) also destroy instances
  from within with that key.
- Pinning host keys per instance with ssh's `HostKeyAlias` comes from
  [vastly](https://github.com/seamus-fallows/vastly).
- Excluding blocklisted machines in the offer search itself, with
  `machine_id notin [...]`, comes from
  [gpu4agents](https://github.com/jambuai/gpu4agents) and
  [gpuhire](https://github.com/SERGIUSH-UA/gpuhire).
- Giving up at once on an instance whose container fails to start, from the
  error vast.ai reports while it boots, comes from
  [snakemake-executor-plugin-vastai](https://github.com/bards-ai/snakemake-executor-plugin-vastai).

## License

[MIT](https://github.com/Gattocrucco/vastpp/blob/main/LICENSE)
