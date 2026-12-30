"""Check that the cloud profile's abstraction model is the newest Haiku.

The hosted abstraction model is pinned once, as the ``abstractionModel``
parameter default in ``infra/main.bicep``. An undated model id follows
updates only within its own generation, so a newer Haiku never reaches the
deployment by itself. This check reads the pin from the Bicep source and
compares it against Azure's model catalog for the deployment region, so a newer
generation surfaces as a failing scheduled run and the move to it stays a
deliberate one-line change.

Only offers a Foundry deployment could use count: hosted on Azure, sold as Global
Standard, and generally available, so neither in preview nor being withdrawn.
Three conditions fail the check:

- **A newer Haiku is offered**, by the catalog's creation date.
- **The pin is not offered.** It is retired, being withdrawn, or mistyped. A catalog with no
  deployable Haiku at all is reported too, since it can confirm nothing.
- **The pin is close to retirement**: its published date is
  ``RETIREMENT_NOTICE_DAYS`` away or less. A missing date is reported, because
  the check could then never give this warning.

It never passes for want of an answer. A failed sign-in, a refused read or a
response of another shape raises, which fails the run.

The catalog is read with a token from the Azure CLI's current sign-in. The only
right it needs is ``Microsoft.CognitiveServices/locations/models/read``.

Usage::

    .venv/bin/python -m scripts.check_abstraction_model \\
        --subscription ID --location REGION [--bicep PATH]

Exit status: 0 when the pin is current, 1 with findings.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

MAIN_BICEP = Path(__file__).resolve().parent.parent / "infra" / "main.bicep"

HAIKU_PREFIX = "claude-haiku-"
RETIREMENT_NOTICE_DAYS = 60
GENERALLY_AVAILABLE = "GenerallyAvailable"

RESOURCE_MANAGER = "https://management.azure.com/"
CATALOG_API_VERSION = "2025-12-01"

_PIN_DECLARATION = re.compile(r"^\s*param\s+abstractionModel\b(.*)$", re.MULTILINE)
_PIN_DEFAULT = re.compile(r"^\s*string\s*=\s*'([^']+)'\s*$")
_LINE_COMMENT = re.compile(r"//.*$", re.MULTILINE)


@dataclass(frozen=True)
class Offer:
    """One Haiku the deployment could use, merged over its catalog entries."""

    id: str
    created_at: datetime
    retires_on: date | None


def read_pin(bicep_text: str) -> str:
    """The ``abstractionModel`` default declared in Bicep source.

    Raises:
        ValueError: If the parameter is not declared exactly once with a
            string default. An unreadable pin is an error, never a guess.
    """
    declarations = _PIN_DECLARATION.findall(_LINE_COMMENT.sub("", bicep_text))
    if len(declarations) != 1:
        raise ValueError(f"expected one abstractionModel declaration, found {len(declarations)}")
    match = _PIN_DEFAULT.match(declarations[0])
    if match is None:
        raise ValueError("abstractionModel declares no string default")
    return match.group(1)


def _deployable_skus(model: dict[str, Any]) -> list[dict[str, Any]]:
    """The model's Global Standard skus, or none when it is not a usable Haiku."""
    if (
        model.get("format") != "Anthropic"
        or not str(model.get("name")).startswith(HAIKU_PREFIX)
        or model.get("lifecycleStatus") != GENERALLY_AVAILABLE
        or (model.get("capabilities") or {}).get("hostedOn") != "azure"
    ):
        return []
    return [
        sku
        for sku in model.get("skus") or []
        if sku.get("name") == "GlobalStandard" and sku.get("lifecycleStatus") == GENERALLY_AVAILABLE
    ]


def parse_offers(entries: list[dict[str, Any]]) -> list[Offer]:
    """The deployable Haikus among the catalog's entries, one per model id.

    The catalog repeats a model per resource kind and per version. The merged
    offer was created when the model first appeared and lasts until its last
    listed version retires.

    Raises:
        ValueError: If a deployable Haiku carries no creation date, since it
            could not be ordered against the pin.
    """
    offers: dict[str, Offer] = {}
    for entry in entries:
        model = entry["model"]
        skus = _deployable_skus(model)
        if not skus:
            continue
        name = model["name"]
        created = (model.get("systemData") or {}).get("createdAt")
        if not created:
            raise ValueError(f"the model catalog gives no creation date for {name!r}")
        created_at = datetime.fromisoformat(created)
        published = [sku.get("deprecationDate") for sku in skus]
        published.append((model.get("deprecation") or {}).get("inference"))
        dates = [datetime.fromisoformat(value).date() for value in published if value]
        retires_on = min(dates) if dates else None
        known = offers.get(name)
        if known is not None:
            created_at = min(created_at, known.created_at)
            retires_on = max(filter(None, (retires_on, known.retires_on)), default=None)
        offers[name] = Offer(name, created_at, retires_on)
    return list(offers.values())


