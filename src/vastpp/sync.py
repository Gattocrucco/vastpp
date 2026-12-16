"""Probe the current instances and write an ssh config Host entry per usable one.

Fetches the instances, probes each one for SSH plus a lightweight GPU/CPU health
check (AVX, nvidia-smi sanity, real CUDA init, copies between GPUs that deliver
the data, skipped on GPUs in use) and a connectivity probe (the box's own
internet latency/throughput, measured box-side against real CDNs), and generates
Host entries named `vast-<gpu_slug>-<id>` (or `vast-<id>` if the machine has no
GPU) only for the ones that pass. They go to the file set by
ssh.config_file (default ~/.ssh/config_vastpp), which ~/.ssh/config must pull in
with an `Include` directive.

Instances that connect but fail the GPU health check or the connectivity probe
-- and freshly-rented boxes that expose an SSH address but never accept a
connection within the poll window -- are skipped and their machine_id is
recorded in the blocklist so the dashboard stops offering that hardware.
Connectivity-based verdicts (bad network, no SSH) are only trusted after a
local check against the same reliable download targets succeeds, so a wonky
uplink on *our* side can never condemn a machine.

Newly-rented instances (those without an existing Host entry) that never become
a usable host within the poll window are *destroyed* by default, so a garbage VM
stops costing money the moment we give up on it. Pre-existing hosts are never
destroyed -- a transient failure keeps the entry, and an entry only disappears
once vast.ai stops reporting the instance entirely. Pass --no-destroy to just
report what would be destroyed instead.
"""

import base64
import contextlib
import datetime as dt
import enum
import fcntl
import functools
import os
import re
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from vastpp import api, config, lease
from vastpp.blocklist import BLOCKLIST_PATH, MachineBlock, add_bad_machines

POLL_INTERVAL_S = 10
POLL_INTERVAL_BACKOFF = 1.5
POLL_TIMEOUT_S = 300
SSH_CONNECT_TIMEOUT_S = 10
GPU_PROBE_TIMEOUT_S = 60
NET_PROBE_TIMEOUT_S = 120
# Pause before the single destroy retry, to ride out a transient API blip.
DESTROY_RETRY_INTERVAL_S = 3

# A failed instance is only auto-destroyed if it is younger than this (its age
# comes from the `start_date` epoch; see instance_age_s). This is a safety net,
# not the main gate: the main gate is "was it already a registered host?". But if
# the ssh config file is ever lost every instance looks new, so the age cap keeps
# a transient blip from destroying long-lived (established) boxes that may hold
# data. New rentals under test are only minutes old, so 1h never gets in the way.
DESTROY_MAX_AGE_S = 3600

# Whole-sync mutex (see _hold_lock): lives in the per-user state dir next to the
# blocklist, so a dev checkout and the installed tool share one lock.
LOCK_PATH = config.STATE_DIR / "sync.lock"

# Each instance's host key is pinned under an alias of its own instead of its
# address: vast.ai reuses IP:port across rentals, so keys filed by address would
# clash all the time, and a restarted instance may get a new address. The first
# connection, sync's own SSH probe, records the key (trust on first use); later
# ones must present the same, so a stale Host entry or a man in the middle can't
# pass for the box. The file lives in the state dir, not in ~/.ssh: ssh only
# reads it for these Host entries, and nothing in it can run code.
KNOWN_HOSTS_PATH = config.STATE_DIR / "known_hosts"
HOST_KEY_CHANGED = "host key changed"
_KNOWN_HOSTS_ALIAS_RE = re.compile(r"^vastpp-(\d+)\s")


def fetch_instances() -> tuple[dict, ...]:
    return api.show_instances()


@dataclass(frozen=True)
class DestroyOutcome:
    """Result of a destroy sweep: which instance ids went away, which refused."""

    destroyed: tuple[int, ...]
    failed: tuple[int, ...]  # still billing -- the caller shouts about these


def destroy_instances(ids: Sequence[int]) -> DestroyOutcome:
    """Destroy each instance via the SDK's destroy_instance, retrying once.

    Done one id at a time so a single failure (already gone, transient API error)
    neither aborts the rest nor hides which ones survived. Whatever fails the
    first pass is retried once after a short pause, so a transient API blip does
    not get an instance wrongly reported as still-billing.
    """
    destroyed: list[int] = []
    last_error: dict[int, str] = {}
    remaining = list(ids)  # mutable copy we pop from
    for attempt in range(2):  # initial pass + at most one retry
        if not remaining:
            break
        if attempt:
            time.sleep(DESTROY_RETRY_INTERVAL_S)
        retry: list[int] = []
        while remaining:
            iid = remaining.pop()
            try:
                api.destroy_instance(iid)
            except Exception as exc:  # noqa: BLE001 -- one bad id must not abort the rest
                last_error[iid] = api.scrub(str(exc)).strip()
                retry.append(iid)
            else:
                destroyed.append(iid)
        remaining = retry
    for iid in remaining:
        print(
            f"error: failed to destroy instance {iid}: {last_error[iid]}",
            file=sys.stderr,
        )
    return DestroyOutcome(destroyed=tuple(destroyed), failed=tuple(remaining))


@dataclass(frozen=True)
class SshEndpoint:
    """A directly reachable SSH endpoint (host:port) of an instance."""

    ip: str
    port: int
    instance_id: int


def host_key_alias(instance_id: int) -> str:
    return f"vastpp-{instance_id}"


def ssh_config_arg(value: str) -> str:
    """Quote an argument for an ssh config line (or -o) if it has whitespace."""
    return f'"{value}"' if any(c.isspace() for c in value) else value


def tilde_path(path: Path) -> str:
    """path with the home dir written as ~, which ssh expands back."""
    try:
        return f"~/{path.relative_to(Path.home())}"
    except ValueError:
        return str(path)


def host_key_options(instance_id: int) -> tuple[tuple[str, str], ...]:
    """The ssh options that pin an instance's host key (see KNOWN_HOSTS_PATH)."""
    return (
        ("HostKeyAlias", host_key_alias(instance_id)),
        ("StrictHostKeyChecking", "accept-new"),
        ("UserKnownHostsFile", ssh_config_arg(tilde_path(KNOWN_HOSTS_PATH))),
        ("GlobalKnownHostsFile", "/dev/null"),
        # plain aliases, which prune_known_hosts reads
        ("HashKnownHosts", "no"),
        # no rewriting of the file by ssh behind prune_known_hosts's back
        ("UpdateHostKeys", "no"),
        # hushes "Permanently added ..." on the first connection
        ("LogLevel", "ERROR"),
    )


