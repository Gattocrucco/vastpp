import tomllib
from importlib import metadata
from pathlib import Path

import pytest

from vastpp import cli, config


def test_no_file_means_defaults():
    assert config.load() == config.Config()
    assert config.read_raw() == {}


def test_full_file(write_config):
    write_config(
        """
        [ssh]
        identity_file = "~/.ssh/vast_key"
        config_file = "/etc/ssh/vast"

        [offers]
        num_gpus = 2
        min_gpu_ram = 24
        disk = 64
        extra_criteria = ["reliability >= 0.995"]

        [rent]
        templates = ["abc123"]
        """
    )
    cfg = config.load()
    assert cfg.ssh.identity_path == Path.home() / ".ssh" / "vast_key"
    assert cfg.ssh.config_path == Path("/etc/ssh/vast")
    assert cfg.offers == config.OffersConfig(
        num_gpus=2, min_gpu_ram=24, disk=64, extra_criteria=("reliability >= 0.995",)
    )
    assert cfg.rent.templates == ("abc123",)


def test_partial_section_keeps_other_defaults(write_config):
    write_config("[offers]\ndisk = 100\n")
    cfg = config.load()
    assert cfg.offers.disk == 100
    assert cfg.offers.num_gpus == 1
    assert cfg.ssh == config.SshConfig()


def test_no_identity_file():
    assert config.SshConfig().identity_path is None


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[foo]\n", "unknown section(s) foo"),
        ("ssh = 1\n", "[ssh]: expected a table"),
        ("[ssh]\nidentity = 'x'\n", "unknown key(s) identity"),
        ("[offers]\ndisk = '32'\n", "offers.disk: expected a non-negative integer"),
        ("[offers]\ndisk = true\n", "offers.disk: expected a non-negative integer"),
        ("[offers]\ndisk = -1\n", "offers.disk: expected a non-negative integer"),
        ("[offers]\nnum_gpus = 0\n", "offers.num_gpus: must be at least 1"),
        ("[offers]\nextra_criteria = 'a'\n", "expected a list of strings"),
        ("[offers]\nextra_criteria = [1]\n", "expected a list of strings"),
        ("[ssh]\nidentity_file = 'key'\n", "must be absolute or start with ~"),
        ("[ssh]\nconfig_file = 'cfg'\n", "must be absolute or start with ~"),
        ("[rent]\ntemplates = ['a,b']\n", "is not a template hash"),
        ("[ssh\n", "config.toml: "),
    ],
)
def test_invalid(write_config, text, message):
    write_config(text)
    with pytest.raises(config.ConfigError, match=None) as info:
        config.load()
    assert message in str(info.value)
    assert str(config.CONFIG_PATH) in str(info.value)


def test_dump_marks_defaults_and_parses_back(write_config):
    write_config('[ssh]\nidentity_file = "~/k"\n[offers]\nextra_criteria = ["a b"]\n')
    text = config.dump(config.load(), config.read_raw())
    assert 'identity_file = "~/k"\n' in text
    assert 'config_file = "~/.ssh/config_vastpp"  # default\n' in text
    assert 'extra_criteria = ["a b"]\n' in text
    assert config.parse(tomllib.loads(text)) == config.load()


def test_cli_config_command(write_config, capsys):
    write_config("[offers]\ndisk = 7\n")
    assert cli.main(["config"]) == 0
    out = capsys.readouterr().out
    assert f"# config: {config.CONFIG_PATH}\n" in out
    assert "disk = 7\n" in out


def test_cli_reports_bad_config(write_config, capsys):
    write_config("[nope]\n")
    assert cli.main(["config"]) == 2
    assert capsys.readouterr().err.startswith(f"error: {config.CONFIG_PATH}: ")


def test_cli_flag_defaults_come_from_config(write_config):
    write_config("[offers]\nnum_gpus = 4\ndisk = 50\n")
    args = cli.build_parser(config.load()).parse_args(["--disk", "80"])
    assert (args.num_gpus, args.min_gpu_ram, args.disk) == (4, 0, 80)


def test_cli_version(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out == f"vastpp {metadata.version('vastpp')}\n"
