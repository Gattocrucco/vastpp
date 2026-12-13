from importlib import resources

from vastpp import cli, skill


def test_install(tmp_path):
    source = (resources.files("vastpp") / "claude_skill" / "SKILL.md").read_text()
    (tmp_path / "other").mkdir()
    target = skill.install(tmp_path)
    assert target == tmp_path / "vastpp"
    assert (target / "SKILL.md").read_text() == source
    # a reinstall replaces the whole directory
    (target / "stale.md").write_text("old")
    (target / "SKILL.md").write_text("old")
    skill.install(tmp_path)
    assert sorted(p.name for p in target.iterdir()) == ["SKILL.md"]
    assert (target / "SKILL.md").read_text() == source
    # nothing else in the skills directory is touched, no temp dir is left
    assert sorted(p.name for p in tmp_path.iterdir()) == ["other", "vastpp"]


def test_default_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    assert skill.default_dir() == tmp_path / "skills"
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert skill.default_dir().parts[-2:] == (".claude", "skills")


def test_cli(tmp_path, capsys):
    assert cli.main(["skill", "install", "--dir", str(tmp_path / "s")]) == 0
    assert (tmp_path / "s" / "vastpp" / "SKILL.md").is_file()
    assert capsys.readouterr().out == f"installed the skill as {tmp_path}/s/vastpp\n"
