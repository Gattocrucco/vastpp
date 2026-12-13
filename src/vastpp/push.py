"""Push the current branch to a vast.ai host and run .vastpp/bootstrap.sh.

Reads the available hosts from the ssh config file `vastpp sync` writes,
prompts you to pick one, pushes the current branch to /workspace/<reponame>
on that host, copies .vastpp/bootstrap.sh next to it and runs it remotely.

Only commits travel: the host gets HEAD, and uncommitted changes stay behind
(with a warning). bootstrap.sh likewise comes from HEAD, unless it isn't
committed there, in which case the working-tree file is used.

Pushes go to the host's address, <host>:/workspace/<reponame>, not through a
local git remote. Adding a remote named after the host (and pruning those of
hosts that are gone) is only a convenience: where it fails, e.g. in a sandbox
that keeps .git/config read-only, it warns and goes on.
"""

import re
import shlex
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any, NoReturn

from vastpp import config

BOOTSTRAP_REL = ".vastpp/bootstrap.sh"

# Names produced by `vastpp sync`: `vast-<gpuslug>-<id>` or `vast-<id>` if no GPU.
_VAST_NAME = r"vast-(?:[a-z0-9]+-)?\d{5,12}"
VAST_NAME_RE = re.compile(rf"^{_VAST_NAME}$")
# URLs produced by `vastpp push`: `<vast-name>:/workspace/<single-component>`.
VAST_URL_RE = re.compile(rf"^(?P<host>{_VAST_NAME}):/workspace/[^/]+$")


def fail(msg: str) -> NoReturn:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


def trace(args: list[str], stdin_script: str | None = None) -> None:
    if stdin_script is None:
        print(shlex.join(args))
        return
    # Echo a piped script as a heredoc so the commands that actually run on
    # the remote host (via `bash -s`) are visible, not just the `ssh` argv.
    print(f"{shlex.join(args)} <<'EOF'")
    print(stdin_script, end="" if stdin_script.endswith("\n") else "\n")
    print("EOF")


def git_output(*args: str) -> str:
    trace(["git", *args])
    try:
        result = subprocess.run(
            ["git", *args], capture_output=True, text=True, check=True
        )
    except subprocess.CalledProcessError as e:
        stderr = (e.stderr or "").strip()
        fail(f"git {' '.join(args)} failed: {stderr}")
    return result.stdout.strip()


def run_step(
    args: list[str], step: str, stdin_script: str | None = None, **kwargs: Any
) -> None:
    """Run a passthru subprocess; on failure exit cleanly with the step name
    and exit code. The child's own stderr already streamed to the terminal.

    If stdin_script is given it's fed to the child over stdin and echoed as a
    heredoc, so commands run on a remote host (e.g. `ssh host bash -s`) show up
    in the trace verbatim instead of being hidden behind the argv.
    """
    trace(args, stdin_script)
    if stdin_script is not None:
        kwargs.setdefault("input", stdin_script)
        kwargs.setdefault("text", True)
    try:
        subprocess.run(args, check=True, **kwargs)
    except subprocess.CalledProcessError as e:
        fail(f"{step} failed (exit {e.returncode})")


def try_step(args: list[str], step: str) -> bool:
    """Like run_step, for optional steps: a failure only warns."""
    trace(args)
    returncode = subprocess.run(args, check=False).returncode
    if returncode:
        print(f"warning: {step} failed (exit {returncode}), skipped", file=sys.stderr)
    return returncode == 0


def repo_name() -> str:
    """Main repo dir name; works from worktrees too."""
    common_dir = Path(git_output("rev-parse", "--git-common-dir")).resolve()
    name = common_dir.parent.name
    if not name:
        fail(f"cannot determine repo name from {common_dir}")
    return name


def current_branch() -> str:
    cmd = ["git", "symbolic-ref", "--short", "HEAD"]
    trace(cmd)
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError:
        fail("detached HEAD; check out a branch first")
    return result.stdout.strip()


def default_branch() -> str | None:
    """Local default-branch name (e.g. 'main') from refs/remotes/origin/HEAD,
    or None if it isn't set (origin was never fetched).
    """
    cmd = ["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"]
    trace(cmd)
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        return None
    short = result.stdout.strip()
    # "origin/main" -> "main"
    return short.split("/", 1)[1] if "/" in short else short


def warn_if_dirty() -> None:
    # Only HEAD is pushed, so uncommitted changes to tracked files won't reach
    # the host. Untracked files never did, so they aren't worth a mention.
    out = git_output("status", "--porcelain", "--untracked-files=no")
    if out:
        print(
            "warning: uncommitted changes to tracked files are not pushed; "
            "the host gets HEAD",
            file=sys.stderr,
        )


