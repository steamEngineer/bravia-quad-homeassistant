"""Tests that every text used by the code exists in all languages."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from custom_components.bravia_quad.grpc_entity_registry import entity_spec_for_mapping
from custom_components.bravia_quad.grpc_mapping import GRPC_TCP_MAPPINGS

from .conftest import REPO_ROOT

INTEGRATION = REPO_ROOT / "custom_components/bravia_quad"
STRINGS = INTEGRATION / "strings.json"
LANGUAGES = sorted((INTEGRATION / "translations").glob("*.json"))


def _keys(node: Any, prefix: str = "") -> set[str]:
    """Return the paths of all texts in a translation file."""
    if not isinstance(node, dict):
        return {prefix}
    return set().union(*(_keys(v, f"{prefix}.{k}") for k, v in node.items()))


@pytest.mark.parametrize("language", LANGUAGES, ids=lambda path: path.stem)
def test_languages_match_strings(language: Any) -> None:
    """strings.json is the source of the translations."""
    assert _keys(json.loads(language.read_text(encoding="utf-8"))) == _keys(
        json.loads(STRINGS.read_text(encoding="utf-8"))
    )


def test_exceptions_have_a_message() -> None:
    """A missing key shows the raw key instead of the reason."""
    source = "\n".join(
        path.read_text(encoding="utf-8") for path in INTEGRATION.glob("*.py")
    )
    used = set(
        re.findall(
            r"translation_domain=DOMAIN,\s+translation_key=\"(\w+)\"",
            source,
        )
    )
    defined = json.loads(STRINGS.read_text(encoding="utf-8"))["exceptions"]

    assert used
    assert used <= set(defined)


def test_sensors_have_a_name_of_their_own() -> None:
    """Two sensors with the same key cannot be told apart in the interface."""
    names = json.loads(STRINGS.read_text(encoding="utf-8"))["entity"]["sensor"]
    keys = [
        entity_spec_for_mapping(mapping).translation_key
        for mapping in GRPC_TCP_MAPPINGS
        if mapping.ha_platform == "sensor"
    ]

    assert len(keys) == len(set(keys))
    assert set(keys) <= set(names)
