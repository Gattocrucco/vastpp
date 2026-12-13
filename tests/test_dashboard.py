import pytest

from vastpp import api, dashboard
from vastpp.blocklist import Blocklist, HostBlock, MachineBlock


@pytest.mark.parametrize(
    ("dph", "text"),
    [
        (0.0066, "0.66c"),
        (0.066, "6.6c"),
        (0.1, "10c"),
        (0.123, "12c"),
        (0.999, "1.0$"),
        (1.0, "1.0$"),
        (1.44, "1.4$"),
        (12.3, "12$"),
        (150.0, "150$"),
    ],
)
def test_fmt_hourly(dph, text):
    assert dashboard.fmt_hourly(dph) == text


@pytest.mark.parametrize(
    ("cc", "arch"),
    [(140, "?"), (610, "Pascal"), (860, "Ampere"), (890, "Ada"), (1200, "Blackwell")],
)
def test_gpu_arch(cc, arch):
    assert dashboard.gpu_arch(cc) == arch


@pytest.mark.parametrize(
    ("name", "short"),
    [
        (None, "?"),
        ("AMD Ryzen 5 5600X 6-Core Processor", "Ryzen 5 5600X"),
        ("AMD Ryzen Threadripper PRO 5955WX 16-Cores", "TR PRO 5955WX"),
        ("12th Gen Intel® Core™ i7-12700K", "Intel Core i7-12700K"),
        ("Intel Xeon Platinum 8480+ Sapphire Rapids", "Intel Xeon Platinum…"),
    ],
)
def test_short_cpu_name(name, short):
    assert dashboard.short_cpu_name(name) == short


def test_table_lines_aligns_slashes():
    lines = dashboard.table_lines(
        (("n", ">"), ("r", "/"), ("name", "<")),
        (("1", "4/16", "a"), ("12", "16/8", "bb")),
    )
    assert lines == (" n     r name", " 1  4/16 a", "12 16/ 8 bb")


def offer(**fields):
    base = {
        "id": 1,
        "machine_id": 10,
        "host_id": 100,
        "cpu_name": "AMD EPYC 7302",
        "inet_down": 1000.0,
        "gpu_frac": 1.0,
        "dph_total": 0.1,
    }
    return base | fields


@pytest.mark.parametrize(
    ("fields", "allowed"),
    [
        ({}, True),
        ({"machine_id": 11}, False),
        ({"host_id": 101}, False),
        ({"cpu_name": "Intel Celeron G5900"}, False),
        ({"cpu_name": None}, True),
        ({"inet_down": 1000.0, "gpu_frac": 0.125}, False),
        ({"inet_down": 1600.0, "gpu_frac": 0.125}, True),
    ],
)
def test_offer_allowed(fields, allowed):
    assert dashboard.offer_allowed(offer(**fields), {11}, {101}) is allowed


def test_offer_allowed_requires_fields():
    o = offer()
    del o["host_id"]
    with pytest.raises(KeyError, match="host_id"):
        dashboard.offer_allowed(o, set(), set())


def test_rent_hides_the_instance_api_key(monkeypatch, capsys):
    """Renting prints the new contract, not the key the response carries."""

    class Tty:
        def isatty(self):
            return True

    answers = iter(["r", "1", "y"])
    monkeypatch.setattr(dashboard.sys, "stdin", Tty())
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    created = []

    def create_instance(offer_id, *, template_hash, disk):
        created.append((offer_id, template_hash, disk))
        return {"success": True, "new_contract": 7, "instance_api_key": "s3cret"}

    monkeypatch.setattr(api, "create_instance", create_instance)
    full_offer = offer(
        num_gpus=1,
        gpu_name="RTX 3060",
        gpu_ram=12288,
        compute_cap=860,
        cpu_cores_effective=4.0,
        cpu_cores=8,
        cpu_ram=16384,
        dlperf=12.0,
        geolocation="Poland, PL",
    )
    templates = [template("h", recommended_disk_space=8)]

    assert dashboard.interactive_action([full_offer], [], templates, 32)
    assert created == [(1, "h", 32)]
    out = capsys.readouterr().out
    assert '"new_contract": 7' in out
    assert "s3cret" not in out
    assert "instance_api_key" not in out


