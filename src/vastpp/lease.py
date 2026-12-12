"""Leases: a timer on each instance that destroys it when its lease ends.

  vastpp lease                   show the lease of every host
  vastpp lease HOST              show the lease of HOST
  vastpp lease HOST DURATION     end the lease DURATION from now (12h, 1h30m, 2d)
  vastpp lease HOST off          remove the lease

A forgotten instance keeps billing. The timer runs on the instance itself, so
it fires even if this computer is off, or the session that rented the instance
is gone. It deletes the instance with the key vast.ai gives each container,
which works on that one instance only: your account's key never leaves this
computer. `vastpp sync` gives each new usable instance a lease of lease.default
from the config file (none if unset), and restarts the timer of an instance
whose container restarted.

The end of the lease is kept on the instance, in /root/.vastpp/lease, by the
instance's clock, and shown in its vast.ai label, which the dashboard and the
vast.ai console display. HOST is a host name from the ssh config file, or an
instance id.
"""

import datetime as dt
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from vastpp import api, config

REMOTE_TIMEOUT_S = 60
LABEL_SLACK = dt.timedelta(minutes=2)

# The timer, installed as /root/.vastpp/lease-timer.sh. The key goes to curl on
# stdin, or to python3 in its environment, never on a command line, where any
# process on the instance could read it.
TIMER = r"""# Installed by vastpp: destroys this instance once the Unix time in
# /root/.vastpp/lease has passed ("off": never), with the key vast.ai gives the
# container, which works on this instance only. See `vastpp lease`.
dir=/root/.vastpp
echo $$ > "$dir/lease.pid"
env1() { tr '\0' '\n' < /proc/1/environ | sed -n "s/^$1=//p"; }
url="https://console.vast.ai/api/v0/instances/$(env1 CONTAINER_ID)/"
destroy() {
    if command -v curl > /dev/null; then
        env1 CONTAINER_API_KEY | sed 's/^/Authorization: Bearer /' |
            curl -sS -m 30 -X DELETE -H @- -o /dev/null -w '%{http_code}\n' "$url"
    else
        KEY=$(env1 CONTAINER_API_KEY) python3 -c '
import os, sys, urllib.request as u
req = u.Request(sys.argv[1], method="DELETE",
                headers={"Authorization": "Bearer " + os.environ["KEY"]})
print(u.urlopen(req, timeout=30).status)' "$url"
    fi
}
while :; do
    end=$(cat "$dir/lease" 2> /dev/null) || end=
    case $end in
        '' | *[!0-9]*) ;;
        *)
            if [ "$(date +%s)" -ge "$end" ]; then
                echo "$(date -u +%FT%TZ) lease ended, destroying" >> "$dir/lease.log"
                destroy >> "$dir/lease.log" 2>&1
            fi
            ;;
    esac
    sleep 30
done
"""

# Run on the instance as `sh -s -- ACTION SECONDS`, see remote_command.
REMOTE = r"""set -eu
action=$1
seconds=$2
dir=/root/.vastpp
now=$(date +%s)
write_lease() {
    mkdir -p "$dir"
    echo "$1" > "$dir/lease.new"
    mv "$dir/lease.new" "$dir/lease"
}
case $action in
    set) write_lease $((now + seconds)) ;;
    off) write_lease off ;;
    ensure)
        if [ ! -e "$dir/lease" ] && [ "$seconds" -gt 0 ]; then
            write_lease $((now + seconds))
        fi
        ;;
    show) ;;
    *) echo "unknown action $action" >&2; exit 2 ;;
esac
lease=$(cat "$dir/lease" 2> /dev/null || echo none)
running=no
pid=$(cat "$dir/lease.pid" 2> /dev/null || true)
if [ -n "$pid" ] && grep -q lease-timer "/proc/$pid/cmdline" 2> /dev/null; then
    running=yes
fi
case $lease in
    '' | *[!0-9]*) ;;
    *)
        if [ "$running" = no ] && [ "$action" != show ]; then
            cat > "$dir/lease-timer.new" << 'VASTPP_TIMER'
@TIMER@VASTPP_TIMER
            mv "$dir/lease-timer.new" "$dir/lease-timer.sh"
            if command -v setsid > /dev/null; then
                setsid sh "$dir/lease-timer.sh" < /dev/null > /dev/null 2>&1 &
            else
                nohup sh "$dir/lease-timer.sh" < /dev/null > /dev/null 2>&1 &
            fi
            running=yes
        fi
        ;;
esac
if command -v curl > /dev/null; then
    tool=curl
elif command -v python3 > /dev/null; then
    tool=python3
else
    tool=none
fi
echo "VASTPP-LEASE $lease $running $now $tool"
""".replace("@TIMER@", TIMER)

