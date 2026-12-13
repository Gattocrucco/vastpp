"""Dashboard: your instances, spend and credit runway, your templates, and the
cheapest offers that pass the built-in quality filters.

On a terminal it then offers to rent, stop, start or destroy, and refreshes the
ssh config after any change.
"""

import json
import re
import sys
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from vastpp import api, config, sync
from vastpp.blocklist import BLOCKLIST_PATH, load_blocklist

TOP_N = 20
HOURS_PER_MONTH = 24 * ((365 * 3 + 366) / 4 / 12)
# How fetch_offers searches. The offer search doesn't return every match: it
# leaves out some offers, mostly near-duplicates (another machine of the same
# host and GPU at the same price), and which ones depends on the query. At its
# default page size of 64 it also returns a spread across all prices rather than
# the cheapest. So it asks for a page of SEARCH_LIMIT rows, more than the whole
# market (~400 single-GPU offers in Dec 2026), which comes back cheapest first;
# then, unless that found FOCUS_RANK offers or fewer, it searches again capped
# at the price of the FOCUS_RANK-th cheapest, as a narrower query surfaces cheap
# offers the broad one left out. A thin market -- multi-GPU always is, ~15
# offers at any price -- thus takes one search. Measured in Dec 2026, this
# found 16-18 of the 20 cheapest distinct offers in the union of 11 searches,
# where doubling a low price cap until it found 10 offers found 13, and in thin
# markets took 6 searches.
SEARCH_LIMIT = 1000
FOCUS_RANK = 10

STATIC_CRITERIA = (
    "reliability >= 0.99",
    "duration >= 7",
    "gpu_mem_bw >= 300",
    "pcie_bw >= 2",
    "cpu_cores >= 4",
    "cpu_ram >= 16",
    "cpu_ghz >= 1",
    "disk_bw >= 500",
    # inet_down is the host's whole-machine speedtest, not the slice we actually
    # get (a fractional box splits one NIC across all its tenants), so this is
    # only a coarse pre-filter: offer_allowed applies the per-slice floor
    # MIN_EFFECTIVE_INET afterwards, and `vastpp sync`'s post-rent probe is the
    # authoritative gate. It sits well below the empirical price-neutral ceiling
    # of ~800 rather than at it.
    "inet_down >= 500",
    "inet_up >= 50",
    "direct_port_count >= 2",
    "rentable=true",
    # vast applies verified=true by default, but only when no query is passed;
    # since we always pass one, state it explicitly so the filter can't silently
    # lapse and start surfacing unverified/deverified hosts.
    "verified=true",
)

# CPUs that lack AVX make jaxlib abort on import (it is built with AVX). The
# offer's cpu_name exposes this before we ever rent -- Intel Pentium/Celeron/Atom
# disable AVX even on otherwise-modern parts.
EXCLUDE_CPU_RE = re.compile(r"pentium|celeron|atom", re.IGNORECASE)

# Worst-case per-slice download bandwidth (Mbps) an offer must clear. The query
# can only floor the host's whole-machine inet_down; the share we actually get is
# at most inet_down * gpu_frac (one NIC split across the box's tenants). Slow pip
# installs trace straight to a fat host number masking a thin slice -- 800 Mbps on
# a 1/8 box is ~100 Mbps for us, and contention/route eat more on top. This floor
# is applied post-fetch since no query field expresses the product. It only cuts
# obvious losers pre-rent; the authoritative gate is `vastpp sync`'s post-rent
# connectivity probe, which measures the box's real internet and
# destroys+blocklists the fakes. 200 matches the probe's own condemnation floor:
# an offer whose *best-case* slice bandwidth is already below what the probe
# would destroy is a guaranteed wasted rental, while anything above it deserves
# a real measurement rather than a metadata guess.
MIN_EFFECTIVE_INET = 200

