import pytest

from vastpp import blocklist, config, sync


@pytest.fixture(autouse=True)
def isolated_paths(tmp_path, monkeypatch):
    """Point every file vastpp touches into tmp_path, with no config file."""
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.toml")
    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(blocklist, "BLOCKLIST_PATH", tmp_path / "state" / "bl.json")
    monkeypatch.setattr(sync, "LOCK_PATH", tmp_path / "state" / "sync.lock")
    monkeypatch.setattr(sync, "KNOWN_HOSTS_PATH", tmp_path / "state" / "known_hosts")
    config.load.cache_clear()
    yield
    config.load.cache_clear()


@pytest.fixture
def write_config():
    """Write the config file and drop the cached one."""

    def write(text: str) -> None:
        config.CONFIG_PATH.write_text(text)
        config.load.cache_clear()

    return write