_STATUS_RE = re.compile(
    r"^VASTPP-LEASE (\d+|off|none) (yes|no) (\d+) (curl|python3|none)$", re.MULTILINE
)
_LABEL_RE = re.compile(r"^vastpp lease ends (\d{4}-\d\d-\d\d \d\d:\d\d) UTC$")


class LeaseError(RuntimeError):
    """The lease of an instance couldn't be read or changed."""


@dataclass(frozen=True)
class Lease:
    """An instance's lease, by the instance's own clock."""

    end: int | None  # Unix time; None: no lease
    off: bool  # removed on purpose, as opposed to never set
    timer_running: bool
    now: int  # the instance's clock when asked
    tool: str  # what the timer can delete the instance with: curl, python3, none

    def end_utc(self, asked_at: dt.datetime) -> dt.datetime | None:
        """The end by this computer's clock, given when the instance was asked."""
        if self.end is None:
            return None
        return asked_at + dt.timedelta(seconds=self.end - self.now)


def remote_command(action: str, seconds: int = 0) -> str:
    """The command that runs REMOTE, which must be its stdin.

    set: the lease ends `seconds` from now; off: remove the lease; ensure: give
    an instance that never had a lease one of `seconds` (0: none); show: change
    nothing. All but show then start the timer if there is a lease and it isn't
    running.
    """
    return f"sh -s -- {action} {seconds}"


def parse_status(stdout: str) -> Lease:
    match = _STATUS_RE.search(stdout)
    if not match:
        raise LeaseError("no status from the instance")
    lease, running, now, tool = match.groups()
    return Lease(
        end=int(lease) if lease.isdigit() else None,
        off=lease == "off",
        timer_running=running == "yes",
        now=int(now),
        tool=tool,
    )


