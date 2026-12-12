"""User configuration and the places vastpp keeps its files.

The config file is $XDG_CONFIG_HOME/vastpp/config.toml (~/.config/vastpp/... if
unset). Every key is optional and a missing file means all defaults; an unknown
key or a value of the wrong type is an error, so a typo can't be silently
ignored. Command-line flags override the file. Mutable state (the blocklist and
the sync lock) lives in $XDG_STATE_HOME/vastpp/ (~/.local/state/vastpp/).
"""

import functools
import json
import os
import re
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any


def _xdg_dir(var: str, default: str) -> Path:
    # The XDG spec says to ignore a relative path in these variables.
    value = os.environ.get(var)
    return Path(value) if value and os.path.isabs(value) else Path.home() / default


CONFIG_PATH = _xdg_dir("XDG_CONFIG_HOME", ".config") / "vastpp" / "config.toml"
STATE_DIR = _xdg_dir("XDG_STATE_HOME", ".local/state") / "vastpp"


class ConfigError(ValueError):
    """The config file can't be read or doesn't match the schema."""


@dataclass(frozen=True)
class SshConfig:
    # Private key for the instances; "" leaves the choice to ssh (agent or
    # default keys), which works if the key you gave vast.ai is one of those.
    identity_file: str = ""
    # The Host entries `vastpp sync` writes; ~/.ssh/config must Include it.
    config_file: str = "~/.ssh/config_vastpp"

    @property
    def identity_path(self) -> Path | None:
        return Path(self.identity_file).expanduser() if self.identity_file else None

    @property
    def config_path(self) -> Path:
        return Path(self.config_file).expanduser()


@dataclass(frozen=True)
class OffersConfig:
    # defaults of the dashboard's flags of the same name
    num_gpus: int = 1
    min_gpu_ram: int = 0  # GiB
    disk: int = 32  # GiB
    # Added to the built-in offer search, in vastai search offers syntax. A
    # criterion on the same field and operator as a built-in one replaces it.
    extra_criteria: tuple[str, ...] = ()


@dataclass(frozen=True)
class RentConfig:
    # Hashes of templates to offer for renting, besides your own.
    templates: tuple[str, ...] = ()


_DURATION_RE = re.compile(r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?")


def parse_duration(text: str) -> int:
    """Seconds in a duration like "12h", "1h30m" or "2d" (units d, h, m, s)."""
    match = _DURATION_RE.fullmatch(text)
    if not text or not match:
        raise ValueError(f"not a duration like 12h, 1h30m or 2d: {text!r}")
    d, h, m, s = (int(g or 0) for g in match.groups())
    seconds = ((d * 24 + h) * 60 + m) * 60 + s
    if not seconds:
        raise ValueError(f"the duration must not be zero: {text!r}")
    return seconds


@dataclass(frozen=True)
class LeaseConfig:
    # Lease that `vastpp sync` gives each new usable instance, e.g. "12h": the
    # instance destroys itself when it ends, unless `vastpp lease` extends it.
    # "" gives none.
    default: str = ""

    @property
    def default_seconds(self) -> int:
        return parse_duration(self.default) if self.default else 0


@dataclass(frozen=True)
class Config:
    ssh: SshConfig = field(default_factory=SshConfig)
    offers: OffersConfig = field(default_factory=OffersConfig)
    rent: RentConfig = field(default_factory=RentConfig)
    lease: LeaseConfig = field(default_factory=LeaseConfig)


SECTIONS: dict[str, Any] = {f.name: f.type for f in fields(Config)}


def _check_value(value: object, typ: object, ctx: str) -> Any:
    if typ is str:
        if not isinstance(value, str):
            raise ConfigError(f"{ctx}: expected a string, got {value!r}")
        return value
    if typ is int:
        # bool is an int subclass; reject it explicitly.
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ConfigError(f"{ctx}: expected a non-negative integer, got {value!r}")
        return value
    if typ == tuple[str, ...]:
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ConfigError(f"{ctx}: expected a list of strings, got {value!r}")
        return tuple(value)
    raise AssertionError(f"unhandled config type {typ!r}")


def _parse_section(cls: Any, raw: object, ctx: str) -> Any:
    if not isinstance(raw, dict):
        raise ConfigError(f"[{ctx}]: expected a table, got {raw!r}")
    known = {f.name: f.type for f in fields(cls)}
    unknown = sorted(set(raw) - set(known))
    if unknown:
        raise ConfigError(
            f"[{ctx}]: unknown key(s) {', '.join(unknown)}; known: {', '.join(known)}"
        )
    return cls(
        **{
            name: _check_value(value, known[name], f"{ctx}.{name}")
            for name, value in raw.items()
        }
    )


def parse(data: dict) -> Config:
    """Validate parsed TOML against the schema and fill in the defaults."""
    unknown = sorted(set(data) - set(SECTIONS))
    if unknown:
        raise ConfigError(
            f"unknown section(s) {', '.join(unknown)}; known: {', '.join(SECTIONS)}"
        )
    config = Config(
        **{
            name: _parse_section(SECTIONS[name], raw, name)
            for name, raw in data.items()
        }
    )
    for key, path in (
        ("ssh.identity_file", config.ssh.identity_path),
        ("ssh.config_file", config.ssh.config_path),
    ):
        if path is not None and not path.is_absolute():
            raise ConfigError(f"{key}: must be absolute or start with ~, got {path}")
    if config.offers.num_gpus < 1:
        raise ConfigError("offers.num_gpus: must be at least 1")
    for template in config.rent.templates:
        # they go into a vast.ai query as-is, where e.g. a comma would split one
        if not template.isascii() or not template.isalnum():
            raise ConfigError(f"rent.templates: {template!r} is not a template hash")
    if config.lease.default:
        try:
            parse_duration(config.lease.default)
        except ValueError as err:
            raise ConfigError(f"lease.default: {err}") from None
    return config


def read_raw() -> dict:
    """The config file as parsed TOML, or {} if there is no file."""
    try:
        with CONFIG_PATH.open("rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as err:
        raise ConfigError(f"{CONFIG_PATH}: {err}") from None


@functools.cache
def load() -> Config:
    """Load and validate the config file (cached for the process lifetime)."""
    raw = read_raw()
    try:
        return parse(raw)
    except ConfigError as err:
        raise ConfigError(f"{CONFIG_PATH}: {err}") from None


def _toml_value(value: object) -> str:
    if isinstance(value, tuple):
        return "[" + ", ".join(map(_toml_value, value)) + "]"
    if isinstance(value, str):
        # a JSON string is a valid TOML basic string, barring exotic control chars
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def dump(config: Config, raw: dict) -> str:
    """Render config as TOML, marking with a comment the keys not set in raw."""
    lines: list[str] = []
    for section in fields(Config):
        if lines:
            lines.append("")
        lines.append(f"[{section.name}]")
        values = getattr(config, section.name)
        set_keys = raw.get(section.name, {})
        for f in fields(values):
            line = f"{f.name} = {_toml_value(getattr(values, f.name))}"
            if f.name not in set_keys:
                line += "  # default"
            lines.append(line)
    return "\n".join(lines) + "\n"


def run() -> int:
    """`vastpp config`: where the files are, and the settings in effect."""
    note = "" if CONFIG_PATH.exists() else " (not found: all defaults)"
    print(f"# config: {CONFIG_PATH}{note}")
    print(f"# state:  {STATE_DIR}")
    print()
    print(dump(load(), read_raw()), end="")
    return 0
