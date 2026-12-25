#!/usr/bin/env python3
"""Compare infra/azure/cloudflare-ipv4.json with the ranges Cloudflare publishes.

When ``restrictIngressToCloudflare`` is on, both cloud apps refuse every address
outside that file. A range Cloudflare adds and the file lacks is an outage for
whoever is routed through it; a range Cloudflare gives up and the file keeps is
an opening for its next owner. Only reads one public page, and changes nothing.
"""
from __future__ import annotations

import argparse
import datetime
import ipaddress
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Sequence

LIST_PATH = Path(__file__).resolve().parents[1] / "infra" / "azure" / "cloudflare-ipv4.json"
SOURCE = "https://www.cloudflare.com/ips-v4"
_MAX_BYTES = 64 * 1024
_KEYS = {"source", "retrieved", "ipv4_cidrs"}


class IpListError(Exception):
    """A safe, user-facing checker failure."""


def parse_ranges(values: Sequence[object], origin: str) -> set[ipaddress.IPv4Network]:
    """Validate ranges before anyone trusts them as an allow list."""

    ranges: set[ipaddress.IPv4Network] = set()
    for value in values:
        try:
            network = ipaddress.IPv4Network(value) if isinstance(value, str) else None
        except ValueError:
            network = None
        # A /0 or a private range in an allow list is a mistake, never Cloudflare.
        if network is None or "/" not in str(value) or network.prefixlen < 8 or not network.is_global:
            raise IpListError(f"{origin} contains something that is not a public IPv4 range")
        if network in ranges:
            raise IpListError(f"{origin} lists a range twice")
        ranges.add(network)
    if not ranges:
        raise IpListError(f"{origin} is empty")
    return ranges


def load_checked_in(path: Path = LIST_PATH) -> tuple[set[ipaddress.IPv4Network], str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise IpListError(f"could not read {path.name}") from exc
    if not isinstance(data, dict) or set(data) != _KEYS or data["source"] != SOURCE:
        raise IpListError(f"{path.name} does not have the expected shape")
    if not isinstance(data["ipv4_cidrs"], list):
        raise IpListError(f"{path.name} does not have the expected shape")
    try:
        retrieved = datetime.date.fromisoformat(data["retrieved"]).isoformat()
    except (TypeError, ValueError) as exc:
        raise IpListError(f"{path.name} has no valid retrieved date") from exc
    return parse_ranges(data["ipv4_cidrs"], path.name), retrieved


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # type: ignore[override]
        return None


def fetch_published() -> str:
    # Cloudflare refuses urllib's default "Python-urllib/3.x" (error 1010).
    request = urllib.request.Request(SOURCE, headers={"User-Agent": "wattracker-ip-check"})
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=30) as response:
            body = response.read(_MAX_BYTES + 1)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise IpListError(f"could not fetch {SOURCE}") from exc
    if len(body) > _MAX_BYTES:
        raise IpListError("the published list is implausibly large")
    try:
        return body.decode("ascii")
    except UnicodeDecodeError as exc:
        raise IpListError("the published list is not plain text") from exc


def main(
    argv: Sequence[str] | None = None,
    *,
    fetch: Callable[[], str] = fetch_published,
    path: Path = LIST_PATH,
) -> int:
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    try:
        ours, retrieved = load_checked_in(path)
        published = parse_ranges(fetch().split(), "the published list")
    except IpListError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    missing, extra = sorted(published - ours), sorted(ours - published)
    if not missing and not extra:
        print(f"{path.name} (retrieved {retrieved}) matches {SOURCE}: {len(ours)} ranges")
        return 0
    for network in missing:
        print(f"missing: {network} (visitors routed through it would get HTTP 403)")
    for network in extra:
        print(f"extra: {network} (no longer Cloudflare's)")
    print(
        f"error: update ipv4_cidrs and retrieved in {path.name}, merge it, then deploy with "
        "scripts/deploy_cloud.py --always-deploy",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
