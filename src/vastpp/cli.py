"""vast.ai workflow helpers.

  vastpp          dashboard: your instances, spend, templates and the cheapest
                  good offers; on a terminal, rent/stop/start/destroy
  vastpp sync     health-check the instances and write an ssh Host entry for
                  each usable one; destroy and blocklist fresh duds
  vastpp push     push the current branch to a host and run
                  .vastpp/bootstrap.sh there
  vastpp lease    show or set when instances destroy themselves
  vastpp config   show where the config file is and the settings in effect
  vastpp skill install
                  install the Claude Code skill that teaches Claude to use
                  vastpp

Defaults come from the config file (see `vastpp config`), flags override them.
"""

import argparse
import sys
from importlib import metadata
from pathlib import Path

from vastpp import api, config, dashboard, lease, push, skill, sync


def build_parser(cfg: config.Config) -> argparse.ArgumentParser:
    raw = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(
        prog="vastpp", description=__doc__, formatter_class=raw
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {metadata.version('vastpp')}"
    )
    parser.add_argument(
        "--num-gpus",
        type=int,
        default=cfg.offers.num_gpus,
        help="GPUs per offer (default: %(default)s)",
    )
    parser.add_argument(
        "--min-gpu-ram",
        type=int,
        default=cfg.offers.min_gpu_ram,
        help="minimum VRAM per GPU, in GB (default: %(default)s)",
    )
    parser.add_argument(
        "--disk",
        type=int,
        default=cfg.offers.disk,
        help="disk to rent, in GiB, included in the prices (default: %(default)s)",
    )
    sub = parser.add_subparsers(dest="command", title="subcommands")
    p_sync = sub.add_parser(
        "sync",
        help="health-check instances and update the ssh config",
        description=sync.__doc__,
        formatter_class=raw,
    )
    p_sync.add_argument(
        "--no-destroy",
        action="store_true",
        help="do not destroy bad newly-rented instances; just report them",
    )
    p_push = sub.add_parser(
        "push",
        help="push the current branch to a host and bootstrap it",
        description=push.__doc__,
        formatter_class=raw,
    )
    p_push.add_argument(
        "--replace",
        action="store_true",
        help=(
            "remove a pre-existing /workspace/<repo> checkout on the host before "
            "pushing; fails if there is none, so it can't silently no-op against "
            "the wrong host"
        ),
    )
    p_lease = sub.add_parser(
        "lease",
        help="show or set when instances destroy themselves",
        description=lease.__doc__,
        formatter_class=raw,
    )
    p_lease.add_argument(
        "host",
        nargs="?",
        help="host name from the ssh config file, or instance id (default: all)",
    )
    p_lease.add_argument(
        "duration",
        nargs="?",
        help="end the lease this long from now (12h, 1h30m, 2d), or `off`",
    )
    sub.add_parser(
        "config",
        help="show the config file path and the settings in effect",
        description=config.__doc__,
        formatter_class=raw,
    )
    p_skill = sub.add_parser(
        "skill",
        help="install the Claude Code skill",
        description=skill.__doc__,
        formatter_class=raw,
    )
    skill_sub = p_skill.add_subparsers(dest="skill_command", required=True)
    p_skill_install = skill_sub.add_parser(
        "install",
        help="install or update the skill",
        description=skill.__doc__,
        formatter_class=raw,
    )
    p_skill_install.add_argument(
        "--dir",
        type=Path,
        help="the skills directory (default: ~/.claude/skills)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    api.install_scrubbing_excepthook()
    try:
        cfg = config.load()
    except config.ConfigError as err:
        print(f"error: {err}", file=sys.stderr)
        return 2
    args = build_parser(cfg).parse_args(argv)
    match args.command:
        case None:
            return dashboard.run(
                num_gpus=args.num_gpus, min_gpu_ram=args.min_gpu_ram, disk=args.disk
            )
        case "sync":
            return sync.run(destroy=not args.no_destroy)
        case "push":
            return push.run(replace=args.replace)
        case "lease":
            return lease.run(host=args.host, duration=args.duration)
        case "config":
            return config.run()
        case "skill":
            return skill.run(skills_dir=args.dir)
    raise AssertionError(f"unhandled command {args.command!r}")
