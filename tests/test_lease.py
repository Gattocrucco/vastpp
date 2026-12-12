import datetime as dt

import pytest

from vastpp import api, config, lease

ASKED = dt.datetime(2026, 12, 12, 10, 0, tzinfo=dt.UTC)


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("12h", 43200), ("1h30m", 5400), ("2d", 172800), ("90s", 90), ("1d1s", 86401)],
)
def test_parse_duration(text, seconds):
    assert config.parse_duration(text) == seconds


@pytest.mark.parametrize("text", ["", "0h", "12", "h", "1.5h", "12H", "1m2h", " 1h"])
def test_parse_duration_rejects(text):
    with pytest.raises(ValueError):
        config.parse_duration(text)


def test_lease_config(write_config):
    write_config('[lease]\ndefault = "12h"\n')
    assert config.load().lease.default_seconds == 43200
    write_config("")
    assert config.load().lease.default_seconds == 0
    write_config('[lease]\ndefault = "soon"\n')
    with pytest.raises(config.ConfigError, match="lease.default"):
        config.load()


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(0, "0s"), (40, "40s"), (300, "5m"), (42720, "11h52m"), (183600, "2d3h")],
)
def test_fmt_duration(seconds, text):
    assert lease.fmt_duration(seconds) == text


def test_parse_status():
    out = "noise\nVASTPP-LEASE 1797080000 yes 1797076400 curl\n"
    got = lease.parse_status(out)
    assert got == lease.Lease(
        end=1797080000, off=False, timer_running=True, now=1797076400, tool="curl"
    )
    assert got.end_utc(ASKED) == ASKED + dt.timedelta(hours=1)
    off = lease.parse_status("VASTPP-LEASE off no 1 none\n")
    assert off.end is None and off.off and off.end_utc(ASKED) is None
    assert not lease.parse_status("VASTPP-LEASE none no 1 python3").off
    with pytest.raises(lease.LeaseError):
        lease.parse_status("bash: sh: not found\n")


def test_describe():
    def status(end, running=True, tool="curl", off=False):
        return lease.Lease(end=end, off=off, timer_running=running, now=0, tool=tool)

    assert lease.describe(status(None), ASKED) == "no lease"
    assert lease.describe(status(None, off=True), ASKED) == "lease off"
    assert lease.describe(status(3600), ASKED) == (
        "lease ends in 1h (2026-12-12 11:00 UTC)"
    )
    assert "being destroyed" in lease.describe(status(-60), ASKED)
    assert "NOT running" in lease.describe(status(60, running=False), ASKED)
    assert "can't destroy" in lease.describe(status(60, tool="none"), ASKED)


def test_new_label():
    end = ASKED + dt.timedelta(hours=12)
    ours = "vastpp lease ends 2026-12-12 22:00 UTC"
    assert lease.label_for(end) == ours
    assert lease.new_label(None, end) == ours
    assert lease.new_label("my box", end) == ours
    assert lease.new_label(ours, end + dt.timedelta(minutes=1)) is None
    assert lease.new_label(ours, end + dt.timedelta(hours=1)) == lease.label_for(
        end + dt.timedelta(hours=1)
    )
    # no lease: clear only our own label
    assert lease.new_label(ours, None) == ""
    assert lease.new_label("my box", None) is None
    assert lease.new_label(None, None) is None


def test_remote_script():
    assert lease.remote_command("set", 60) == "sh -s -- set 60"
    # the timer is embedded whole, its heredoc closed on a line of its own
    assert lease.TIMER in lease.REMOTE
    assert "\nVASTPP_TIMER\n" in lease.REMOTE


def test_ensure_all(monkeypatch, capsys):
    runs = {
        "a": (lease.Lease(3600, False, True, 0, "curl"), ASKED),
        "b": (lease.Lease(None, False, False, 0, "curl"), ASKED),
    }
    labels = []

    def run_on_instance(cmd):
        if cmd[-1] == "c":
            raise lease.LeaseError("Connection refused")
        return runs[cmd[-1]]

    monkeypatch.setattr(lease, "run_on_instance", run_on_instance)
    monkeypatch.setattr(api, "label_instance", lambda i, text: labels.append((i, text)))
    lease.ensure_all(
        (name, {"id": i, "label": None}, ["ssh", name]) for i, name in enumerate("abc")
    )
    out = capsys.readouterr()
    assert out.out == "Leases:\n  a: lease ends in 1h (2026-12-12 11:00 UTC)\n"
    assert "warning: lease of c: Connection refused" in out.err
    assert labels == [(0, "vastpp lease ends 2026-12-12 11:00 UTC")]