# Lowest compute capability (x100, as vast.ai's compute_cap reports it) of each
# NVIDIA architecture, ascending; an offer maps to the last floor it clears. The
# value is host-reported and occasionally junk (Quadro Pascal cards have shown
# 140 and 243 instead of 610), so anything outside the known range shows as "?"
# rather than borrowing a neighbouring generation's name.
ARCH_FLOORS = (
    (300, "Kepler"),
    (500, "Maxwell"),
    (600, "Pascal"),
    (700, "Volta"),
    (750, "Turing"),
    (800, "Ampere"),
    (890, "Ada"),
    (900, "Hopper"),
    (1000, "Blackwell"),
    (1300, "?"),
)


def gpu_arch(compute_cap: int) -> str:
    arch = "?"
    for floor, name in ARCH_FLOORS:
        if compute_cap >= floor:
            arch = name
    return arch


# Parts of a cpu_name that don't tell CPUs apart: AMD's vendor prefix (Intel
# names come without one) and the Ryzen before Threadripper, Intel's "Nth Gen"
# (the model number encodes it), the core count (the vcpu column has it) and the
# integrated graphics. short_cpu_name then abbreviates Threadripper to TR, which
# keeps a "TR PRO 5955WX" model number clear of the truncation.
CPU_NAME_NOISE_RE = re.compile(
    r"^AMD\s+|\bRyzen\s+(?=Threadripper)|\b\d+th Gen\s+"
    r"|\s+\d+-Cores?(\s+Processor)?$|\s+(with|w/)\s+Radeon\b.*$"
)
CPU_NAME_MAX = 20


def short_cpu_name(name: str | None) -> str:
    # null for offers whose CPU vast.ai hasn't identified (see offer_allowed)
    if not name:
        return "?"
    name = " ".join(name.replace("®", "").replace("™", "").split())
    name = CPU_NAME_NOISE_RE.sub("", name).replace("Threadripper", "TR") or "?"
    if len(name) > CPU_NAME_MAX:
        name = name[: CPU_NAME_MAX - 1] + "…"
    return name


def offer_allowed(
    offer: Mapping, blocked_machines: set[int], blocked_hosts: set[int]
) -> bool:
    # machine_id / host_id gate the blocklist, so a silently-missing key here
    # would let blocked hardware through -- require_field keeps that loud.
    if api.require_field(offer, "machine_id") in blocked_machines:
        return False
    if api.require_field(offer, "host_id") in blocked_hosts:
        return False
    # cpu_name is present but genuinely nullable: vast.ai hands back null for
    # offers whose CPU it hasn't identified. A null isn't a known-bad CPU, so let
    # it through rather than feeding None to the regex (which raises TypeError).
    cpu_name = api.require_field(offer, "cpu_name")
    if cpu_name and EXCLUDE_CPU_RE.search(cpu_name):
        return False
    # inet_down and gpu_frac are always present on an offer; require_field keeps a
    # schema drift loud rather than silently dropping every offer to a None math.
    effective_inet = api.require_field(offer, "inet_down") * api.require_field(
        offer, "gpu_frac"
    )
    return effective_inet >= MIN_EFFECTIVE_INET


