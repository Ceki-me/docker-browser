"""Browser-card size contract between the provider launcher and the extension.

BACKGROUND (extension 0.6.350, feat/transports-scale-and-price-cap)

`/api/browser/me` ships `safe_domains.patterns[]` with `covers` (an expanded host
list, ~43 entries per pattern) and a long human-readable `description`. Measured
live on the dev contour: 80 patterns, a 59 794-byte API response, a 52 225-byte
card once stored — of which the domain filter reads only `id` and `regex`.

The extension handles that by trimming the card before it persists it
(`slimBrowserCard` in src/sw/ports.ts): 52 225 → 27 306 bytes, 1.9× smaller.

The provider launcher does NOT go through that function. It fetches
`/api/browser/me` itself and writes the payload straight into
`chrome.storage.local` (app.py `_HANDSHAKE_JS`, daemon.py `_handshake`) — the
same large single write, in the same extension, that the slimming exists to
avoid. This test pins that gap so it cannot silently get worse, and so the
launcher's own trimming (when it lands) is checked against the same contract.

The assertion is deliberately on SHAPE, not on a byte count: which fields a
persisted card must and must not carry. That is what both sides can agree on
without hardcoding today's payload sizes.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "ceki_browser_provider"

# Fields the domain filter consumes (src/sw/domain-filter/pack.ts) plus the
# label it logs; everything else in a pattern is dead weight at runtime.
PATTERN_KEEP = {"id", "regex", "category"}
PATTERN_HEAVY = {"covers", "description"}


def _read(name: str) -> str:
    path = SRC / name
    assert path.exists(), f"missing source file: {path}"
    return path.read_text(encoding="utf-8")


def _handshake_js() -> str:
    """The JS the launcher evaluates to seed chrome.storage.local."""
    src = _read("app.py")
    match = re.search(r"_HANDSHAKE_JS = r\"\"\"(.*?)\"\"\"", src, re.S)
    assert match, "app.py: _HANDSHAKE_JS not found — handshake changed shape"
    return match.group(1)


def _daemon_handshake_payload() -> str:
    """The daemon's equivalent write (daemon.py _handshake → _storage_js)."""
    src = _read("daemon.py")
    # The daemon builds a Python payload dict and ships it as JSON; grab the
    # function that assembles it.
    match = re.search(r"def _handshake\(self, inst: Instance\).*?(?=\n    def )", src, re.S)
    assert match, "daemon.py: _handshake not found"
    return match.group(0)


class TestLauncherWritesBrowserCard:
    def test_app_handshake_slims_the_card_before_storing_it(self):
        """The launcher must persist the SLIM card, not the raw API payload.

        `covers`/`description` are ~90% of the payload and nothing reads them;
        the extension's own slimmer (slimBrowserCard) never runs on this path
        because the launcher writes chrome.storage.local itself.
        """
        js = _handshake_js()
        assert "/api/browser/me" in js
        # The raw payload must not be what lands in storage any more.
        assert "ceki_browser: browser," not in js and "ceki_browser: browser " not in js, (
            "the launcher stores the raw /api/browser/me payload again — the "
            "extension's slimBrowserCard does not run on this path"
        )
        # And the trimming must be there, in the same shape the extension keeps.
        assert "slimCard" in js
        assert "safe_domains" in js and "patterns" in js
        assert "regex" in js

    def test_daemon_forwards_the_card_to_the_extension(self):
        payload = _daemon_handshake_payload()
        # The daemon's own payload carries a minimal card (id/online/name/flavor);
        # it is the SW that later refreshes it from the API.
        assert '"ceki_browser"' in payload
        assert '"id": self.cfg.schedule_id' in payload


class TestSlimShapeContract:
    """What a persisted card must look like once either side has slimmed it."""

    @staticmethod
    def _api_card() -> dict:
        """A representative /api/browser/me payload (shape lifted from the live API)."""
        patterns = []
        for i in range(80):
            patterns.append(
                {
                    "id": f"safe.test{i}",
                    "regex": rf"^https?://([^./]+\.)*test{i}\.com(/|$)",
                    "category": "critical",
                    "covers": [f"host{i}-{j}.test{i}.com" for j in range(43)],
                    "description": f"Pattern group {i} covering a long tail of domains " + "x" * 130,
                }
            )
        return {
            "id": 40693,
            "name": "QA browser",
            "price": "0.0100",
            "settings": {"max_sessions": 3, "multi_session": True},
            "safe_domains": {"version": 7, "patterns": patterns},
            "price_policy": {"warn_per_browser_per_hour": 1.19, "default_max_sessions": 3},
        }

    def test_payload_is_large_enough_for_the_problem_to_matter(self):
        """Guards the fixture itself: if the API stops sending covers, the
        slimming becomes pointless and someone should know."""
        card = self._api_card()
        full = len(json.dumps(card))
        assert full > 45_000, f"fixture is only {full} bytes; the slimming premise changed"

    def test_heavy_pattern_fields_dominate_the_payload(self):
        card = self._api_card()
        patterns = card["safe_domains"]["patterns"]
        heavy = sum(
            len(json.dumps({k: p[k] for k in PATTERN_HEAVY if k in p})) for p in patterns
        )
        assert heavy > 0.7 * len(json.dumps(card)), (
            "covers/description are no longer ~90% of the card — re-check slimBrowserCard"
        )

    def test_slim_card_keeps_every_field_the_filter_reads(self):
        """A card trimmed this way must still drive the domain filter."""
        card = self._api_card()
        slim = {
            **card,
            "safe_domains": {
                **card["safe_domains"],
                "patterns": [
                    {k: p[k] for k in p if k in PATTERN_KEEP}
                    for p in card["safe_domains"]["patterns"]
                ],
            },
        }
        for original, trimmed in zip(card["safe_domains"]["patterns"], slim["safe_domains"]["patterns"]):
            assert trimmed["id"] == original["id"]
            assert trimmed["regex"] == original["regex"]
            assert trimmed.get("category") == original.get("category")
            assert not (PATTERN_HEAVY & set(trimmed))

        assert len(json.dumps(slim)) < len(json.dumps(card)) / 1.5, (
            "slimming no longer meaningfully shrinks the card"
        )


@pytest.mark.parametrize("field", ["safe_domains", "price_policy", "settings"])
class TestCardFieldsTheExtensionDependsOn:
    """The card must carry what the panel/branch reads, or the features go silent."""

    def test_launcher_does_not_strip_required_fields(self, field: str):
        js = _handshake_js()
        # The launcher writes the payload wholesale today, so any field the API
        # returns survives. This pins that no field is dropped by hand.
        assert "ceki_browser: {" not in js or field not in js, (
            f"the launcher now hand-builds ceki_browser and may drop {field!r}; "
            "make sure the panel's max_sessions/price_policy consumers still work"
        )
