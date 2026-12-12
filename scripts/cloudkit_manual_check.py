"""Manual check of the CloudKit reference provider against a real shared album (RM3b, #141).

Run by hand only; never by CI, pytest or an agent:

    uv run python scripts/cloudkit_manual_check.py < ~/frameflow/.test-album-link

It reads the link from stdin (getpass when stdin is a terminal) and refuses any argument.
It runs a full list_changes, an incremental list_changes with the returned state, then
fetch_rendition for one asset. The bytes are counted and dropped, never written.

It prints counts and yes/no answers only, including whether each still-Inferred field
(issue-141a review, D8) was present. It never prints a token, URL, record name, checksum,
album name or date. On error it prints the error class, status and serverErrorCode.
"""

from __future__ import annotations

import getpass
import json
import logging
import re
import sys
from collections import Counter
from typing import Any
from urllib.parse import urlsplit

from frameflow.providers import ReferenceProviderError, ReferenceState
from frameflow.providers.cloudkit import (
    DOWNLOAD_HOST_SUFFIX,
    DOWNLOAD_PLACEHOLDER,
    CloudKitProvider,
    HttpRequest,
    HttpResponse,
    UrllibTransport,
)

LIBRARY_ID = "manual-check"
DATE_FIELDS = ("originalCreationDate", "assetDate", "addedDate")
ORIENTATION_FIELDS = ("orientation", "originalOrientation")
# Field names whose small integer values are printed: deletion and visibility flags only.
FLAG_FIELD = re.compile(r"^is[A-Z]|deleted|hidden|expunged|trash", re.IGNORECASE)
VIDEO_TYPES = ("com.apple.quicktime-movie", "public.mpeg-4", "public.movie")


def yes(value: bool) -> str:
    return "yes" if value else "no"