def fetch_offers(num_gpus: int, min_gpu_ram: int, disk: int) -> tuple[dict, ...]:
    blocklist = load_blocklist()
    blocked_machines = blocklist.machine_ids
    blocked_hosts = blocklist.host_ids
    extra_criteria = config.load().offers.extra_criteria
    # Excluded by the query too, not only by offer_allowed afterwards: the search
    # leaves out near-duplicates of the offers it returns (see SEARCH_LIMIT), so
    # a blocked machine could hide an identical sibling on the same host.
    blocked_criteria = tuple(
        f"{field} notin [{','.join(map(str, sorted(ids)))}]"
        for field, ids in (("machine_id", blocked_machines), ("host_id", blocked_hosts))
        if ids
    )

    def search(cap: float | None) -> tuple[dict, ...]:
        criteria = (
            *STATIC_CRITERIA,
            f"num_gpus={num_gpus}",
            f"gpu_ram >= {min_gpu_ram}",
            *((f"dph <= {cap}",) if cap is not None else ()),
            # Require a working GPU-GPU interconnect. bw_nvlink>0 reliably weeds
            # out the broken SYS-topology boxes whose collectives hang or crawl
            # (which wrecks data sharding). A stricter filter would be > 100.
            *(("bw_nvlink > 0",) if num_gpus > 1 else ()),
            *blocked_criteria,
            # last, so they replace any built-in on the same field and operator
            *extra_criteria,
        )
        query = " ".join(criteria)
        data = api.search_offers(query, order="dph", storage=disk, limit=SEARCH_LIMIT)
        # Drop AVX-less CPUs, which the query can't express, and blocklisted
        # hardware again, in case extra_criteria overrode its exclusion.
        allowed = (o for o in data if offer_allowed(o, blocked_machines, blocked_hosts))
        return tuple(sorted(allowed, key=lambda o: api.require_field(o, "dph_total")))

    # see SEARCH_LIMIT for the strategy
    offers = search(None)
    if len(offers) > FOCUS_RANK:
        focus_cap = api.require_field(offers[FOCUS_RANK - 1], "dph_total")
        # Both searches can return the same machine, even under different offer
        # ids; keep its cheapest offer.
        by_machine: dict[int, dict] = {}
        for o in sorted(
            offers + search(focus_cap),
            key=lambda o: api.require_field(o, "dph_total"),
        ):
            by_machine.setdefault(api.require_field(o, "machine_id"), o)
        offers = tuple(by_machine.values())
    return offers[:TOP_N]


# Shown when you have no templates of your own and none in the config: the first
# few of vast.ai's recommended templates (36 of them in Dec 2026, more than the
# letters to pick them by), leaving out the VM ones, which aren't the docker
# containers the rest of vastpp is built around.
RECOMMENDED_TEMPLATES_MAX = 10


def fetch_templates(user_id: int) -> tuple[tuple[dict, ...], bool]:
    """Templates to rent with, and whether they are vast.ai's recommended ones.

    Your own templates come first, then those listed in rent.templates. If that
    makes none, the recommended ones stand in, so renting works out of the box.
    """
    templates = list(api.search_templates(f"creator_id={user_id}"))
    hashes = config.load().rent.templates
    if hashes:
        by_hash = {
            api.require_field(t, "hash_id"): t
            for t in api.search_templates(f"hash_id in [{','.join(hashes)}]")
        }
        have = {api.require_field(t, "hash_id") for t in templates}
        for h in hashes:
            if h not in by_hash:
                print(
                    f"warning: template {h} from {config.CONFIG_PATH} not found",
                    file=sys.stderr,
                )
            elif h not in have:
                templates.append(by_hash[h])
                have.add(h)
    if templates:
        return tuple(templates), False
    recommended = (
        t
        for t in api.search_templates("recommended=true")
        if not api.require_field(t, "vm")
    )
    return tuple(recommended)[:RECOMMENDED_TEMPLATES_MAX], True


def monthly_outflow(instances: Sequence[Mapping]) -> float:
    total = 0.0
    for inst in instances:
        if api.require_field(inst, "cur_state") == "running":
            hourly = api.require_field(inst, "dph_total")
        else:
            hourly = api.require_field(inst, "storage_total_cost")
        total += hourly * HOURS_PER_MONTH
    return total


def table_lines(
    columns: Sequence[tuple[str, str]], rows: Sequence[Sequence[str]]
) -> tuple[str, ...]:
    """Lay out rows under (header, align) columns, each as wide as its widest cell.

    align is "<" or ">" as in a format spec, or "/" for "a/b" cells, which line
    up on the slash and otherwise right-align. Returns the header line followed
    by one line per row, so line k + 1 is row k; a single row can then be
    reprinted under the header with the widths of the full table.
    """
    headers = tuple(header for header, _ in columns)
    if rows:
        # pad the "/" columns' cells first, so from here on they are plain ">"
        rows = tuple(
            zip(
                *(
                    align_slashes(cells) if align == "/" else cells
                    for (_, align), cells in zip(
                        columns, zip(*rows, strict=True), strict=True
                    )
                ),
                strict=True,
            )
        )
    aligns = tuple(">" if align == "/" else align for _, align in columns)
    widths = tuple(max(map(len, cells)) for cells in zip(headers, *rows, strict=True))
    return tuple(
        # rstrip: a left-aligned last column would otherwise pad to its width
        " ".join(
            f"{cell:{align}{width}}"
            for cell, align, width in zip(cells, aligns, widths, strict=True)
        ).rstrip()
        for cells in (headers, *rows)
    )


