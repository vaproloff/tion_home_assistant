"""Fixtures of the climate tests."""

import pytest

from homeassistant.const import Platform


@pytest.fixture
def platforms() -> list[Platform]:
    """Set up only the climate entities."""
    return [Platform.CLIMATE]
