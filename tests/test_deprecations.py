"""The integration uses no Home Assistant API that is on its way out."""

from pathlib import Path
import subprocess
import sys

import pytest

from .common import DEPRECATION_REPORT  # noqa: TID251

IMPORT_ALL = """
import importlib
import logging
import pkgutil

logging.basicConfig(format="%(message)s")
package = importlib.import_module("custom_components.tion")
for module in pkgutil.walk_packages(package.__path__, "custom_components.tion."):
    importlib.import_module(module.name)
    print(module.name)
"""


@pytest.mark.parametrize(
    ("message", "reported"),
    [
        pytest.param(
            "The deprecated constant ATTR_HVAC_MODE was used from tion. It will be"
            " removed in HA Core 2028.2.0. Use ClimateServiceArgument.HVAC_MODE"
            " instead, please create a bug report",
            True,
            id="constant",
        ),
        pytest.param(
            "The deprecated function old was called from tion. Use new instead",
            True,
            id="function",
        ),
        pytest.param(
            "The deprecated class Old was instantiated from tion. Use New instead",
            True,
            id="class",
        ),
        pytest.param(
            "The deprecated argument hass was passed to async_foo from tion. Use"
            " async_foo without hass argument instead",
            True,
            id="argument",
        ),
        pytest.param(
            "custom_components.tion.climate::TionClimate provides the deprecated"
            " target_temperature, this will stop working in Home Assistant 2027.11.0",
            True,
            id="entity_member",
        ),
        pytest.param(
            "Detected that custom integration 'tion' passes `via_device` at"
            " custom_components/tion/__init__.py, line 1: x. Please report it",
            True,
            id="usage",
        ),
        pytest.param(
            "The deprecated constant ATTR_HVAC_MODE was used from another. Use x",
            False,
            id="another_integration",
        ),
    ],
)
def test_reports_are_recognized(message: str, reported: bool) -> None:
    """Every wording of HA's reports about this integration counts as one.

    The constant, usage and another_integration cases are each a guard.
    """
    assert (DEPRECATION_REPORT.search(message) is not None) is reported


def test_importing_the_integration_reports_nothing() -> None:
    """Importing every module in a fresh process uses no deprecated API.

    HA reports what a module uses while it is being imported, and the test run has
    imported them all before the first test starts.
    """
    result = subprocess.run(
        [sys.executable, "-c", IMPORT_ALL],
        capture_output=True,
        check=True,
        cwd=Path(__file__).parents[1],
        text=True,
    )

    assert "custom_components.tion.climate" in result.stdout.splitlines()
    reports = [
        line for line in result.stderr.splitlines() if DEPRECATION_REPORT.search(line)
    ]
    assert not reports