def test_rent_command_filters_the_response():
    command = dashboard.rent_command({"id": 5}, template("h"), 32)
    assert command == (
        "vastai create instance 5 --template_hash h --disk 32 --cancel-unavail "
        "--raw | jq '{success, new_contract, error, msg}'"
    )


def test_fetch_offers_query(write_config, monkeypatch):
    write_config('[offers]\nextra_criteria = ["reliability >= 0.9", "x = 1"]\n')
    blocked = Blocklist(
        machines={2: MachineBlock(reason="r", added="t", host_id=9, instance_id=8)},
        hosts={3: HostBlock(reason="r", added="t")},
    )
    monkeypatch.setattr(dashboard, "load_blocklist", lambda: blocked)
    queries = []
    offers = [
        offer(id=i, machine_id=i, host_id=i, dph_total=i / 100) for i in range(1, 30)
    ]

    def search_offers(query, *, order, storage, limit):
        queries.append(query)
        return tuple(offers)

    monkeypatch.setattr(api, "search_offers", search_offers)
    result = dashboard.fetch_offers(2, 16, 32)

    broad, focused = queries
    assert broad.endswith(
        "bw_nvlink > 0 machine_id notin [2] host_id notin [3] reliability >= 0.9 x = 1"
    )
    assert "num_gpus=2 gpu_ram >= 16" in broad
    assert "dph <=" not in broad
    # capped at the 10th cheapest allowed offer: ids 1, 4, 5, ... (2 and 3 blocked)
    assert "dph <= 0.12 " in focused
    assert [o["id"] for o in result] == [1, *range(4, 23)]


def test_fetch_offers_empty_blocklist(monkeypatch):
    monkeypatch.setattr(
        dashboard, "load_blocklist", lambda: Blocklist(machines={}, hosts={})
    )
    queries = []

    def search_offers(query, *, order, storage, limit):
        queries.append(query)
        return ()

    monkeypatch.setattr(api, "search_offers", search_offers)
    assert dashboard.fetch_offers(1, 0, 32) == ()
    # an empty `notin []` would be a parse error
    assert queries and not any("notin" in q for q in queries)


def template(hash_id, **fields):
    return {"hash_id": hash_id, "vm": False} | fields


def fake_templates(monkeypatch, own, catalogue):
    def search_templates(query):
        if query.startswith("creator_id="):
            return tuple(own)
        if query.startswith("hash_id in ["):
            wanted = query[len("hash_id in [") : -1].split(",")
            return tuple(t for t in catalogue if t["hash_id"] in wanted)
        assert query == "recommended=true"
        return tuple(t for t in catalogue if t.get("recommended"))

    monkeypatch.setattr(api, "search_templates", search_templates)


def test_templates_own_then_configured(write_config, monkeypatch, capsys):
    write_config('[rent]\ntemplates = ["b", "a", "zz", "c"]\n')
    fake_templates(
        monkeypatch,
        own=[template("a")],
        catalogue=[template("a"), template("b"), template("c")],
    )
    templates, recommended = dashboard.fetch_templates(1)
    assert [t["hash_id"] for t in templates] == ["a", "b", "c"]
    assert not recommended
    assert "template zz from" in capsys.readouterr().err


def test_templates_fall_back_to_recommended(monkeypatch):
    catalogue = [template(f"r{i}", recommended=True, vm=i == 0) for i in range(15)] + [
        template("other")
    ]
    fake_templates(monkeypatch, own=[], catalogue=catalogue)
    templates, recommended = dashboard.fetch_templates(1)
    assert recommended
    assert [t["hash_id"] for t in templates] == [f"r{i}" for i in range(1, 11)]