def probe_ssh_cmd(endpoint: SshEndpoint, remote: str) -> list[str]:
    """Build the ssh command the probes share, differing only in `remote`.

    It checks the host key as the Host entries do (host_key_options), so the
    first probe of an instance is what pins its key.
    """
    identity = config.load().ssh.identity_path
    return [
        "ssh",
        "-o",
        "BatchMode=yes",
        *(
            arg
            for key, value in host_key_options(endpoint.instance_id)
            for arg in ("-o", f"{key}={value}")
        ),
        "-o",
        f"ConnectTimeout={SSH_CONNECT_TIMEOUT_S}",
        *(("-i", str(identity)) if identity is not None else ()),
        "-p",
        str(endpoint.port),
        f"root@{endpoint.ip}",
        remote,
    ]


def ssh_probe(endpoint: SshEndpoint) -> str | None:
    """Why SSH can't run `true` on endpoint ("no ssh", HOST_KEY_CHANGED), or None."""
    try:
        result = subprocess.run(
            probe_ssh_cmd(endpoint, "true"),
            capture_output=True,
            text=True,
            check=False,
            timeout=SSH_CONNECT_TIMEOUT_S + 10,
        )
    except subprocess.TimeoutExpired:
        return "no ssh"
    if result.returncode == 0:
        return None
    # ssh's own banner when the key differs from the pinned one
    if "REMOTE HOST IDENTIFICATION HAS CHANGED" in result.stderr:
        return HOST_KEY_CHANGED
    return "no ssh"


class ProbeHealth(enum.Enum):
    OK = "ok"  # the probe's checks all passed
    BAD = "bad"  # a concrete defect -- garbage VM
    UNKNOWN = "unknown"  # probe could not reach a verdict (connectivity blip)


@dataclass(frozen=True)
class ProbeResult:
    health: ProbeHealth
    detail: str
    # with OK health, what the probe left unchecked, to tell the user
    unchecked: str = ""


# Runs on the remote box using only the stock base image (python3 + the driver's
# libcuda) -- no downloads. Reproduces, at the driver level, the silent ways a
# rented VM turns out useless for jax. It always prints exactly one verdict line
# ("GPUPROBE OK ..." / "GPUPROBE FAIL <reason>"), an OK one ending with
# "; <what it left unchecked>" if anything; anything else means the box is a
# disaster and gpu_probe() raises rather than guessing. No defensive try/except
# around reads that cannot fail on a sane Linux GPU host -- we want those loud.
GPU_PROBE = r"""
import ctypes, os, subprocess, sys, threading

def done(s):
    sys.stdout.write(s + "\n")
    sys.exit(0)

# 1) CPU must expose AVX (jaxlib is built with AVX and import-crashes without it).
flags = ""
with open("/proc/cpuinfo") as fh:
    for line in fh:
        if line.startswith(("flags", "Features")):
            flags = line
            break
if flags and "avx" not in flags.split():
    done("GPUPROBE FAIL no-avx")

# 2) nvidia-smi must run and show no GPU stuck in ERR! state.
try:
    r = subprocess.run(["nvidia-smi"], stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, timeout=30)
except FileNotFoundError:
    done("GPUPROBE FAIL no-nvidia-smi")
except subprocess.TimeoutExpired:
    done("GPUPROBE FAIL nvidia-smi-hang")
if r.returncode != 0:
    done("GPUPROBE FAIL nvidia-smi-error")
if "ERR!" in r.stdout.decode("utf-8", "replace"):
    done("GPUPROBE FAIL gpu-err-state")

# 3) The driver's CUDA must actually initialise and enumerate a device.
try:
    cu = ctypes.CDLL("libcuda.so.1")
except OSError:
    done("GPUPROBE FAIL no-libcuda")
if cu.cuInit(0) != 0:
    done("GPUPROBE FAIL cuInit-failed")
n = ctypes.c_int(0)
if cu.cuDeviceGetCount(ctypes.byref(n)) != 0 or n.value < 1:
    done("GPUPROBE FAIL no-cuda-device")

# 4) Copies between GPUs must deliver the data. On some machines CUDA reports
# that the GPUs can access each other's memory, but direct copies leave the
# destination as it was, so the arrays jax moves between GPUs silently come out
# as zeros or stale data. The check takes a context and some memory on each
# GPU, and sync probes instances in use too, where taking memory could make the
# user's jobs run out: GPUs that hold memory already, or a CUDA error that means
# they are busy, leave the copies unchecked, which the OK verdict says. Any
# other CUDA error fails the box, as do a wrong copy and copies that hang.
CUptr = ctypes.c_uint64
cu.cuMemAlloc_v2.argtypes = (ctypes.POINTER(CUptr), ctypes.c_size_t)
cu.cuMemcpyHtoD_v2.argtypes = (CUptr, ctypes.c_char_p, ctypes.c_size_t)
cu.cuMemcpyDtoH_v2.argtypes = (ctypes.c_char_p, CUptr, ctypes.c_size_t)
cu.cuMemcpyPeer.argtypes = (
    CUptr, ctypes.c_void_p, CUptr, ctypes.c_void_p, ctypes.c_size_t)
cu.cuCtxSetCurrent.argtypes = (ctypes.c_void_p,)
cu.cuCtxEnablePeerAccess.argtypes = (ctypes.c_void_p, ctypes.c_uint)
cu.cuGetErrorName.argtypes = (ctypes.c_int, ctypes.POINTER(ctypes.c_char_p))
SIZES = (1 << 10, 4 << 20)  # some machines corrupt only large copies
IDLE_MIB = 100  # an idle GPU shows less memory used; a CUDA context takes more
BUSY = ("CUDA_ERROR_OUT_OF_MEMORY", "CUDA_ERROR_DEVICE_UNAVAILABLE")
COPIES_TIMEOUT_S = 15  # they take well under a second

class CudaError(Exception):
    def __init__(self, name, error):
        Exception.__init__(self, "%s: %s" % (name, error))
        self.busy = error in BUSY

def call(name, *args):
    status = getattr(cu, name)(*args)
    if status != 0:
        err = ctypes.c_char_p()
        cu.cuGetErrorName(status, ctypes.byref(err))
        raise CudaError(name, err.value.decode() if err.value else str(status))

def in_use():
    # why the GPUs can't spare memory for the check, or "" if they can
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=memory.used",
                            "--format=csv,noheader,nounits"],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=30)
    except subprocess.TimeoutExpired:
        done("GPUPROBE FAIL nvidia-smi-hang")
    used = r.stdout.decode("utf-8", "replace").split()
    if r.returncode != 0 or not used or not all(u.isdigit() for u in used):
        return "GPU memory use unknown"
    if max(int(u) for u in used) >= IDLE_MIB:
        return "GPUs in use"
    return ""

def prepare(i):
    # a context and a buffer on GPU i
    dev = ctypes.c_int()
    call("cuDeviceGet", ctypes.byref(dev), i)
    ctx = ctypes.c_void_p()
    call("cuDevicePrimaryCtxRetain", ctypes.byref(ctx), dev)
    call("cuCtxSetCurrent", ctx)
    buf = CUptr()
    call("cuMemAlloc_v2", ctypes.byref(buf), max(SIZES))
    return ctx, buf

def copy_intact(ctxs, bufs, src, dst, size):
    # copy random data from GPU src to GPU dst; whether it arrived intact
    data = os.urandom(size)
    call("cuCtxSetCurrent", ctxs[src])
    call("cuMemcpyHtoD_v2", bufs[src], data, size)
    call("cuCtxSetCurrent", ctxs[dst])
    call("cuMemcpyPeer", bufs[dst], ctxs[dst], bufs[src], ctxs[src], size)
    for ctx in (ctxs[src], ctxs[dst]):
        call("cuCtxSetCurrent", ctx)
        call("cuCtxSynchronize")
    out = ctypes.create_string_buffer(size)
    call("cuMemcpyDtoH_v2", out, bufs[dst], size)
    return out.raw == data

def hung():
    # runs on its own thread while the main one is stuck in a CUDA call
    sys.stdout.write("GPUPROBE FAIL p2p-hang\n")
    sys.stdout.flush()
    os._exit(0)

def check_copies(count):
    # what the check left unchecked, or "" if nothing; exits if the box fails
    busy = in_use()
    if busy:
        return busy
    ctxs, bufs = [], []
    for i in range(count):
        try:
            ctx, buf = prepare(i)
        except CudaError as e:
            if e.busy:
                return str(e)
            done("GPUPROBE FAIL cuda-error GPU %d (%s)" % (i, e))
        ctxs.append(ctx)
        bufs.append(buf)
    pairs = [(s, d) for s in range(count) for d in range(count) if s != d]
    watchdog = threading.Timer(COPIES_TIMEOUT_S, hung)
    watchdog.daemon = True
    watchdog.start()
    try:
        for src, dst in pairs:
            # like jax; fails harmlessly where the GPUs can't access each other
            call("cuCtxSetCurrent", ctxs[dst])
            cu.cuCtxEnablePeerAccess(ctxs[src], 0)
        for src, dst in pairs:
            for size in SIZES:
                if not copy_intact(ctxs, bufs, src, dst, size):
                    done("GPUPROBE FAIL p2p-corrupt GPU %d->%d" % (src, dst))
    except CudaError as e:
        if not e.busy:
            done("GPUPROBE FAIL p2p-error GPU %d->%d (%s)" % (src, dst, e))
        return str(e)
    finally:
        watchdog.cancel()
    return ""

unchecked = check_copies(n.value) if n.value >= 2 else ""
if unchecked:
    unchecked = "; copies between its GPUs unchecked (%s)" % unchecked
done("GPUPROBE OK cuda_devices=%d%s" % (n.value, unchecked))
"""


