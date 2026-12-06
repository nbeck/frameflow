"""The CloudKit fixtures hold synthetic values only (RM3a, issue #141).

Every string in tests/fixtures/cloudkit must match an allowlisted synthetic pattern, so
a real record name, token, URL or checksum cannot be committed by accident.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "cloudkit"

# Every string value must be synthetic or CloudKit vocabulary. Keys are field names.
SYNTHETIC = [
    r"SynthMaster\d{4}\+AAAAAAAA/AAA",
    r"SynthFingerprintMismatch\d{4}",
    r"00000000-0000-4000-8000-[0-9a-f]{12}",
    r"00000000-0000-0000-0000-000000000000",
    r"SharedCollection-00000000-0000-4000-8000-0000000000aa",
    r"_synthetic_owner",
    r"ANONTOKENSYNTH\d{4}",
    r"https://p00-ckdatabasews\.icloud\.com:443",
    r"https://cvws\.icloud-content\.com/B/SIGNEDURLSYNTH-\d{4}-[A-Za-z]+/\$\{f\}\?o=SYNTH&e=0",
    r"SYNTH(CHK|REF|WRAP)-\d{4}-[A-Za-z]+(-v\d)?",
    r"SYNCTOKENSYNTH-P?\d+",
    r"synth-tag-(e?\d+b?|other)",
    r"synth-(library-info|post|share)",
    r"SYNTHENC|SYNTH album|synthetic(: [a-z ]+)?",
]
VOCABULARY = {
    "ASSETID", "ENCRYPTED_BYTES", "INT64", "REFERENCE", "STRING", "TIMESTAMP", "NONE",
    "REGULAR_CUSTOM_ZONE", "CPLAsset", "CPLLibraryInfo", "CPLMaster", "CPLPost",
    "cloudkit.share", "AUTHENTICATION_FAILED", "BAD_REQUEST", "NOT_FOUND", "THROTTLED",
    "TRY_AGAIN_LATER", "ZONE_NOT_FOUND", "public.heic", "public.jpeg", "public.png",
    "com.apple.quicktime-movie",
}  # fmt: skip
ALLOWED = re.compile("|".join(f"(?:{p})" for p in SYNTHETIC))


def strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


def test_fixtures_exist() -> None:
    assert len(list(FIXTURES.glob("*.json"))) >= 18


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("*.json")), ids=lambda p: p.name)
def test_every_fixture_string_is_synthetic(path: Path) -> None:
    unexpected = sorted(
        {
            s
            for s in strings(json.loads(path.read_text()))
            if s not in VOCABULARY and not ALLOWED.fullmatch(s)
        }
    )

    assert unexpected == []


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("*.json")), ids=lambda p: p.name)
def test_every_timestamp_is_synthetic(path: Path) -> None:
    text = path.read_text()
    millis = [int(m) for m in re.findall(r'"value":\s*(\d{12,})', text)]
    # 2020-01-01 to 2021-01-01, the synthetic range.
    assert all(1577836800000 <= ms < 1609459200000 for ms in millis)
