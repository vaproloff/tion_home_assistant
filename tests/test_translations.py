"""Tests of the translations."""

from collections.abc import Iterator
import json
from pathlib import Path
import re
from typing import Any

TRANSLATIONS = Path(__file__).parents[1] / "custom_components/tion/translations"
PLACEHOLDER = re.compile(r"\{(\w+)\}")


def _strings(
    tree: dict[str, Any], path: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], str]]:
    """Yield the strings of a translation tree with their key paths."""
    for key, value in tree.items():
        if isinstance(value, dict):
            yield from _strings(value, (*path, key))
        else:
            yield (*path, key), value


def _placeholders(language: str) -> dict[tuple[str, ...], set[str]]:
    """Return the placeholders of each string of a translation by its key path."""
    tree = json.loads((TRANSLATIONS / f"{language}.json").read_text("utf-8"))
    return {path: set(PLACEHOLDER.findall(text)) for path, text in _strings(tree)}


def test_translations_match() -> None:
    """English and Russian have the same keys and the same placeholders per string."""
    english = _placeholders("en")
    russian = _placeholders("ru")

    assert set(english) == set(russian)
    assert english == russian
