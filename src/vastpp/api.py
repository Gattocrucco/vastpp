"""In-process access to the vast.ai API for vastpp.

Wraps a single, lazily-built ``VastAI`` SDK client behind small typed helpers:
the reads the dashboard needs (user, instances, offers, templates) and the
instance mutations (create/destroy/start/stop). Sharing one client lets the
independent reads run concurrently -- ``VastClient`` builds a fresh
``requests.Session`` per call, so it is thread-safe for separate requests -- and
pays the SDK import cost once per process rather than once per query.

``scrub`` / ``install_scrubbing_excepthook`` redact the api_key the SDK embeds in
request URLs, so it cannot leak into tracebacks or logs.
"""

import functools
import json
import re
import sys
import traceback
from collections.abc import Mapping

# The SDK leaks the api_key query param into exception URLs (and --explain
# output). Redact it before anything we print can reach a log or a screen.
_APIKEY_RE = re.compile(r"(api_key=)[^&\s\"']+")


def scrub(text: str) -> str:
    """Redact ``api_key=...`` secrets the SDK embeds in URLs/exception text."""
    return _APIKEY_RE.sub(r"\1<redacted>", text)


def install_scrubbing_excepthook() -> None:
    """Route unhandled tracebacks through scrub().

    An HTTPError from any SDK call carries the request URL -- complete with the
    api_key query param -- in its message. Left to the default excepthook, that
    secret would be printed verbatim on any uncaught failure. Entry points call
    this so a crash can never spill the key to the terminal or a log.
    """

    def hook(exc_type, exc, tb):
        sys.stderr.write(scrub("".join(traceback.format_exception(exc_type, exc, tb))))

    sys.excepthook = hook


def require_field(record: Mapping, key: str):
    """Return ``record[key]``, raising if the key is absent.

    The vast.ai reads we depend on -- instances above all -- are expected to
    carry every field we touch. A missing key means the API schema shifted under
    us, and we want that loud at the read site, not silently masked by the
    ``None`` that ``Mapping.get`` would hand back. (A masked ``None`` is exactly
    how a bad machine could slip past the sync's ``host_id``/``machine_id``
    blocklist write without a trace.) A present-but-null value is returned as-is:
    only an *absent key* is an error, so genuinely-nullable fields (e.g. an
    instance's ``label``, null until set) stay the caller's business via the
    usual ``or`` fallbacks.
    """
    try:
        return record[key]
    except KeyError:
        raise KeyError(
            f"vast.ai record (id={record.get('id', '?')!r}) is missing expected "
            f"field {key!r}; the API schema may have changed"
        ) from None


@functools.cache
def _client():
    """Build (once) and cache the shared VastAI client.

    Imported lazily so merely importing this module does not drag in the SDK.
    ``raw=True`` makes methods return plain JSON dicts/lists, like the vastai
    CLI's ``--raw`` output.
    """
    from vastai import VastAI

    return VastAI(raw=True)


# --- reads -----------------------------------------------------------------


def show_user() -> dict:
    return dict(_client().show_user())


def show_instances() -> tuple[dict, ...]:
    """All instances for the authenticated user, via the paginated v1 API.

    The v1 endpoint caps each page at 25 rows and hands back a continuation
    ``next_token``, so we loop until it is exhausted. ``select_cols`` is left
    unset so the server returns its full column set (matching ``vastai show
    instances-v1 --raw``), which carries every field the callers read --
    verified field-for-field against a live instance.

    One semantic caveat survives the migration: v1's ``duration`` is the contract
    length (``end_date - start_date``), NOT the elapsed instance age that v0's
    ``duration`` reported. Age now comes from the ``start_date`` epoch instead
    (see ``sync.instance_age_s``); everything else matches v0 one-to-one.
    """
    client = _client()
    params = {
        "select_filters": json.dumps({}),
        "order_by": json.dumps([{"col": "id", "dir": "asc"}]),
        "limit": 25,
    }
    instances: list[dict] = []
    while True:
        page = client.show_instances_v1(dict(params))
        instances.extend(page.get("instances", []))
        token = page.get("next_token")
        if not token:
            return tuple(instances)
        params["after_token"] = token


def search_offers(
    query: str, *, order: str, storage: float, limit: int
) -> tuple[dict, ...]:
    return tuple(
        _client().search_offers(query, order=order, storage=storage, limit=limit)
    )


def search_templates(query: str) -> tuple[dict, ...]:
    """Search templates with a CLI-style ``"field=value ..."`` query string.

    The SDK passes ``select_filters`` through verbatim, so a raw query string
    400s; the CLI first parses it into the operator-dict form the API expects.
    Replicate that one parse step here so callers can keep using the string form.
    """
    from vastai.api.query import parse_query, templates_fields

    parsed = parse_query(query, {}, templates_fields)
    return tuple(_client().search_templates(parsed))


# --- mutations -------------------------------------------------------------


class VastApiError(RuntimeError):
    """A vast.ai mutation the API rejected, carrying the server's explanation."""


def _mutate(action: str, call):
    """Run a mutation, converting an HTTPError into a VastApiError.

    The SDK's ``raise_for_status()`` throws away the response body, but that
    body is where the API says *why* a request was refused (e.g.
    ``{"error": "insufficient_credit", "msg": "Your account lacks credit..."}``).
    Re-raise with the body's error/msg attached -- scrubbed -- so the
    interactive loop can print the actual reason instead of a bare
    ``400 Bad Request`` traceback.
    """
    import requests

    try:
        return call()
    except requests.HTTPError as err:
        detail = ""
        if err.response is not None:
            try:
                body = err.response.json()
                detail = ": ".join(
                    str(body[k]) for k in ("error", "msg") if body.get(k)
                )
            except ValueError:
                detail = err.response.text.strip()
        msg = scrub(str(err))
        if detail:
            msg = f"{msg}\n  {scrub(detail)}"
        raise VastApiError(f"{action} failed: {msg}") from err


def create_instance(offer_id: int, *, template_hash: str, disk: int) -> dict:
    # cancel_unavail: if the offer is gone by the time we ask, fail fast instead
    # of leaving a half-created contract hanging.
    return dict(
        _mutate(
            "create_instance",
            lambda: _client().create_instance(
                offer_id, template_hash=template_hash, disk=disk, cancel_unavail=True
            ),
        )
    )


def destroy_instance(instance_id: int) -> dict:
    return dict(
        _mutate("destroy_instance", lambda: _client().destroy_instance(instance_id))
    )


def label_instance(instance_id: int, label: str) -> dict:
    return dict(
        _mutate("label_instance", lambda: _client().label_instance(instance_id, label))
    )


def start_instance(instance_id: int) -> dict:
    return dict(
        _mutate("start_instance", lambda: _client().start_instance(instance_id))
    )


def stop_instance(instance_id: int) -> dict:
    return dict(_mutate("stop_instance", lambda: _client().stop_instance(instance_id)))