def gpu_verdict(stdout: str) -> ProbeResult | None:
    """The verdict in the GPU probe's output, if any."""
    for line in stdout.splitlines():
        if line.startswith("GPUPROBE OK"):
            detail, _, unchecked = line[len("GPUPROBE OK") :].strip().partition("; ")
            return ProbeResult(ProbeHealth.OK, detail, unchecked)
        if line.startswith("GPUPROBE FAIL"):
            return ProbeResult(ProbeHealth.BAD, line[len("GPUPROBE FAIL") :].strip())
    return None


def gpu_probe(endpoint: SshEndpoint) -> ProbeResult:
    """Run the remote GPU/CPU health check over SSH and classify the box.

    OK/BAD come from the probe's verdict line. A timeout or SSH transport failure
    is UNKNOWN -- a connectivity blip, not the machine's fault, so it must never
    blocklist -- unless the probe gave its verdict before timing out. No python
    on the box is a BAD machine, not UNKNOWN. Any other no-verdict outcome raises,
    so a broken box is loud instead of silently passing.
    """
    b64 = base64.b64encode(GPU_PROBE.encode()).decode()
    remote = (
        "P=$(command -v python3 || command -v python); "
        '[ -n "$P" ] || { echo GPUPROBE FAIL no-python; exit 0; }; '
        f'echo {b64} | base64 -d | "$P"'
    )
    try:
        result = subprocess.run(
            probe_ssh_cmd(endpoint, remote),
            capture_output=True,
            text=True,
            check=False,
            timeout=GPU_PROBE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as e:
        # e.g. the probe failed the box for hung copies, then could not exit
        # because a CUDA call was still stuck; the output is bytes here
        stdout = e.stdout.decode(errors="replace") if e.stdout else ""
        timeout = ProbeResult(ProbeHealth.UNKNOWN, "probe-timeout")
        return gpu_verdict(stdout) or timeout
    if verdict := gpu_verdict(result.stdout):
        return verdict
    if result.returncode == 255:  # ssh transport failure (host briefly unreachable)
        return ProbeResult(ProbeHealth.UNKNOWN, "ssh-transport-failed")
    raise RuntimeError(
        f"gpu_probe {endpoint.ip}:{endpoint.port} produced no verdict "
        f"(rc={result.returncode}); "
        f"stdout={result.stdout!r} stderr={result.stderr!r}"
    )


# Download targets for the connectivity probe. Primary is Cloudflare's
# speed-test endpoint: it *synthesizes* its bytes, so the reading is immune to
# CDN cache state. That matters -- the runner-up, a torch wheel on
# files.pythonhosted.org (Fastly), measured 10x slower on a box whose local POP
# happened to have the file cache-cold (18-92 Mbps cold vs 880 Mbps warm, same
# box, same hour), which would falsely condemn good machines at quiet POPs.
# Cloudflare's downsides are a per-request size cap somewhere in 25..100 MB
# (hence 25 MB requests looped on one keep-alive connection) and a rate limit
# that 429s an IP that pulls a few hundred MB twice in quick succession -- fine
# for a probe that runs once per fresh rental, and a 429'd rerun just falls
# through to the second target. The wheel stays as that second target: PyPI
# files are immutable, it is literally the path a pip install exercises, and
# when warm it easily proves a box above the floor. The probe only condemns a
# box that stays under the floor against BOTH targets (see _NET_PROBE_BODY),
# so one target having a bad day never dooms a machine; local_internet_ok()
# checks the same targets, so a globally-broken target cannot either.
NET_TARGETS = (
    ("speed.cloudflare.com", "/__down?bytes=25000000"),
    (
        "files.pythonhosted.org",
        "/packages/f3/82/fea946351658e6534db52d2cc12bc53087cbf87f9440c5f180f367c1950b/torch-2.13.0-cp312-cp312-manylinux_2_28_x86_64.whl",
    ),
)

# Verdict thresholds for the box's measured internet, calibrated 2026-07 against
# live rentals: known-good boxes (Norway, Texas) measured 900-2100 Mbps at
# 15-19 ms, a mediocre-but-usable box (Vietnam) ~500 Mbps at 66-80 ms, and the
# same Vietnam box during the congested/cache-cold episode that motivated this
# probe read 73-92 Mbps. 200/250 splits good from garbage with a wide margin on
# both sides. Latency is the median TCP connect to an anycast CDN edge, so it
# reflects the box's routing quality, not its distance from us.
NET_MIN_DOWN_MBPS = 200
NET_MAX_LATENCY_MS = 250

# Runs on the remote box (stock image: python3 + stdlib only, no downloads
# installed). Measures median TCP-connect latency and multi-stream HTTPS
# download throughput against each target in turn, stopping early once one
# proves the box good; the reported numbers are the best seen (max throughput,
# min latency), so only a box that underperforms against EVERY target can read
# bad. Prints exactly one measurement line ("NETPROBE OK mbps=... lat_ms=...
# host=..." / "NETPROBE FAIL <reason>"); anything else makes net_probe() raise
# rather than guess. Certificate verification is deliberately kept on: a box
# that cannot complete a verified TLS handshake (no CA bundle, MITM proxy) is
# equally unable to pip install, which is exactly the workload this probe
# stands in for. Throughput divides bytes-received-before-deadline by the full
# window, so a stalling stream reads as the low number it deserves rather than
# hanging the probe.
_NET_PROBE_BODY = r"""
import socket, ssl, sys, threading, time

LAT_SAMPLES = 5
STREAMS = 4
DURATION_S = 6.0
CONNECT_TIMEOUT_S = 10
IO_TIMEOUT_S = 15

CTX = ssl.create_default_context()

def read_headers(sock):
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(65536)
        if not chunk:
            raise OSError("eof-in-headers")
        buf += chunk
    head, body = buf.split(b"\r\n\r\n", 1)
    status = int(head.split(b" ", 2)[1])
    length = None
    for line in head.split(b"\r\n")[1:]:
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":", 1)[1])
    return status, length, body

def median_latency_ms(host):
    vals = []
    for _ in range(LAT_SAMPLES):
        t0 = time.monotonic()
        sock = socket.create_connection((host, 443), timeout=CONNECT_TIMEOUT_S)
        vals.append((time.monotonic() - t0) * 1000.0)
        sock.close()
    vals.sort()
    return vals[len(vals) // 2]

def stream_worker(host, path, deadline, totals, i):
    # An exception just ends this stream early; the verdict rests on the bytes
    # the surviving streams moved before the deadline.
    try:
        raw = socket.create_connection((host, 443), timeout=CONNECT_TIMEOUT_S)
        sock = CTX.wrap_socket(raw, server_hostname=host)
        sock.settimeout(IO_TIMEOUT_S)
        req = ("GET %s HTTP/1.1\r\nHost: %s\r\n\r\n" % (path, host)).encode()
        # Loop keep-alive requests: a huge body (torch wheel) outlasts the
        # deadline in one request, a small one (cloudflare) needs many.
        while time.monotonic() < deadline:
            sock.sendall(req)
            status, length, body = read_headers(sock)
            if status != 200 or length is None:
                return
            got = len(body)
            totals[i] += len(body)
            while got < length:
                chunk = sock.recv(65536)
                if not chunk:
                    return
                got += len(chunk)
                if time.monotonic() >= deadline:
                    return
                totals[i] += len(chunk)
    except OSError:
        return

def measure(host, path):
    lat_ms = median_latency_ms(host)
    totals = [0] * STREAMS
    deadline = time.monotonic() + DURATION_S
    threads = [
        threading.Thread(target=stream_worker, args=(host, path, deadline, totals, i))
        for i in range(STREAMS)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    total = sum(totals)
    if total == 0:
        raise OSError("no-bytes")
    return lat_ms, total * 8 / DURATION_S / 1e6

results = []
errors = []
for host, path in TARGETS:
    try:
        results.append(measure(host, path) + (host,))
    except Exception as exc:
        errors.append("%s: %s" % (host, exc))
        continue
    lat_ms, mbps, _ = results[-1]
    if mbps >= MIN_MBPS and lat_ms <= MAX_LAT_MS:
        break  # provably good; no need to burn the other target
if results:
    best_lat = min(r[0] for r in results)
    best_mbps, best_host = max((r[1], r[2]) for r in results)
    sys.stdout.write(
        "NETPROBE OK mbps=%.0f lat_ms=%.0f host=%s\n" % (best_mbps, best_lat, best_host)
    )
else:
    sys.stdout.write("NETPROBE FAIL no-target (%s)\n" % "; ".join(errors))
"""

NET_PROBE = (
    f"TARGETS = {NET_TARGETS!r}\n"
    f"MIN_MBPS = {NET_MIN_DOWN_MBPS}\n"
    f"MAX_LAT_MS = {NET_MAX_LATENCY_MS}\n"
) + _NET_PROBE_BODY

_NET_VERDICT_RE = re.compile(r"^NETPROBE OK mbps=(\d+) lat_ms=(\d+) host=(\S+)$")


def net_probe(endpoint: SshEndpoint) -> ProbeResult:
    """Measure the box's own internet latency/throughput over SSH and classify.

    The measurement runs entirely on the box (multi-stream HTTPS download from
    NET_TARGETS plus TCP-connect latency), so our own uplink only carries the
    SSH channel -- the numbers are the box's. OK/BAD comes from comparing
    against NET_MIN_DOWN_MBPS / NET_MAX_LATENCY_MS; a box that cannot pull
    bytes from *any* target is BAD too (its HTTPS is broken, so pip would be
    equally dead). Every BAD verdict is additionally gated on
    local_internet_ok() by _sync, so a broken target or a dead uplink on our
    side never condemns a machine. A timeout or SSH transport failure is
    UNKNOWN, mirroring gpu_probe.
    """
    b64 = base64.b64encode(NET_PROBE.encode()).decode()
    remote = (
        "P=$(command -v python3 || command -v python); "
        '[ -n "$P" ] || { echo NETPROBE FAIL no-python; exit 0; }; '
        f'echo {b64} | base64 -d | "$P"'
    )
    try:
        result = subprocess.run(
            probe_ssh_cmd(endpoint, remote),
            capture_output=True,
            text=True,
            check=False,
            timeout=NET_PROBE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return ProbeResult(ProbeHealth.UNKNOWN, "net-probe-timeout")
    for line in result.stdout.splitlines():
        match = _NET_VERDICT_RE.match(line)
        if match:
            mbps, lat_ms, host = int(match[1]), int(match[2]), match[3]
            if mbps < NET_MIN_DOWN_MBPS:
                return ProbeResult(
                    ProbeHealth.BAD,
                    f"slow-net {mbps}Mbps < {NET_MIN_DOWN_MBPS}Mbps "
                    f"(lat {lat_ms}ms, via {host})",
                )
            if lat_ms > NET_MAX_LATENCY_MS:
                return ProbeResult(
                    ProbeHealth.BAD,
                    f"high-latency {lat_ms}ms > {NET_MAX_LATENCY_MS}ms "
                    f"({mbps}Mbps, via {host})",
                )
            return ProbeResult(ProbeHealth.OK, f"{mbps}Mbps, {lat_ms}ms via {host}")
        if line.startswith("NETPROBE FAIL"):
            return ProbeResult(ProbeHealth.BAD, line[len("NETPROBE FAIL") :].strip())
    if result.returncode == 255:  # ssh transport failure (host briefly unreachable)
        return ProbeResult(ProbeHealth.UNKNOWN, "ssh-transport-failed")
    raise RuntimeError(
        f"net_probe {endpoint.ip}:{endpoint.port} produced no verdict "
        f"(rc={result.returncode}); "
        f"stdout={result.stdout!r} stderr={result.stderr!r}"
    )


LOCAL_NET_MIN_BYTES = 1_000_000
LOCAL_NET_TIMEOUT_S = 20


@functools.cache
def local_internet_ok() -> bool:
    """True if this machine can pull ~1 MB from one of NET_TARGETS right now.

    The sanity gate behind every connectivity-based condemnation (bad net
    verdict, never-accepted SSH): if we cannot fetch a token amount from the
    same reliable targets the box probe uses, then either our own internet is
    wonky or the targets are down -- both make the evidence against the box
    untrustworthy, so the caller must not destroy or blocklist over it. This is
    a working/not-working check only, deliberately not a bandwidth gate: it
    must pass on a modest home downlink. Cached for the process lifetime (one
    sync per process), so at most one download per run.
    """
    for host, path in NET_TARGETS:
        try:
            raw = socket.create_connection((host, 443), timeout=10)
        except OSError:
            continue
        sock = None
        try:
            sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
            sock.settimeout(10)
            sock.sendall(
                f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode()
            )
            deadline = time.monotonic() + LOCAL_NET_TIMEOUT_S
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(65536)
                if not chunk:
                    raise OSError("eof-in-headers")
                buf += chunk
            head, body = buf.split(b"\r\n\r\n", 1)
            if int(head.split(b" ", 2)[1]) != 200:
                continue
            got = len(body)
            while got < LOCAL_NET_MIN_BYTES and time.monotonic() < deadline:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                got += len(chunk)
            if got >= LOCAL_NET_MIN_BYTES:
                return True
        except OSError:
            continue
        finally:
            (sock or raw).close()
    return False


BOOT_ERROR_MAX_CHARS = 160


def boot_error(inst: Mapping) -> str | None:
    """Docker's error starting the container, as vast.ai reports it, or None.

    vast.ai puts it in status_msg within seconds (e.g. "Error response from
    daemon: manifest for <image> not found: manifest unknown"), while the
    instance stays "loading" with no ports; it only stops the instance minutes
    later. Callers only look at it while the instance has no SSH endpoint, so a
    stale message on a box that came up can't condemn it.
    """
    msg = (inst.get("status_msg") or "").strip()
    if not msg.startswith("Error response from daemon"):
        return None
    line = msg.splitlines()[0]
    if len(line) > BOOT_ERROR_MAX_CHARS:
        line = line[: BOOT_ERROR_MAX_CHARS - 1] + "…"
    return line


def instance_pending_reason(
    inst: Mapping,
    gpu_status: MutableMapping[int, ProbeResult],
    net_status: MutableMapping[int, ProbeResult],
    ssh_failures: MutableMapping[int, str],
) -> str | None:
    """Return why an instance is not yet resolved, or None once it is.

    Resolved == stopped, failed to start (see boot_error: waiting won't help),
    or SSH up and both probes reached a terminal verdict:
    the GPU probe first, then -- only once the GPU is OK -- the network probe.
    BAD at either stage is terminal (sync blocklists, and skips or destroys).
    An UNKNOWN verdict keeps polling in case the blip was transient; either way
    the box is still added at the deadline since SSH works. gpu_status /
    net_status cache the latest probe results per instance id, ssh_failures why
    the latest SSH probe failed.
    """
    if api.require_field(inst, "cur_state") == "stopped":
        return None
    iid = inst["id"]
    gpu_prev = gpu_status.get(iid)
    if gpu_prev is not None and gpu_prev.health is ProbeHealth.BAD:
        return None  # condemned; no point measuring its network
    endpoint = direct_ssh_endpoint(inst)
    if endpoint is None:
        return None if boot_error(inst) else "no address"
    if gpu_prev is None or gpu_prev.health is ProbeHealth.UNKNOWN:
        if (failure := ssh_probe(endpoint)) is not None:
            ssh_failures[iid] = failure
            # waiting won't bring back the pinned key
            return None if failure == HOST_KEY_CHANGED else failure
        ssh_failures.pop(iid, None)
        gpu_prev = gpu_probe(endpoint)
        gpu_status[iid] = gpu_prev
        if gpu_prev.health is ProbeHealth.UNKNOWN:
            return f"gpu unverified ({gpu_prev.detail})"
        if gpu_prev.health is ProbeHealth.BAD:
            return None
    net_prev = net_status.get(iid)
    if net_prev is not None and net_prev.health is not ProbeHealth.UNKNOWN:
        return None  # OK / BAD are terminal
    result = net_probe(endpoint)
    net_status[iid] = result
    if result.health is ProbeHealth.UNKNOWN:
        return f"net unverified ({result.detail})"
    return None  # OK or BAD -- both terminal


def fetch_instances_until_ready() -> tuple[
    tuple[dict, ...], dict[int, ProbeResult], dict[int, ProbeResult], dict[int, str]
]:
    deadline = time.monotonic() + POLL_TIMEOUT_S
    interval = POLL_INTERVAL_S
    gpu_status: dict[int, ProbeResult] = {}
    net_status: dict[int, ProbeResult] = {}
    ssh_failures: dict[int, str] = {}
    while True:
        instances = fetch_instances()
        pending = [
            (inst["id"], reason)
            for inst in instances
            if (
                reason := instance_pending_reason(
                    inst, gpu_status, net_status, ssh_failures
                )
            )
            is not None
        ]
        if not pending or time.monotonic() >= deadline:
            return instances, gpu_status, net_status, ssh_failures
        ids = ", ".join(f"{iid} ({reason})" for iid, reason in pending)
        print(f"waiting for instances: {ids}", file=sys.stderr)
        time.sleep(interval)
        interval *= POLL_INTERVAL_BACKOFF


def gpu_slug(gpu_name: str | None) -> str:
    if not gpu_name:
        return ""
    return re.sub(r"[^a-z0-9]", "", gpu_name.lower())


def host_name(inst: Mapping) -> str:
    slug = gpu_slug(api.require_field(inst, "gpu_name"))
    iid = inst["id"]
    return f"vast-{slug}-{iid}" if slug else f"vast-{iid}"


def instance_age_s(inst: Mapping) -> float | None:
    """Instance age in seconds, derived from the v1 `start_date` epoch, or None.

    The v1 instances API reports `start_date` (unix epoch when the instance was
    created), so age is `now - start_date`. Note we must NOT use v1's `duration`
    field for this: unlike v0 (where `duration` was the elapsed age), v1's
    `duration` is the contract length (`end_date - start_date`). Anything
    missing, non-numeric, or implausibly in the future is treated as unknown so
    the caller errs toward *not* destroying. (Age is compared against a coarse
    1h cap, so any local-vs-server clock skew is immaterial.)
    """
    start = api.require_field(inst, "start_date")
    if isinstance(start, bool) or not isinstance(start, (int, float)):
        return None
    age = time.time() - start
    return age if age >= 0 else None


def describe_problem(
    inst: Mapping,
    gpu_result: ProbeResult | None,
    net_result: ProbeResult | None,
    endpoint: SshEndpoint | None,
    ssh_failure: str | None = None,
) -> str:
    """One-line reason an instance is not a usable host (for logs)."""
    if gpu_result is not None and gpu_result.health is ProbeHealth.BAD:
        return f"failed GPU health check ({gpu_result.detail})"
    if net_result is not None and net_result.health is ProbeHealth.BAD:
        return f"failed connectivity check ({net_result.detail})"
    state = api.require_field(inst, "cur_state")
    if state != "running":
        return f"is {state}"
    if endpoint is None:
        if error := boot_error(inst):
            return f"failed to start ({error})"
        return "has no direct 22/tcp mapping"
    if ssh_failure == HOST_KEY_CHANGED:
        return (
            "presented another host key than when first reached; if you know "
            f"why, forget the old one: ssh-keygen -R {host_key_alias(inst['id'])} "
            f"-f {ssh_config_arg(tilde_path(KNOWN_HOSTS_PATH))}"
        )
    return "did not respond to SSH"


def direct_ssh_endpoint(inst: Mapping) -> SshEndpoint | None:
    # While a box is still loading the v1 API omits `ports`/`public_ipaddr`
    # entirely (the keys are absent, not just empty), and this is called straight
    # from the pending-poll loop -- so both are soft gets: a missing or empty
    # value just means "no endpoint yet", not a schema shift.
    ports = inst.get("ports") or {}
    ip = inst.get("public_ipaddr")
    # The 22/tcp mapping itself is genuinely optional (a box may expose no direct
    # SSH port at all), so it stays a soft get; HostPort within a mapping is not.
    mapped = ports.get("22/tcp") or []
    if not mapped or not ip:
        return None
    host_port = mapped[0]["HostPort"]
    if not host_port:
        return None
    return SshEndpoint(ip=ip, port=int(host_port), instance_id=inst["id"])


# A generated Host line plus the trailing instance id in its name. gpu_slug only
# emits [a-z0-9], so the id is the final hyphen-delimited, all-digit segment.
_HOST_LINE_RE = re.compile(r"^Host\s+(\S+)\s*$")
_HOST_NAME_ID_RE = re.compile(r"^vast-(?:[a-z0-9]+-)?(\d+)$")


def instance_id_of(host_name: str) -> int | None:
    """The instance id in a host name made by host_name, or None."""
    match = _HOST_NAME_ID_RE.match(host_name)
    return int(match.group(1)) if match else None


@dataclass(frozen=True)
class RegisteredHost:
    """A Host block already present in the ssh config file, keyed elsewhere by id."""

    name: str
    entry: str  # byte-for-byte what render_host_entry would emit, for verbatim reuse


def parse_existing_config(text: str) -> dict[int, RegisteredHost]:
    """Map instance id -> RegisteredHost for each vast-* block in text.

    Used to tell pre-existing (already-registered) instances apart from freshly
    rented ones. Best-effort by design: an empty, missing, or hand-mangled file
    just yields fewer ids, which only makes us *more* conservative about
    destroying (an unrecognised instance is treated as new). The captured entry
    is byte-for-byte what render_host_entry would produce, so it can be written
    back verbatim to preserve a host whose endpoint is momentarily gone.
    """
    registered: dict[int, RegisteredHost] = {}
    lines = text.splitlines()
    i, n = 0, len(lines)
    while i < n:
        match = _HOST_LINE_RE.match(lines[i])
        if not match:
            i += 1
            continue
        name = match.group(1)
        start = i
        i += 1
        while (
            i < n and not _HOST_LINE_RE.match(lines[i]) and not lines[i].startswith("#")
        ):
            i += 1
        block = lines[start:i]
        while block and not block[-1].strip():  # drop the blank separator lines
            block.pop()
        id_match = _HOST_NAME_ID_RE.match(name)
        if id_match:
            entry = "\n".join(block) + "\n"
            registered[int(id_match.group(1))] = RegisteredHost(name=name, entry=entry)
    return registered


def render_host_entry(name: str, endpoint: SshEndpoint) -> str:
    """Render the ssh config Host block for a usable instance.

    The host key is checked against the one pinned for the instance, as the
    probe does (host_key_options). Without ssh.identity_file there is no
    IdentityFile line, so ssh picks the key as it would for any other host.
    """
    identity = config.load().ssh.identity_file
    lines = (
        f"Host {name}",
        f"    HostName {endpoint.ip}",
        f"    Port {endpoint.port}",
        "    User root",
        *((f"    IdentityFile {ssh_config_arg(identity)}",) if identity else ()),
        *(
            f"    {key} {value}"
            for key, value in host_key_options(endpoint.instance_id)
        ),
    )
    return "\n".join(lines) + "\n"


def build_content(entries: Sequence[str]) -> str:
    now = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat()
    header = (
        f"# Generated by `vastpp sync` on {now}. Do not edit, rerun it to refresh.\n"
        f"# Include this file from ~/.ssh/config with "
        f"`Include {config.load().ssh.config_file}`.\n"
    )
    body = ("\n" + "\n".join(entries)) if entries else ""
    return f"{header}{body}"


def write_config(path: Path, new_content: str) -> bool:
    was_symlink = path.is_symlink()
    target = path.resolve()

    try:
        old_content = target.read_text() if target.exists() else ""
    except OSError:
        old_content = ""
    if old_content == new_content:
        return False

    if target.exists():
        mode = stat.S_IMODE(os.stat(target).st_mode)
    else:
        mode = 0o600

    tmp_dir = target.parent
    tmp_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".vastpp-", suffix=".tmp", dir=str(tmp_dir))
    try:
        with os.fdopen(fd, "w") as f:
            f.write(new_content)
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise

    if path.exists() and path.is_symlink() != was_symlink:
        print(
            f"error: symlink status of {path} changed during write",
            file=sys.stderr,
        )
        sys.exit(2)
    return True


def prune_known_hosts(instance_ids: Iterable[int]) -> None:
    """Forget the pinned host keys of instances that no longer exist.

    Lines that aren't vastpp's own are kept. An ssh connection that adds a key
    while this rewrites the file may lose it, which only means trusting that
    box's key on first use once more.
    """
    try:
        text = KNOWN_HOSTS_PATH.read_text()
    except FileNotFoundError:
        return
    alive = set(instance_ids)
    kept = (
        line
        for line in text.splitlines(keepends=True)
        if not (
            (match := _KNOWN_HOSTS_ALIAS_RE.match(line))
            and int(match.group(1)) not in alive
        )
    )
    write_config(KNOWN_HOSTS_PATH, "".join(kept))


@dataclass(frozen=True)
class DoomedInstance:
    """A freshly-rented instance flagged for destruction, with the reason."""

    instance_id: int
    reason: str


@contextlib.contextmanager
def _hold_lock():
    """Serialize the whole sync across processes via an flock on LOCK_PATH.

    sync() both rewrites shared files (ssh config, blocklist) and destroys
    instances, none of it coordinated. Two overlapping runs race on all of it:
    lost blocklist updates (read-modify-write), last-writer-wins config that can
    clobber a good file with a staler view, double/wrongful destroys, and the
    doubled SSH/GPU probe load that itself provokes the transient failures a run
    then punishes. One advisory lock around the entire critical section -- the
    poll included -- is the simplest correct fix.

    A contended run blocks (with a one-line note) rather than failing, so the
    sync the dashboard fires after an action still happens once the holder is
    done.
    We never call sync() re-entrantly within a process, so a single exclusive
    flock can't self-deadlock.
    """
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(LOCK_PATH, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print(
                f"waiting for another `vastpp sync` to finish (lock {LOCK_PATH})",
                file=sys.stderr,
            )
            fcntl.flock(fd, fcntl.LOCK_EX)  # block until the holder releases
        yield
    finally:
        # flock is dropped on close regardless; release explicitly first so the
        # next waiter wakes the instant our critical section ends, not whenever
        # the fd happens to be collected.
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def sync(*, destroy: bool = True) -> int:
    """Refresh the ssh config file under the global lock (see _hold_lock).

    Thin wrapper that holds the cross-process mutex for the entire sync so two
    syncs -- including the one the dashboard runs after an action -- can never
    interleave. All the real work is in _sync.
    """
    with _hold_lock():
        return _sync(destroy=destroy)


def _sync(*, destroy: bool = True) -> int:
    """Refresh the ssh config file. Returns number of non-healthy instances.

    Bad *newly-rented* instances (no prior Host entry, younger than
    DESTROY_MAX_AGE_S) are destroyed when `destroy` is set; pre-existing hosts are
    kept registered through any transient failure and never destroyed.

    Must be called with _hold_lock() held (via sync); it mutates shared state.
    """
    config_path = config.load().ssh.config_path
    instances, gpu_status, net_status, ssh_failures = fetch_instances_until_ready()
    prune_known_hosts(inst["id"] for inst in instances)

    try:
        old_config = config_path.read_text() if config_path.exists() else ""
    except OSError:
        old_config = ""
    registered = parse_existing_config(old_config)

    now = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat()
    entries: list[str] = []
    names: list[str] = []
    bad_machines: dict[int, MachineBlock] = {}
    to_destroy: list[DoomedInstance] = []
    usable: list[tuple[str, Mapping, SshEndpoint]] = []
    skipped = 0
    for inst in instances:
        iid = inst["id"]
        endpoint = direct_ssh_endpoint(inst)
        gpu_result = gpu_status.get(iid)
        gpu_health = gpu_result.health if gpu_result else None
        net_result = net_status.get(iid)
        ssh_failure = ssh_failures.get(iid)

        # The API handed us an SSH address but the box never accepted a connection
        # within the poll window. gpu_result is None only when ssh_probe never
        # succeeded (the GPU probe runs -- and records OK/BAD/UNKNOWN -- only once
        # SSH is up), so gpu-None-with-an-endpoint on a running box is exactly a
        # failed SSH connection probe.
        ssh_failed = (
            endpoint is not None
            and gpu_result is None
            and api.require_field(inst, "cur_state") == "running"
        )

        # Blocklist the underlying machine for any concrete GPU defect, regardless
        # of what we then do with the instance itself. No local-internet gate
        # here: the verdict arrived over a working SSH channel and describes the
        # silicon, not the network.
        if gpu_result is not None and gpu_result.health is ProbeHealth.BAD:
            machine_id = api.require_field(inst, "machine_id")
            host_id = api.require_field(inst, "host_id")
            bad_machines[machine_id] = MachineBlock(
                reason=gpu_result.detail, added=now, host_id=host_id, instance_id=iid
            )

        # A BAD connectivity verdict is trusted only while our own internet
        # checks out against the same targets; otherwise the targets (or our
        # uplink) are suspect and the measurement proves nothing about the box,
        # so downgrade to UNKNOWN -- the box stays a host and is re-measured on
        # the next sync.
        if (
            net_result is not None
            and net_result.health is ProbeHealth.BAD
            and not local_internet_ok()
        ):
            print(
                f"note: {iid} failed the connectivity check ({net_result.detail}) "
                f"but so did the local internet check; treating as unverified",
                file=sys.stderr,
            )
            net_result = ProbeResult(
                ProbeHealth.UNKNOWN, f"{net_result.detail}; local check failed too"
            )
        net_health = net_result.health if net_result else None

        # Blocklist the machine for measured-bad internet: the number came from
        # the box itself, and the local gate above already vouched for the
        # targets.
        if net_result is not None and net_result.health is ProbeHealth.BAD:
            bad_machines.setdefault(
                api.require_field(inst, "machine_id"),
                MachineBlock(
                    reason=net_result.detail,
                    added=now,
                    host_id=api.require_field(inst, "host_id"),
                    instance_id=iid,
                ),
            )

        if (
            gpu_health in (ProbeHealth.OK, ProbeHealth.UNKNOWN)
            and net_health is not ProbeHealth.BAD
            and endpoint is not None
        ):
            name = host_name(inst)
            entries.append(render_host_entry(name, endpoint))
            names.append(name)
            usable.append((name, inst, endpoint))
            if gpu_result is not None and gpu_result.health is ProbeHealth.UNKNOWN:
                print(
                    f"note: {iid} added but GPU health unverified "
                    f"({gpu_result.detail})",
                    file=sys.stderr,
                )
            if gpu_result is not None and gpu_result.unchecked:
                print(f"note: {iid} added but {gpu_result.unchecked}", file=sys.stderr)
            # net_health is None (not UNKNOWN) when the GPU never reached OK, so
            # the net probe never ran; the GPU note above already covers that.
            if net_result is not None and net_result.health is ProbeHealth.UNKNOWN:
                print(
                    f"note: {iid} added but connectivity unverified "
                    f"({net_result.detail})",
                    file=sys.stderr,
                )
            continue

        # Not a usable host this run.
        reason = describe_problem(inst, gpu_result, net_result, endpoint, ssh_failure)
        skipped += 1

        if iid in registered:
            # Pre-existing host: never destroy, never drop on a transient failure.
            # Re-render from live data if we still have an endpoint, else keep the
            # previous entry verbatim so we don't lose the address (or any data).
            host = registered[iid]
            if endpoint is not None:
                name = host_name(inst)
                entries.append(render_host_entry(name, endpoint))
                names.append(name)
            else:
                entries.append(host.entry)
                names.append(host.name)
            print(
                f"note: kept pre-existing instance {iid} despite it {reason}",
                file=sys.stderr,
            )
            continue

        # Freshly rented box that never came good. Destroy it -- but only while it
        # is young enough to plausibly be one we just rented (see DESTROY_MAX_AGE_S).
        age = instance_age_s(inst)
        if age is not None and age <= DESTROY_MAX_AGE_S:
            # A never-accepted SSH connection is only evidence against the box
            # if our own internet works: with our uplink (or the CDNs) down,
            # every box looks dead, and destroying over that would be a
            # massacre. Skip the condemnation; the next sync re-judges.
            if ssh_failed and not local_internet_ok():
                print(
                    f"warning: instance {iid} {reason}, but the local internet "
                    f"check failed too; NOT destroying or blocklisting",
                    file=sys.stderr,
                )
                continue
            to_destroy.append(DoomedInstance(instance_id=iid, reason=reason))
            # A freshly-rented box that advertised an SSH address but never let us
            # in is a dud, so blocklist its machine alongside destroying it --
            # otherwise the same broken hardware just gets re-offered. We pin this
            # to the destroy decision (fresh, never-registered, young enough)
            # rather than firing on every SSH failure, so a transient hiccup on an
            # established host -- or any box old enough to predate a lost
            # ssh config -- is never punished. setdefault preserves a more
            # specific GPU verdict already recorded for this machine this run.
            # A changed host key isn't held against the machine: it may as well
            # be someone in between.
            if ssh_failed and ssh_failure != HOST_KEY_CHANGED:
                bad_machines.setdefault(
                    api.require_field(inst, "machine_id"),
                    MachineBlock(
                        reason="no ssh",
                        added=now,
                        host_id=api.require_field(inst, "host_id"),
                        instance_id=iid,
                    ),
                )
        else:
            shown = "unknown" if age is None else f"{age / 3600:.1f}h"
            print(
                f"warning: instance {iid} {reason}; NOT destroying "
                f"(age {shown}, exceeds {DESTROY_MAX_AGE_S // 3600}h cap or unknown); "
                f"skipping",
                file=sys.stderr,
            )

    new_content = build_content(entries)

    changed = write_config(config_path, new_content)

    if names:
        print(f"Synced {len(names)} host(s) to {config_path}:")
        for n in names:
            print(f"  {n}")
    else:
        print(f"No usable instances; {config_path} is empty.")
    if not changed:
        print(f"(no changes to {config_path})")

    # A new instance gets the default lease; on the others this only restarts
    # the timer of a lease they have, which a container restart stops.
    default_lease = config.load().lease.default_seconds
    lease.ensure_all(
        (
            name,
            inst,
            probe_ssh_cmd(
                endpoint,
                lease.remote_command(
                    "ensure", 0 if inst["id"] in registered else default_lease
                ),
            ),
        )
        for name, inst, endpoint in usable
    )

    if bad_machines:
        added = add_bad_machines(bad_machines)
        ids = ", ".join(str(mid) for mid in bad_machines)
        print(
            f"Blocklisted {added} bad machine(s) in {BLOCKLIST_PATH.name}: {ids}",
            file=sys.stderr,
        )

    if to_destroy:
        listing = ", ".join(f"{d.instance_id} ({d.reason})" for d in to_destroy)
        if destroy:
            print(
                f"Destroying {len(to_destroy)} bad new instance(s): {listing}",
                file=sys.stderr,
            )
            outcome = destroy_instances([d.instance_id for d in to_destroy])
            if outcome.destroyed:
                ids = ", ".join(map(str, outcome.destroyed))
                print(f"Destroyed: {ids}", file=sys.stderr)
            if outcome.failed:
                print(
                    f"FAILED to destroy: {', '.join(map(str, outcome.failed))} "
                    f"-- destroy by hand to stop the charges",
                    file=sys.stderr,
                )
        else:
            print(
                f"Would destroy {len(to_destroy)} bad new instance(s) "
                f"(--no-destroy set): {listing}",
                file=sys.stderr,
            )

    return skipped


def run(*, destroy: bool) -> int:
    """`vastpp sync`: exit status 1 iff some instance is not a usable host."""
    return 1 if sync(destroy=destroy) else 0
