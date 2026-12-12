"""Machines and hosts known to produce broken VMs (dead CUDA, no AVX, no SSH...).

Read by the dashboard to drop bad offers before they are shown, and
auto-populated (at machine granularity) by `vastpp sync` whenever a rented box
fails its health check or, having advertised an SSH address, never accepts a
connection.

The file format is strict (see parse_blocklist); the only tolerated absence is
the whole file. JSON shape, with no extra/missing keys anywhere:
  {
    "machines": {"<machine_id>": {"reason", "added", "host_id", "instance_id"}},
    "hosts":    {"<host_id>":    {"reason", "added"}}
  }
"machines" pins the exact bad box (one host can mix a good and a broken
machine); "hosts" nukes a whole host -- handy to add by hand.
The blocklist lives in the per-user state dir, *not* next to the code, so that
(a) a dev checkout and the installed tool share one source of truth, and (b) no
mutable state ever lands in the install directory.
"""

import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path

from vastpp import config

BLOCKLIST_PATH = config.STATE_DIR / "blocklist.json"


class BlocklistError(ValueError):
    """The blocklist file exists but does not match the required schema."""


@dataclass(frozen=True)
class BlockRecord:
    """Why and when something was blocked (shared by host and machine blocks)."""

    reason: str
    added: str  # ISO-8601 UTC timestamp


@dataclass(frozen=True)
class HostBlock(BlockRecord):
    """A blocked host: every offer on it is dropped."""


@dataclass(frozen=True)
class MachineBlock(BlockRecord):
    """A blocked machine, with the provenance of the failure that flagged it."""

    host_id: int
    instance_id: int


@dataclass(frozen=True)
class Blocklist:
    machines: dict[int, MachineBlock]
    hosts: dict[int, HostBlock]

    @property
    def machine_ids(self) -> set[int]:
        return set(self.machines)

    @property
    def host_ids(self) -> set[int]:
        return set(self.hosts)


def _require_object(raw: object, ctx: str) -> dict:
    if not isinstance(raw, dict):
        raise BlocklistError(f"{ctx}: expected object, got {type(raw).__name__}")
    return raw


def _require_exact_keys(raw: Mapping, names: tuple[str, ...], ctx: str) -> None:
    have, want = set(raw), set(names)
    if have != want:
        raise BlocklistError(f"{ctx}: keys {sorted(have)} != required {sorted(want)}")


def _require_str(raw: Mapping, key: str, ctx: str) -> str:
    value = raw[key]
    if not isinstance(value, str):
        raise BlocklistError(
            f"{ctx}.{key}: expected string, got {type(value).__name__}"
        )
    return value


def _require_id(raw: Mapping, key: str, ctx: str) -> int:
    value = raw[key]
    # bool is an int subclass; reject it explicitly.
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise BlocklistError(f"{ctx}.{key}: expected positive int id, got {value!r}")
    return value


def _parse_id_key(key: str, ctx: str) -> int:
    # vast ids have no fixed width (host_id seen from 2 to 6 digits, and ids grow
    # over time), so we only insist on a canonical positive integer string.
    if not key.isdigit() or key != str(int(key)) or int(key) <= 0:
        raise BlocklistError(f"{ctx}: id key {key!r} is not a canonical positive id")
    return int(key)


def _parse_host_block(raw: object, ctx: str) -> HostBlock:
    obj = _require_object(raw, ctx)
    _require_exact_keys(obj, ("reason", "added"), ctx)
    return HostBlock(
        reason=_require_str(obj, "reason", ctx), added=_require_str(obj, "added", ctx)
    )


def _parse_machine_block(raw: object, ctx: str) -> MachineBlock:
    obj = _require_object(raw, ctx)
    _require_exact_keys(obj, ("reason", "added", "host_id", "instance_id"), ctx)
    return MachineBlock(
        reason=_require_str(obj, "reason", ctx),
        added=_require_str(obj, "added", ctx),
        host_id=_require_id(obj, "host_id", ctx),
        instance_id=_require_id(obj, "instance_id", ctx),
    )


def parse_blocklist(data: object) -> Blocklist:
    """Parse raw blocklist JSON into a Blocklist, rejecting anything off-schema."""
    obj = _require_object(data, "blocklist")
    _require_exact_keys(obj, ("machines", "hosts"), "blocklist")
    machines_raw = _require_object(obj["machines"], "machines")
    hosts_raw = _require_object(obj["hosts"], "hosts")
    machines = {
        _parse_id_key(k, "machines"): _parse_machine_block(v, f"machines[{k}]")
        for k, v in machines_raw.items()
    }
    hosts = {
        _parse_id_key(k, "hosts"): _parse_host_block(v, f"hosts[{k}]")
        for k, v in hosts_raw.items()
    }
    return Blocklist(machines=machines, hosts=hosts)


def _read_blocklist_data() -> object:
    """Raw JSON from the blocklist file, or the canonical empty form if absent.

    A missing file is the only soft case; a present-but-unreadable or invalid-JSON
    file raises (OSError / json.JSONDecodeError).
    """
    if not BLOCKLIST_PATH.exists():
        return {"machines": {}, "hosts": {}}
    return json.loads(BLOCKLIST_PATH.read_text())


def load_blocklist() -> Blocklist:
    """Load and validate the blocklist (empty if the file does not exist)."""
    return parse_blocklist(_read_blocklist_data())


def _blocklist_to_json(blocklist: Blocklist) -> dict:
    return {
        "machines": {str(mid): asdict(b) for mid, b in blocklist.machines.items()},
        "hosts": {str(hid): asdict(b) for hid, b in blocklist.hosts.items()},
    }


def _atomic_write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        prefix=".blocklist-", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def add_bad_machines(new: Mapping[int, MachineBlock]) -> int:
    """Merge machine blocks into the blocklist; return how many were newly added.

    Existing machine entries are left untouched so manual notes survive. Validates
    the current file first, so a corrupt blocklist raises rather than being
    silently overwritten.
    """
    blocklist = load_blocklist()
    merged = dict(blocklist.machines)
    added = 0
    for machine_id, block in new.items():
        if machine_id in merged:
            continue
        merged[machine_id] = block
        added += 1
    if added:
        updated = Blocklist(machines=merged, hosts=blocklist.hosts)
        _atomic_write_json(BLOCKLIST_PATH, _blocklist_to_json(updated))
    return added
