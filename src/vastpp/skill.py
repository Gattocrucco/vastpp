"""Install the Claude Code skill that teaches Claude to use vastpp.

  vastpp skill install            install it as ~/.claude/skills/vastpp
  vastpp skill install --dir DIR  install it as DIR/vastpp

Claude Code loads the skills in ~/.claude/skills (under $CLAUDE_CONFIG_DIR if
set) in every session. Install again after upgrading vastpp, to update the
skill; delete the directory to remove it.
"""

import os
import tempfile
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path

NAME = "vastpp"


def default_dir() -> Path:
    claude = os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
    return Path(claude) / "skills"


def copy_tree(src: Traversable, dest: Path) -> None:
    dest.mkdir()
    for item in src.iterdir():
        if item.is_dir():
            copy_tree(item, dest / item.name)
        else:
            (dest / item.name).write_bytes(item.read_bytes())


def install(skills_dir: Path) -> Path:
    """Install the skill as skills_dir/vastpp, replacing any previous copy whole.

    The new copy is built next to the old one and swapped in, so Claude Code,
    which watches the directory, never sees it half-written, and files dropped
    from the skill don't linger.
    """
    skills_dir.mkdir(parents=True, exist_ok=True)
    target = skills_dir / NAME
    with tempfile.TemporaryDirectory(dir=skills_dir, prefix=f".{NAME}-") as tmp:
        new = Path(tmp) / "new"
        copy_tree(resources.files("vastpp") / "claude_skill", new)
        if target.exists() or target.is_symlink():
            target.rename(Path(tmp) / "old")
        new.rename(target)
    return target


def run(*, skills_dir: Path | None) -> int:
    target = install(skills_dir or default_dir())
    print(f"installed the skill as {target}")
    return 0
