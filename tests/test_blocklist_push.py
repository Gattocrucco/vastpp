import json
import subprocess

import pytest

from vastpp import blocklist, push
from vastpp.blocklist import BlocklistError, MachineBlock


def machine(reason="r"):
    return MachineBlock(
        reason=reason, added="2026-01-01T00:00:00+00:00", host_id=5, instance_id=6
    )


def test_blocklist_missing_file_is_empty():
    bl = blocklist.load_blocklist()
    assert bl.machines == {} and bl.hosts == {}


def test_add_bad_machines_keeps_existing_entries():
    assert blocklist.add_bad_machines({1: machine("first")}) == 1
    assert blocklist.add_bad_machines({1: machine("second"), 2: machine()}) == 1
    bl = blocklist.load_blocklist()
    assert bl.machines[1].reason == "first"
    assert bl.machine_ids == {1, 2}
    data = json.loads(blocklist.BLOCKLIST_PATH.read_text())
    assert set(data) == {"machines", "hosts"}


@pytest.mark.parametrize(
    "data",
    [
        [],
        {"machines": {}},
        {"machines": {}, "hosts": {}, "extra": {}},
        {"machines": {"01": {}}, "hosts": {}},
        {"machines": {}, "hosts": {"1": {"reason": "r"}}},
        {"machines": {}, "hosts": {"1": {"reason": 1, "added": "t"}}},
        {
            "machines": {
                "1": {"reason": "r", "added": "t", "host_id": True, "instance_id": 1}
            },
            "hosts": {},
        },
    ],
)
def test_blocklist_rejects_off_schema(data):
    with pytest.raises(BlocklistError):
        blocklist.parse_blocklist(data)


@pytest.mark.parametrize(
    ("url", "local"),
    [
        ("/srv/repo.git", True),
        ("../repo", True),
        ("file:///srv/repo", True),
        ("git@github.com:me/repo.git", False),
        ("https://github.com/me/repo", False),
        ("C/dir:x/y", True),
    ],
)
def test_is_local_url(url, local):
    assert push.is_local_url(url) is local


@pytest.mark.parametrize(
    ("name", "url", "managed"),
    [
        ("vast-rtx3060-12345678", "vast-rtx3060-12345678:/workspace/repo", True),
        ("vast-12345678", "vast-12345678:/workspace/repo", True),
        ("vast-rtx3060-12345678", "vast-rtx3060-99999999:/workspace/repo", False),
        ("vast-rtx3060-12345678", "vast-rtx3060-12345678:/workspace/a/b", False),
        ("origin", "vast-12345678:/workspace/repo", False),
    ],
)
def test_is_managed_remote(name, url, managed):
    assert push.is_managed_remote(name, url) is managed


def test_read_hosts(tmp_path):
    path = tmp_path / "config_vastpp"
    path.write_text(
        "# header\n\nHost vast-a-123456\n    Port 1\nHost *\nHost vast-123457\n"
    )
    assert push.read_hosts(path) == ["vast-a-123456", "vast-123457"]


def run_setup(path, *, replace):
    """Run the remote setup script locally, on a checkout at path."""
    script = push.remote_setup_script(
        str(path),
        branch="main",
        user_name="A",
        user_email="a@example.com",
        remotes={"origin": "https://example.com/r.git"},
        replace=replace,
    )
    return subprocess.run(
        ["bash", "-s"], input=script, capture_output=True, text=True, check=False
    )


def git_config(path, key):
    return subprocess.run(
        ["git", "-C", str(path), "config", key],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def test_remote_setup_creates_the_checkout(tmp_path):
    path = tmp_path / "workspace" / "repo"
    result = run_setup(path, replace=False)
    assert result.returncode == 0, result.stderr
    assert git_config(path, "receive.denyCurrentBranch") == "updateInstead"
    assert git_config(path, "user.email") == "a@example.com"
    assert git_config(path, "remote.origin.url") == "https://example.com/r.git"


def test_remote_setup_refuses_an_existing_checkout(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    (path / "keep").write_text("x")
    result = run_setup(path, replace=False)
    assert result.returncode == 1
    assert f"{path} already exists on host; --replace deletes it" in result.stderr
    assert (path / "keep").exists()


def test_remote_setup_replaces_the_checkout(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    (path / "old").write_text("x")
    result = run_setup(path, replace=True)
    assert result.returncode == 0, result.stderr
    assert not (path / "old").exists()
    assert (path / ".git").is_dir()


def test_remote_setup_replace_needs_a_checkout(tmp_path):
    path = tmp_path / "repo"
    result = run_setup(path, replace=True)
    assert result.returncode == 1
    assert "nothing to replace" in result.stderr
    assert not path.exists()