def align_slashes(cells: Sequence[str]) -> tuple[str, ...]:
    """Right-align both sides of the slash in "a/b" cells, so the slashes line up."""
    sides = tuple(cell.partition("/")[::2] for cell in cells)
    num_width = max(len(num) for num, _ in sides)
    den_width = max(len(den) for _, den in sides)
    return tuple(f"{num:>{num_width}}/{den:>{den_width}}" for num, den in sides)


def fmt_hourly(dph: float) -> str:
    """Format a $/hr price to 2 significant digits, in cents ("8.5c", "12c")
    while those take at most 2 digits, else in dollars ("1.2$", "12$")."""
    # "#" keeps the trailing zero of 1.0, but also leaves a bare point on 10.
    cents = f"{dph * 100:#.2g}".rstrip(".")
    if "e" not in cents:  # .2g switches to e-notation from 3 digits up
        return f"{cents}c"
    # max: a price just under $1 can round up to 100c but down to 0.99$
    dollars = f"{max(dph, 1.0):#.2g}".rstrip(".")
    if "e" in dollars:  # $100/hr and up
        dollars = f"{dph:.0f}"
    return f"{dollars}$"


OFFER_COLUMNS = (
    ("#", ">"),
    ("id", ">"),
    ("/hr", ">"),
    ("$/mo", ">"),
    ("gpu", "<"),
    ("ram", ">"),
    ("dlp", ">"),
    ("cc", ">"),
    ("arch", "<"),
    ("vcpu", "/"),
    ("cpu", "<"),
    ("ram", "/"),
    ("geo", "<"),
)


def offer_cells(i: int, o: Mapping) -> tuple[str, ...]:
    dph = api.require_field(o, "dph_total")
    n = api.require_field(o, "num_gpus")
    gpu_name = api.require_field(o, "gpu_name")
    # round, not truncate: gpu_ram (MiB) is what the driver exposes, often a bit
    # under the nominal size (an 8 GB RTX 5060 reports 8151)
    gpu_gb = round(api.require_field(o, "gpu_ram") / 1024)
    compute_cap = api.require_field(o, "compute_cap")
    # CPU and RAM show as ours/machine. cpu_cores counts the machine's threads
    # and cpu_cores_effective our share of them (fractional on odd slices,
    # shown to 2 significant digits; .2g alone turns >= 100 into 1.3e+02).
    # cpu_ram (MiB) is already our share; vast.ai doesn't report the machine's,
    # but every slice size of a machine gives the same cpu_ram / gpu_frac.
    vcpus = api.require_field(o, "cpu_cores_effective")
    vcpus_label = f"{vcpus:.2g}" if vcpus < 10 else f"{vcpus:.0f}"
    ram_gib = api.require_field(o, "cpu_ram") / 1024
    total_ram_gib = ram_gib / api.require_field(o, "gpu_frac")
    if n > 1:
        gpu_label = f"{n}x {gpu_name}"
        vram_label = f"{n}x {gpu_gb}"
    else:
        gpu_label = gpu_name
        vram_label = str(gpu_gb)
    return (
        str(i + 1),
        str(o["id"]),
        fmt_hourly(dph),
        f"{dph * HOURS_PER_MONTH:.0f}",
        gpu_label,
        vram_label,
        f"{api.require_field(o, 'dlperf'):.0f}",
        f"{compute_cap / 100:.1f}",
        gpu_arch(compute_cap),
        f"{vcpus_label}/{api.require_field(o, 'cpu_cores')}",
        short_cpu_name(api.require_field(o, "cpu_name")),
        f"{ram_gib:.0f}/{total_ram_gib:.0f}",
        str(api.require_field(o, "geolocation")),
    )