def assess(pin: str, offers: list[Offer], today: date) -> list[str]:
    """Findings for a pin against the deployable offers; empty when current."""
    if not offers:
        return ["the model catalog offers no deployable Haiku, so the pin cannot be confirmed"]
    pinned = next((offer for offer in offers if offer.id == pin), None)
    if pinned is None:
        return [
            f"pinned abstraction model {pin!r} is not offered as generally available; "
            "it is retired, being withdrawn, or mistyped"
        ]
    findings = []
    # Every model created at the latest instant is newest, so a tie never
    # turns on the order the catalog happens to list them in.
    latest = max(offer.created_at for offer in offers)
    if pinned.created_at != latest:
        newest = sorted(repr(offer.id) for offer in offers if offer.created_at == latest)
        findings.append(
            f"pinned abstraction model {pin!r} (offered since {pinned.created_at.date()}) is not "
            f"the newest Haiku; {', '.join(newest)} (offered since {latest.date()}) is newer"
        )
    if pinned.retires_on is None:
        findings.append(f"the model catalog gives no retirement date for the pin {pin!r}")
    elif (pinned.retires_on - today).days <= RETIREMENT_NOTICE_DAYS:
        findings.append(
            f"pinned abstraction model {pin!r} retires on {pinned.retires_on}, "
            f"within {RETIREMENT_NOTICE_DAYS} days or already past"
        )
    return findings


# --- I/O edge ---


def _today() -> date:
    return datetime.now(UTC).date()


def _azure_get(url: str) -> dict[str, Any]:
    """One Azure Resource Manager read, authorized by the CLI's sign-in.

    The CLI supplies only the token. Its own ``az rest`` first looks the
    subscription in the URL up among those the sign-in lists, and an identity
    that can do nothing but read the catalog may list none.
    """
    token = subprocess.run(
        ["az", "account", "get-access-token", "--resource", RESOURCE_MANAGER]
        + ["--query", "accessToken", "--output", "tsv"],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
        timeout=120,
    ).stdout.strip()
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})  # noqa: S310 - fetch() admits only RESOURCE_MANAGER
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
        return json.load(response)


def fetch(
    subscription: str, location: str, get: Callable[[str], dict[str, Any]]
) -> list[dict[str, Any]]:
    """Every catalog entry for the region, across all pages.

    Raises:
        ValueError: If a response is not a listing, or links to a page outside
            Azure Resource Manager.
    """
    url = (
        f"{RESOURCE_MANAGER}subscriptions/{subscription}/providers/Microsoft.CognitiveServices"
        f"/locations/{location}/models?api-version={CATALOG_API_VERSION}"
    )
    entries: list[dict[str, Any]] = []
    while url:
        page = get(url)
        if not isinstance(page.get("value"), list):
            raise ValueError("the model catalog did not answer with a listing")
        entries.extend(page["value"])
        url = page.get("nextLink") or ""
        if url and not url.startswith(RESOURCE_MANAGER):
            raise ValueError(f"refusing a model catalog page link outside Azure: {url!r}")
    return entries


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--bicep", type=Path, default=MAIN_BICEP, help="Bicep file declaring the pin"
    )
    parser.add_argument("--subscription", required=True, help="subscription id to read under")
    parser.add_argument("--location", required=True, help="Azure region of the deployment")
    args = parser.parse_args(argv)
    for name in ("subscription", "location"):
        if not getattr(args, name):
            parser.error(f"--{name} is empty; the check cannot read the model catalog")

    pin = read_pin(args.bicep.read_text(encoding="utf-8"))
    offers = parse_offers(fetch(args.subscription, args.location, _azure_get))
    findings = assess(pin, offers, _today())
    for finding in findings:
        print(finding, file=sys.stderr)
    if not findings:
        print(f"abstraction model pin {pin!r} is the newest Haiku offered in {args.location}")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
