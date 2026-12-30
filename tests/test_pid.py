"""Tests for Tion local PID calculation."""

import math

import pytest

from custom_components.tion.pid import PidCoefficients, PidController

PROPORTIONAL = PidCoefficients(kp=0.5, ki=0.0, kd=0.0)
PROPORTIONAL_WITH_BASE = PidCoefficients(kp=0.5, ki=0.0, kd=0.0, base_output=20.0)
INTEGRAL = PidCoefficients(kp=0.0, ki=0.01, kd=0.0)


@pytest.mark.parametrize(
    ("coefficients", "source_co2", "raw_output", "speed"),
    [
        pytest.param(PROPORTIONAL, 900, 50, 3, id="above_target"),
        pytest.param(PROPORTIONAL, 1000, 100, 6, id="clamped_to_full_speed"),
        pytest.param(PROPORTIONAL_WITH_BASE, 800, 20, 1, id="base_at_target"),
        pytest.param(
            PROPORTIONAL_WITH_BASE, 700, -30, 0, id="base_overcome_below_target"
        ),
        pytest.param(PROPORTIONAL, 700, -50, 0, id="off_below_target"),
    ],
)
def test_pid_output(
    coefficients: PidCoefficients, source_co2: int, raw_output: float, speed: int
) -> None:
    """One step maps the CO2 error to a percent output and that to a speed."""
    output = PidController(coefficients).calculate(
        source_co2=source_co2,
        target_co2=800,
        speed_min=0,
        speed_max=6,
        device_max_speed=6,
        now=0,
    )

    assert (output.raw_output, output.speed) == (raw_output, speed)


@pytest.mark.parametrize(
    ("source_co2", "speed_min", "speed_max", "speed"),
    [
        pytest.param(700, 2, 6, 2, id="raised_to_min_speed"),
        pytest.param(1000, 0, 4, 4, id="clamped_to_max_speed"),
    ],
)
def test_pid_speed_limits(
    source_co2: int, speed_min: int, speed_max: int, speed: int
) -> None:
    """The speed stays within the configured limits."""
    output = PidController(PROPORTIONAL).calculate(
        source_co2=source_co2,
        target_co2=800,
        speed_min=speed_min,
        speed_max=speed_max,
        device_max_speed=6,
        now=0,
    )

    assert output.speed == speed


@pytest.mark.parametrize(
    ("coefficients", "source_co2"),
    [
        pytest.param(PROPORTIONAL, 1000, id="full_output"),
        pytest.param(
            PidCoefficients(kp=math.inf, ki=0.0, kd=0.0), 800, id="output_not_a_number"
        ),
    ],
)
def test_pid_without_an_allowed_speed(
    coefficients: PidCoefficients, source_co2: int
) -> None:
    """A top limit of 0 gives speed 0, whatever the output; full_output is a guard.

    The options form accepts an infinite coefficient: at the target its output is
    NaN, which round() cannot turn into a speed.
    """
    output = PidController(coefficients).calculate(
        source_co2=source_co2,
        target_co2=800,
        speed_min=1,
        speed_max=0,
        device_max_speed=6,
        now=0,
    )

    assert output.speed == 0


def test_pid_output_exposes_calculation_terms() -> None:
    """The output carries the terms needed for debug logging."""
    controller = PidController(PidCoefficients(kp=0.5, ki=0.1, kd=2.0, base_output=5.0))

    controller.calculate(
        source_co2=810,
        target_co2=800,
        speed_min=0,
        speed_max=6,
        device_max_speed=6,
        now=0,
    )
    output = controller.calculate(
        source_co2=820,
        target_co2=800,
        speed_min=0,
        speed_max=6,
        device_max_speed=6,
        now=10,
    )

    assert output.p_output == 10.0
    assert output.i_output == 20.0
    assert output.d_output == 2.0
    assert output.raw_output == 37.0


def test_pid_reset_clears_i_output() -> None:
    """Reset clears the accumulated integral output and the last error."""
    controller = PidController(INTEGRAL)

    controller.calculate(
        source_co2=810,
        target_co2=800,
        speed_min=0,
        speed_max=6,
        device_max_speed=6,
        now=0,
    )
    controller.calculate(
        source_co2=810,
        target_co2=800,
        speed_min=0,
        speed_max=6,
        device_max_speed=6,
        now=10,
    )

    assert controller.state.i_output == 1.0

    controller.reset()

    assert controller.state.i_output == 0
    assert controller.state.last_error is None
    assert controller.state.last_time is None


@pytest.mark.parametrize(
    ("source_co2", "target_co2", "speed_max", "raw_output", "speed", "i_output"),
    [
        pytest.param(1800, 800, 4, 100, 4, 100, id="clamped_at_100"),
        pytest.param(0, 1000, 6, 0, 0, 0, id="floored_at_0"),
    ],
)
def test_pid_anti_windup(
    source_co2: int,
    target_co2: int,
    speed_max: int,
    raw_output: float,
    speed: int,
    i_output: float,
) -> None:
    """A lasting error keeps the integral output within 0 and 100 percent."""
    controller = PidController(INTEGRAL)

    controller.calculate(
        source_co2=source_co2,
        target_co2=target_co2,
        speed_min=0,
        speed_max=speed_max,
        device_max_speed=6,
        now=0,
    )
    controller.calculate(
        source_co2=source_co2,
        target_co2=target_co2,
        speed_min=0,
        speed_max=speed_max,
        device_max_speed=6,
        now=20,
    )
    output = controller.calculate(
        source_co2=source_co2,
        target_co2=target_co2,
        speed_min=0,
        speed_max=speed_max,
        device_max_speed=6,
        now=40,
    )

    assert (output.raw_output, output.speed, controller.state.i_output) == (
        raw_output,
        speed,
        i_output,
    )