def offer_lines(offers: Sequence[Mapping]) -> tuple[str, ...]:
    return table_lines(
        OFFER_COLUMNS, tuple(offer_cells(i, o) for i, o in enumerate(offers))
    )


def fmt_offers(offers: Sequence[Mapping]) -> str:
    if not offers:
        return "  (no offers match)"
    return "\n".join(offer_lines(offers))


INSTANCE_COLUMNS = (
    ("#", "<"),
    ("id", ">"),
    ("state", "<"),
    ("/hr", ">"),
    ("gpu", "<"),
    ("label", "<"),
)


def instance_cells(i: int, inst: Mapping) -> tuple[str, ...]:
    state = api.require_field(inst, "cur_state")
    if state == "running":
        hourly = api.require_field(inst, "dph_total")
    else:
        hourly = api.require_field(inst, "storage_total_cost")
    # gpu_name is null on a GPU-less box and label is null until set, so both
    # keep their `or ''` -- present key, legitimately-null value.
    return (
        chr(ord("a") + i),
        str(inst["id"]),
        state,
        fmt_hourly(hourly),
        str(api.require_field(inst, "gpu_name") or ""),
        str(api.require_field(inst, "label") or ""),
    )


def instance_lines(instances: Sequence[Mapping]) -> tuple[str, ...]:
    assert len(instances) <= 26, "too many instances for letter enumeration"
    return table_lines(
        INSTANCE_COLUMNS,
        tuple(instance_cells(i, inst) for i, inst in enumerate(instances)),
    )


def fmt_instances(instances: Sequence[Mapping]) -> str:
    if not instances:
        return "  (none)"
    return "\n".join(instance_lines(instances))


TEMPLATE_COLUMNS = (
    ("#", "<"),
    ("hash", "<"),
    ("name", "<"),
    ("runtype", "<"),
    ("disk", ">"),
    ("image", "<"),
)


def template_cells(i: int, t: Mapping) -> tuple[str, ...]:
    # recommended_disk_space is an optional hint a template may omit; the rest
    # are core identity fields always present on a template.
    disk = t.get("recommended_disk_space") or 0
    return (
        chr(ord("A") + i),
        str(api.require_field(t, "hash_id")),
        str(api.require_field(t, "name")),
        str(api.require_field(t, "runtype")),
        f"{int(disk)}G",
        str(api.require_field(t, "image")),
    )


def fmt_templates(templates: Sequence[Mapping]) -> str:
    if not templates:
        return "  (none)"
    assert len(templates) <= 26, "too many templates for letter enumeration"
    lines = table_lines(
        TEMPLATE_COLUMNS, tuple(template_cells(i, t) for i, t in enumerate(templates))
    )
    return "\n".join(lines)