class Observations:
    """Yes/no answers about response shapes, gathered per call. Holds no values."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, bool]]] = []
        # (call number, record type) -> field name -> records having it; flag values counted.
        self.census: dict[tuple[int, str], Counter[str]] = {}

    def add(self, call: str, seen: dict[str, bool]) -> None:
        self.calls.append((call, seen))

    def add_census(self, records: list[Any]) -> None:
        """Count field names per record type, and the values of flag-like fields only."""
        number = len(self.calls) + 1
        for record in records:
            if not isinstance(record, dict):
                continue
            record_type = str(record.get("recordType") or "(none)")
            counts = self.census.setdefault((number, record_type), Counter())
            counts["(records)"] += 1
            if record.get("deleted") is True:
                counts["(deleted=true)"] += 1
            for key, field in _fields(record).items():
                counts[key] += 1
                if FLAG_FIELD.search(key) and isinstance(field, dict):
                    value = field.get("value")
                    if isinstance(value, (bool, int)) and not isinstance(value, float):
                        counts[f"{key}={int(value)}"] += 1


def _fields(record: dict[str, Any]) -> dict[str, Any]:
    fields = record.get("fields")
    return fields if isinstance(fields, dict) else {}


def _resolve_seen(body: dict[str, Any]) -> dict[str, bool]:
    results = body.get("results")
    result = results[0] if isinstance(results, list) and results else {}
    result = result if isinstance(result, dict) else {}
    access = result.get("anonymousPublicAccess")
    access = access if isinstance(access, dict) else {}
    partition = access.get("databasePartition")
    return {
        "anonymousPublicAccess.tokenTTL": "tokenTTL" in access,
        "result tokenTTL": "tokenTTL" in result,
        "databasePartition has :443": isinstance(partition, str) and ":443" in partition,
        "requireAppleLogin present": "requireAppleLogin" in result,
    }


def _records_seen(records: list[Any]) -> dict[str, bool]:
    seen: dict[str, bool] = {}
    for record_type in ("CPLMaster", "CPLAsset"):
        typed = [
            _fields(r)
            for r in records
            if isinstance(r, dict) and r.get("recordType") == record_type
        ]
        for name in DATE_FIELDS + ORIENTATION_FIELDS:
            seen[f"{record_type} has {name}"] = any(name in f for f in typed)
    masters = [
        _fields(r) for r in records if isinstance(r, dict) and r.get("recordType") == "CPLMaster"
    ]
    seen["any VidCompl field"] = any("VidCompl" in key for f in masters for key in f)
    seen["any video UTI"] = any(
        isinstance(f.get("resOriginalFileType"), dict)
        and f["resOriginalFileType"].get("value") in VIDEO_TYPES
        for f in masters
    )
    seen["any deleted record"] = any(
        isinstance(r, dict) and r.get("deleted") is True for r in records
    )
    return seen


def _changes_seen(body: dict[str, Any]) -> dict[str, bool]:
    zones = body.get("zones")
    zone = zones[0] if isinstance(zones, list) and zones else {}
    zone = zone if isinstance(zone, dict) else {}
    records = zone.get("records")
    seen = {"moreComing present": "moreComing" in zone, "syncToken present": "syncToken" in zone}
    seen.update(_records_seen(records if isinstance(records, list) else []))
    return seen


def _download_urls(records: list[Any]) -> list[str]:
    urls: list[str] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        for key, field in _fields(record).items():
            if not key.endswith("Res") or not isinstance(field, dict):
                continue
            value = field.get("value")
            if isinstance(value, dict) and isinstance(value.get("downloadURL"), str):
                urls.append(value["downloadURL"])
    return urls


def _lookup_seen(body: dict[str, Any]) -> dict[str, bool]:
    records = body.get("records")
    records = records if isinstance(records, list) else []
    urls = _download_urls(records)
    hosts = [(urlsplit(u).hostname or "").lower() for u in urls]
    seen = {
        "downloadURL present": bool(urls),
        "downloadURL has the placeholder": bool(urls)
        and all(DOWNLOAD_PLACEHOLDER in u for u in urls),
        f"download host ends {DOWNLOAD_HOST_SUFFIX}": bool(hosts)
        and all(h.endswith(DOWNLOAD_HOST_SUFFIX) for h in hosts),
    }
    seen.update(_records_seen(records))
    return seen


class RecordingTransport:
    """Wraps the real transport; notes yes/no shape answers per call, never values."""

    def __init__(self, inner: UrllibTransport, observations: Observations) -> None:
        self._inner = inner
        self._observations = observations

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self._inner(request)
        path = urlsplit(request.url).path
        call = next((c for c in ("resolve", "changes/zone", "lookup") if path.endswith(c)), "other")
        seen: dict[str, bool] = {"status 200": response.status == 200}
        try:
            body = json.loads(response.body)
        except ValueError:
            body = None
        if response.status == 200 and isinstance(body, dict):
            if call == "resolve":
                seen.update(_resolve_seen(body))
            elif call == "changes/zone":
                seen.update(_changes_seen(body))
                zones = body.get("zones")
                zone = zones[0] if isinstance(zones, list) and zones else {}
                records = zone.get("records") if isinstance(zone, dict) else None
                self._observations.add_census(records if isinstance(records, list) else [])
            elif call == "lookup":
                seen.update(_lookup_seen(body))
        self._observations.add(call, seen)
        return response


def read_link() -> str:
    raw = getpass.getpass("Album link: ") if sys.stdin.isatty() else sys.stdin.read()
    text = raw.strip()
    cut = max(text.rfind("#"), text.rfind("/"))
    return text[cut + 1 :] if cut >= 0 else text


def run(link_token: str) -> int:
    observations = Observations()
    provider = CloudKitProvider(
        LIBRARY_ID,
        link_token,
        transport=RecordingTransport(UrllibTransport(), observations),
        download_transport=UrllibTransport((DOWNLOAD_HOST_SUFFIX,)),
    )
    try:
        full = provider.list_changes(ReferenceState())
        print(f"full: assets={len(full.assets)} removed={len(full.removed)}")
        print(f"full: skipped videos={full.skipped_videos}")
        print(f"full: Live Photo video parts={full.skipped_live_video_parts}")
        print(f"full: fingerprint mismatches={full.fingerprint_mismatches}")
        print(f"full: complete={yes(full.complete)}")
        print(f"full: sync token present={yes(full.state.sync_token is not None)}")

        incremental = provider.list_changes(full.state)
        print(
            f"incremental: assets={len(incremental.assets)} removed={len(incremental.removed)}"
            " (expected 0 and 0)"
        )
        print(f"incremental: complete={yes(incremental.complete)} (expected no)")

        if full.assets:
            data = provider.fetch_rendition(full.assets[0].provider_asset_id)
            print(f"fetch: rendition bytes={len(data)}")
            del data
        else:
            print("fetch: skipped (no assets)")
    except ReferenceProviderError as error:
        print(
            f"error: {type(error).__name__} status={error.status}"
            f" serverErrorCode={error.server_error_code}"
        )
        return 1
    finally:
        print("fields seen per call (Inferred items, D8):")
        for index, (call, seen) in enumerate(observations.calls, start=1):
            print(f"  call {index} {call}:")
            for name, present in seen.items():
                print(f"    {name}: {yes(present)}")
        print("  lookup batch of more than one name: not tested")
        print("field census per changes call (names and flag values only):")
        for (number, record_type), counts in sorted(observations.census.items()):
            print(f"  call {number} {record_type}:")
            for name, count in sorted(counts.items()):
                print(f"    {name}: {count}")
    return 0


def main() -> int:
    if sys.argv[1:]:
        print("usage: cloudkit_manual_check.py < link-file (takes no arguments)", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.WARNING)
    link_token = read_link()
    if not link_token:
        print("error: no link on stdin", file=sys.stderr)
        return 2
    return run(link_token)


if __name__ == "__main__":
    sys.exit(main())