def bootstrap_script(root: Path) -> bytes:
    """Content of .vastpp/bootstrap.sh to run on the host.

    The version committed on HEAD wins, so what runs matches what was pushed
    even if the working-tree copy has uncommitted edits. If HEAD doesn't have
    it (e.g. a personal script kept untracked in someone else's repo), fall
    back to the working-tree file.
    """
    cmd = ["git", "cat-file", "blob", f"HEAD:{BOOTSTRAP_REL}"]
    trace(cmd)
    result = subprocess.run(cmd, capture_output=True, check=False)
    if result.returncode == 0:
        return result.stdout
    local = root / BOOTSTRAP_REL
    if not local.is_file():
        fail(f"{local} not found")
    return local.read_bytes()


def read_hosts(path: Path) -> list[str]:
    if not path.exists():
        fail(f"{path} not found; run `vastpp sync` first")
    hosts: list[str] = []
    for line in path.read_text().splitlines():
        m = re.match(r"\s*Host\s+(\S+)\s*$", line)
        if not m:
            continue
        name = m.group(1)
        if "*" in name or "?" in name:
            continue
        hosts.append(name)
    return hosts


def list_remotes() -> dict[str, str]:
    """Map remote name -> URL. Assumes fetch and push URLs match (they do
    for anything we set, and we never touch others).
    """
    remotes: dict[str, str] = {}
    for line in git_output("remote", "-v").splitlines():
        parts = line.split()
        if len(parts) >= 2:
            remotes[parts[0]] = parts[1]
    return remotes


def is_managed_remote(name: str, url: str) -> bool:
    """True iff this remote was set up by `vastpp push`. Strict: the name must be
    a vast host name AND the URL must use that exact name as the host part.
    """
    if not VAST_NAME_RE.match(name):
        return False
    m = VAST_URL_RE.match(url)
    return bool(m and m.group("host") == name)


def is_local_url(url: str) -> bool:
    """True if a git remote URL points to a local filesystem path, which
    would be unreachable from the vast host.
    """
    if url.startswith("file://"):
        return True
    if "://" in url:
        return False
    # SCP-like syntax: [user@]host:path. The part before ':' must have no
    # '/', otherwise it's a local path that happens to contain a colon.
    return not (":" in url and "/" not in url.split(":", 1)[0])


def sync_git_remotes(host: str, target_url: str, vast_hosts: list[str]) -> None:
    """Prune stale managed remotes, then add the picked host's. Pushes go by
    URL, so these remotes are only a convenience: failures just warn.
    """
    remotes = list_remotes()
    live = set(vast_hosts)
    ok = True
    for name, url in list(remotes.items()):
        if is_managed_remote(name, url) and name not in live:
            print(f"Removing stale remote: {name}")
            ok &= try_step(["git", "remote", "remove", name], "git remote remove")

    if host in remotes:
        if remotes[host] != target_url:
            print(
                f"warning: remote {host!r} already exists with url "
                f"{remotes[host]!r}, not {target_url!r}; leaving it alone",
                file=sys.stderr,
            )
    else:
        print(f"Adding remote: {host} -> {target_url}")
        ok &= try_step(["git", "remote", "add", host, target_url], "git remote add")

    if not ok:
        print(
            f"note: the git remotes are only a convenience; "
            f"push with `git push {target_url} <branch>`",
            file=sys.stderr,
        )


def pick_host(hosts: list[str], path: Path) -> str:
    if not hosts:
        fail(f"no hosts in {path}; rent an instance and run `vastpp sync`")
    print("Available vast hosts:")
    for i, h in enumerate(hosts, 1):
        print(f"  {i}) {h}")
    if len(hosts) == 1:
        print(f"Only one host; auto-selecting {hosts[0]}")
        return hosts[0]
    while True:
        try:
            choice = input("Select host (number, empty to exit): ").strip()
        except EOFError:
            print()
            sys.exit(0)
        if not choice:
            sys.exit(0)
        if choice.isdigit():
            i = int(choice)
            if 1 <= i <= len(hosts):
                return hosts[i - 1]
        print(f"invalid choice: {choice!r}", file=sys.stderr)