def fmt_runway(days: float) -> str:
    days_per_month = HOURS_PER_MONTH / 24
    seconds = days * 86400

    if days >= days_per_month:
        months = int(days / days_per_month)
        rem_days = int(days - months * days_per_month)
        m_word = "month" if months == 1 else "months"
        d_word = "day" if rem_days == 1 else "days"
        return f"{months} {m_word} {rem_days} {d_word}"

    if seconds >= 86400:
        d = int(seconds // 86400)
        h = int((seconds - d * 86400) // 3600)
        d_word = "day" if d == 1 else "days"
        return f"{d} {d_word} {h} h"

    if seconds >= 3600:
        h = int(seconds // 3600)
        m = int((seconds - h * 3600) // 60)
        return f"{h}h{m:02d}m"

    if seconds >= 60:
        m = int(seconds // 60)
        s = int(seconds - m * 60)
        return f"{m}m{s:02d}s"

    return f"{int(seconds)}s"


def fmt_until(now: datetime, eta: datetime) -> str:
    today = now.date()
    eta_date = eta.date()
    if eta_date == today:
        return f"until {eta:%H:%M}"
    if eta_date == today + timedelta(days=1):
        return f"until tomorrow, {eta:%H:%M}"
    return f"until {eta:%b} {eta.day}, {eta:%H:%M}"


# The fields of the create instance response that the rent action prints: the
# response also carries the new instance's own API key (instance_api_key).
CREATE_FIELDS = ("success", "new_contract", "error", "msg")


def rent_command(offer: Mapping, tmpl: Mapping, disk: int) -> str:
    """The vastai CLI equivalent of what the rent action does via the SDK.

    Like the rent action, it prints only CREATE_FIELDS of the response.
    """
    return (
        f"vastai create instance {offer['id']} "
        f"--template_hash {tmpl['hash_id']} --disk {disk} --cancel-unavail "
        f"--raw | jq '{{{', '.join(CREATE_FIELDS)}}}'"
    )


def prompt_choice(label: str, valid: set[str], *, casefold: bool = True) -> str:
    if len(valid) == 1:
        # nothing to choose -- skip the prompt and take the only option
        (only,) = valid
        print(f"{label} > {only} (only choice)")
        return only
    while True:
        try:
            raw = input(f"{label} > ").strip()
        except EOFError:
            print()
            raise
        ans = raw.lower() if casefold else raw
        if ans in valid:
            return ans
        print(f"  unrecognised: {raw!r}")


def prompt_yes_no(label: str) -> bool:
    return prompt_choice(label, {"y", "n"}) == "y"


def interactive_action(
    offers: Sequence[Mapping],
    instances: Sequence[Mapping],
    templates: Sequence[Mapping],
    disk: int,
) -> bool:
    """Run an interactive vastai action; return True iff a command actually ran."""
    if not sys.stdin.isatty():
        print("Example rent command:")
        if not offers or not templates:
            missing = "offers" if not offers else "templates"
            print(f"  (no {missing} available)")
            return False
        print(f"  {rent_command(offers[0], templates[0], disk)}")
        return False

    try:
        action = prompt_choice(
            "(r)ent, (d)estroy, sto(p), (s)tart, (q)uit",
            {"r", "d", "p", "s", "q"},
        )
        if action == "q":
            return False

        if action == "r":
            if not offers:
                print("no offers available")
                return False
            if not templates:
                print("no templates available")
                return False
            offer_idx = prompt_choice(
                f"Offer (1..{len(offers)})",
                {str(i + 1) for i in range(len(offers))},
                casefold=False,
            )
            offer = offers[int(offer_idx) - 1]
            last_t = chr(ord("A") + len(templates) - 1)
            tmpl_letter = prompt_choice(
                f"Template (A..{last_t})",
                {chr(ord("A") + i) for i in range(len(templates))},
                casefold=False,
            )
            tmpl = templates[ord(tmpl_letter) - ord("A")]
            # --disk is authoritative (it also priced the offers list), but flag
            # when it undershoots what the template says it needs.
            recommended = int(tmpl.get("recommended_disk_space") or 0)
            if disk < recommended:
                print(
                    f"  warning: --disk {disk} GiB is below the template's "
                    f"recommended {recommended} GiB"
                )
            # reprint the chosen row with the widths of the table shown above
            lines = offer_lines(offers)
            header, row = lines[0], lines[int(offer_idx)]
            # Display the equivalent CLI command; the call itself goes through the
            # in-process SDK below.
            display = rent_command(offer, tmpl, disk)
        else:
            if not instances:
                print("no instances available")
                return False
            last_i = chr(ord("a") + len(instances) - 1)
            inst_letter = prompt_choice(
                f"Instance (a..{last_i})",
                {chr(ord("a") + i) for i in range(len(instances))},
            )
            inst = instances[ord(inst_letter) - ord("a")]
            lines = instance_lines(instances)
            header, row = lines[0], lines[ord(inst_letter) - ord("a") + 1]
            verb = {"d": "destroy", "p": "stop", "s": "start"}[action]
            tail = " -y" if action == "d" else ""
            display = f"vastai {verb} instance {inst['id']}{tail}"

        print()
        print(header)
        print(row)
        print(f"  {display}")
        if not prompt_yes_no("Run this? (y/n)"):
            return False
    except EOFError:
        return False

    try:
        # the following special handling of "r" should be redundant now that we
        # have the option --check-avail set, it stays here for now just in case we
        # get other failures, but it should not happen any more
        if action == "r":
            data = api.create_instance(
                int(offer["id"]), template_hash=str(tmpl["hash_id"]), disk=disk
            )
            # only CREATE_FIELDS: never the instance's API key
            shown = {k: data[k] for k in CREATE_FIELDS if k in data}
            print(json.dumps(shown, indent=2))
            if not data["success"]:
                contract = data["new_contract"]
                print(f"\nCreate returned success=False; destroying {contract}.")
                api.destroy_instance(int(contract))
            return True

        if action == "d":
            api.destroy_instance(int(inst["id"]))
        elif action == "p":
            api.stop_instance(int(inst["id"]))
        else:
            api.start_instance(int(inst["id"]))
        return True
    except api.VastApiError as err:
        # nothing changed server-side, so report and skip the post-action refresh
        print(f"\n{err}")
        return False


def print_runway(instances: Sequence[Mapping], credit: float) -> None:
    monthly = monthly_outflow(instances)
    print(f"Monthly outflow: ${monthly:.2f}")
    print(f"Credit remaining: ${credit:.2f}")
    if monthly > 0:
        runway_days = credit / monthly * (HOURS_PER_MONTH / 24)
        now = datetime.now()
        eta = now + timedelta(days=runway_days)
        print(f"Runway: {fmt_runway(runway_days)} ({fmt_until(now, eta)})")


def fetch_all(
    num_gpus: int, min_gpu_ram: int, disk: int
) -> tuple[tuple[dict, ...], dict, tuple[tuple[dict, ...], bool], tuple[dict, ...]]:
    """Concurrently fetch the four sections; return (instances, user, templates, offers).

    All four come from distinct REST endpoints (vast.ai has no batch query), but
    they are independent HTTP reads so we fan them out across threads -- one
    shared in-process client, wall-clock collapses to the single slowest call.
    Templates is the lone dependency: it filters on `creator_id`, so it needs the
    user id and can only be submitted once `show user` returns. (Dropping the
    filter to fetch templates in parallel does not help: an unfiltered template
    search returns the public catalogue and omits the user's own templates.)
    """
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_instances = pool.submit(api.show_instances)
        f_user = pool.submit(api.show_user)
        f_offers = pool.submit(fetch_offers, num_gpus, min_gpu_ram, disk)
        user = f_user.result()
        f_templates = pool.submit(fetch_templates, int(user["id"]))
        return (
            f_instances.result(),
            user,
            f_templates.result(),
            f_offers.result(),
        )


def run(*, num_gpus: int, min_gpu_ram: int, disk: int) -> int:
    """`vastpp` with no subcommand: print the dashboard, then act on a terminal."""
    blocklist = load_blocklist()
    if blocklist.machines or blocklist.hosts:
        print(
            f"Blocklist active ({BLOCKLIST_PATH}): {len(blocklist.machines)} "
            f"machine(s), {len(blocklist.hosts)} host(s) excluded",
            flush=True,
        )

    # The four reads run concurrently (see fetch_all); the whole dashboard lands
    # in roughly one round-trip, so we just print the sections in a fixed order
    # once they are all in.
    instances, user, (templates, recommended), offers = fetch_all(
        num_gpus, min_gpu_ram, disk
    )

    print(f"Current instances ({len(instances)}):")
    print(fmt_instances(instances))
    print()

    print_runway(instances, api.require_field(user, "credit"))
    print()

    if recommended:
        print(
            f"Templates ({len(templates)}, vast.ai's recommended: you have none of "
            f"your own and none in {config.CONFIG_PATH}):"
        )
    else:
        print(f"Templates ({len(templates)}):")
    print(fmt_templates(templates))
    print()

    print(f"Top {len(offers)} offers ({disk} GiB storage):")
    print(fmt_offers(offers))
    print(flush=True)

    if interactive_action(offers, instances, templates, disk):
        print()
        sync.sync()
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_instances = pool.submit(api.show_instances)
            f_user = pool.submit(api.show_user)
            instances = f_instances.result()
            user = f_user.result()
        print()
        print_runway(instances, api.require_field(user, "credit"))
    return 0