def run_on_instance(ssh_cmd: Sequence[str]) -> tuple[Lease, dt.datetime]:
    """Run REMOTE with ssh_cmd, which ends with a remote_command.

    Returns the lease and when it was read, by this computer's clock.
    """
    try:
        result = subprocess.run(
            ssh_cmd,
            input=REMOTE,
            text=True,
            capture_output=True,
            check=False,
            timeout=REMOTE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        raise LeaseError("ssh timed out") from None
    asked_at = dt.datetime.now(dt.UTC)
    if result.returncode != 0:
        lines = result.stderr.strip().splitlines()
        raise LeaseError(lines[-1] if lines else f"exit status {result.returncode}")
    return parse_status(result.stdout), asked_at


def fmt_duration(seconds: int) -> str:
    """Like 2d3h, 11h52m, 5m, 40s: the two largest units."""
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if seconds >= size or (unit == "s" and not parts):
            parts.append(f"{seconds // size}{unit}")
            seconds %= size
    return "".join(parts[:2])


def describe(lease: Lease, asked_at: dt.datetime) -> str:
    if lease.end is None:
        return "lease off" if lease.off else "no lease"
    end = lease.end_utc(asked_at)
    left = lease.end - lease.now
    if left > 0:
        text = f"lease ends in {fmt_duration(left)} ({end:%Y-%m-%d %H:%M} UTC)"
    else:
        text = f"lease ended {fmt_duration(-left)} ago, the instance is being destroyed"
    if not lease.timer_running:
        text += "; its timer is NOT running (set the lease again to start it)"
    if lease.tool == "none":
        text += "; no curl or python3 on the instance, so the timer can't destroy it"
    return text


def label_for(end_utc: dt.datetime) -> str:
    return f"vastpp lease ends {end_utc:%Y-%m-%d %H:%M} UTC"


def new_label(current: str | None, end_utc: dt.datetime | None) -> str | None:
    """The label showing a lease that ends at end_utc, or None to keep current.

    A label that isn't vastpp's own is replaced to show a lease, but never
    cleared.
    """
    match = _LABEL_RE.match(current or "")
    if end_utc is None:
        return "" if match else None
    if match:
        shown = dt.datetime.strptime(match[1], "%Y-%m-%d %H:%M").replace(tzinfo=dt.UTC)
        if abs(shown - end_utc) <= LABEL_SLACK:
            return None
    return label_for(end_utc)


def update_label(inst: Mapping, lease: Lease, asked_at: dt.datetime) -> None:
    label = new_label(inst.get("label"), lease.end_utc(asked_at))
    if label is not None:
        api.label_instance(inst["id"], label)


def ensure_all(jobs: Iterable[tuple[str, Mapping, Sequence[str]]]) -> None:
    """For sync: start the instances' timers and show their leases.

    jobs are (host name, instance, ssh command running remote_command("ensure",
    ...)). A problem is a warning: the lease is a safety net, not a reason for
    sync to fail.
    """

    def one(job: tuple[str, Mapping, Sequence[str]]) -> str | None:
        name, inst, cmd = job
        try:
            lease, asked_at = run_on_instance(cmd)
            update_label(inst, lease, asked_at)
        except (LeaseError, api.VastApiError) as err:
            print(f"warning: lease of {name}: {err}", file=sys.stderr)
            return None
        return None if lease.end is None else f"  {name}: {describe(lease, asked_at)}"

    with ThreadPoolExecutor(max_workers=8) as pool:
        lines = [line for line in pool.map(one, jobs) if line]
    if lines:
        print("Leases:")
        print("\n".join(lines))


def run(*, host: str | None, duration: str | None) -> int:
    """`vastpp lease`: exits 1 if some host couldn't be reached."""
    # sync imports this module; push pulls in nothing of the sort
    from vastpp import push, sync

    if duration is None:
        action, seconds = "show", 0
    elif duration == "off":
        action, seconds = "off", 0
    else:
        try:
            action, seconds = "set", config.parse_duration(duration)
        except ValueError as err:
            print(f"error: {err}", file=sys.stderr)
            return 2
    path = config.load().ssh.config_path
    hosts = push.read_hosts(path)
    if host is None:
        targets = hosts
    elif host in hosts:
        targets = [host]
    else:
        by_id = {sync.instance_id_of(h): h for h in hosts}
        if not host.isdigit() or int(host) not in by_id:
            print(f"error: no host {host!r} in {path}", file=sys.stderr)
            return 2
        targets = [by_id[int(host)]]
    if not targets:
        print(f"no hosts in {path}")
        return 0
    instances = {} if action == "show" else {i["id"]: i for i in api.show_instances()}

    def one(target: str) -> tuple[str, bool]:
        try:
            lease, asked_at = run_on_instance(
                ["ssh", target, remote_command(action, seconds)]
            )
        except LeaseError as err:
            return f"{target}: error: {err}", False
        inst = instances.get(sync.instance_id_of(target))
        if inst is not None:
            try:
                update_label(inst, lease, asked_at)
            except api.VastApiError as err:
                print(f"warning: label of {target}: {err}", file=sys.stderr)
        return f"{target}: {describe(lease, asked_at)}", True

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(one, targets))
    for line, _ in results:
        print(line)
    return 0 if all(ok for _, ok in results) else 1