def remote_setup_script(
    remote_path: str,
    *,
    branch: str,
    user_name: str,
    user_email: str,
    remotes: Mapping[str, str],
    replace: bool,
) -> str:
    """The bash script that creates the checkout at remote_path on the host.

    Without replace, it refuses if remote_path exists; with replace, it deletes
    it first, and refuses if it doesn't exist.
    """
    path_q = shlex.quote(remote_path)
    parent_q = shlex.quote(str(PurePosixPath(remote_path).parent))
    script = f"set -e\nmkdir -p {parent_q}\n"
    if replace:
        # Blow away the existing checkout first, but insist it's actually
        # there: a bare `rm -rf` would happily succeed against a typo'd or
        # wrong host, making "nothing to replace" look like success.
        script += (
            f"if [ ! -d {path_q} ]; then\n"
            f"  printf 'error: %s does not exist on host; nothing to replace\\n'"
            f" {path_q} >&2\n"
            "  exit 1\n"
            "fi\n"
            f"rm -rf {path_q}\n"
        )
    else:
        script += (
            f"if [ -e {path_q} ]; then\n"
            "  printf 'error: %s already exists on host; --replace deletes it"
            f" first\\n' {path_q} >&2\n"
            "  exit 1\n"
            "fi\n"
        )
    # no -p on the leaf: mkdir fails if the checkout appeared meanwhile
    script += (
        f"mkdir {path_q}\n"
        f"cd {path_q}\n"
        f"git init -b {shlex.quote(branch)} -q\n"
        "git config receive.denyCurrentBranch updateInstead\n"
        f"git config user.name {shlex.quote(user_name)}\n"
        f"git config user.email {shlex.quote(user_email)}\n"
    )
    for rname, rurl in remotes.items():
        script += f"git remote add {shlex.quote(rname)} {shlex.quote(rurl)}\n"
    return script


def run(*, replace: bool) -> int:
    """`vastpp push`: exits with bootstrap.sh's status on the host."""
    config_path = config.load().ssh.config_path
    root = Path(git_output("rev-parse", "--show-toplevel"))
    name = repo_name()
    branch = current_branch()
    warn_if_dirty()
    bootstrap = bootstrap_script(root)

    user_name = git_output("config", "user.name")
    user_email = git_output("config", "user.email")
    if not user_name or not user_email:
        fail("local git user.name / user.email not configured")

    hosts = read_hosts(config_path)
    host = pick_host(hosts, config_path)
    print(f"Selected host: {host}")

    remote_path = f"/workspace/{name}"
    remote_path_q = shlex.quote(remote_path)
    bootstrap_remote_q = shlex.quote(f"{remote_path}/bootstrap.sh")
    target_url = f"{host}:{remote_path}"

    sync_git_remotes(host, target_url, hosts)

    # Replicate non-managed, non-local remotes so workflows in bootstrap.sh
    # (and beyond) can find 'origin' etc. from inside the remote checkout.
    remotes = {}
    for rname, rurl in list_remotes().items():
        if is_managed_remote(rname, rurl) or is_local_url(rurl):
            continue
        print(f"Mirroring remote on host: {rname} -> {rurl}")
        remotes[rname] = rurl
    setup_script = remote_setup_script(
        remote_path,
        branch=branch,
        user_name=user_name,
        user_email=user_email,
        remotes=remotes,
        replace=replace,
    )
    run_step(["ssh", host, "bash -s"], "remote setup", stdin_script=setup_script)

    # Push the branch by URL (the named remote may be missing); updateInstead
    # will check it out.
    run_step(["git", "push", target_url, f"{branch}:{branch}"], "git push")

    # Also push the default branch and tags so on-host workflows that rely on
    # them (e.g. asv benchmarks against main + version tags) keep working
    # without a `git fetch origin` (origin is unreachable from the VM without
    # extra SSH/known_hosts setup).
    default = default_branch()
    if default and default != branch:
        run_step(
            ["git", "push", target_url, f"{default}:{default}"], f"git push {default}"
        )
    run_step(["git", "push", target_url, "--tags"], "git push --tags")

    # Drop bootstrap.sh at the repo root, refusing to clobber. The `&&`
    # short-circuits the redirect when the test fails, so the file is
    # not truncated on the no-clobber path.
    run_step(
        ["ssh", host, f"test ! -e {bootstrap_remote_q} && cat > {bootstrap_remote_q}"],
        "bootstrap.sh upload",
        input=bootstrap,
    )

    # Run from the repo root with a pty so sudo prompts / colors behave.
    cmd = ["ssh", "-t", host, f"cd {remote_path_q} && bash bootstrap.sh"]
    trace(cmd)
    result = subprocess.run(cmd, check=False)
    return result.returncode
