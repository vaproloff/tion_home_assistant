"""Shared fixtures for the api tests."""

import asyncio
from collections.abc import Coroutine
from typing import Any
from uuid import UUID

import pytest

from custom_components.tion.api.auth import TionAuth
from custom_components.tion.api.nats import TaskFactory, default_task_factory
from custom_components.tion.api.profiles import DeviceProfile, decode_profiles

from .fakes import DEVICE_KEY, PROFILES, TOKENS, FakeTransport, TaskRecorder  # noqa: TID251


def _eager_task(coro: Coroutine[Any, Any, None], name: str) -> asyncio.Task[None]:
    """Start a task eagerly, as Home Assistant's background tasks do."""
    loop = asyncio.get_running_loop()
    return asyncio.Task(coro, loop=loop, name=name, eager_start=True)


_TASK_FACTORIES: dict[str, TaskFactory | None] = {"lazy": None, "eager": _eager_task}


@pytest.fixture(params=list(_TASK_FACTORIES))
def create_task(request: pytest.FixtureRequest) -> TaskFactory | None:
    """Run with the default task factory and with an eager one."""
    return _TASK_FACTORIES[request.param]


@pytest.fixture
def task_recorder(create_task: TaskFactory | None) -> TaskRecorder:
    """Record the tasks of the default or the eager task factory."""
    return TaskRecorder(create_task or default_task_factory)


@pytest.fixture
def transport() -> FakeTransport:
    """The fake gRPC transport the cloud and its session share."""
    return FakeTransport()


@pytest.fixture
def auth(transport: FakeTransport) -> TionAuth:
    """A real session on the fake transport, with tokens fresh at SERVER_TIME."""
    return TionAuth(transport, DEVICE_KEY, TOKENS)


@pytest.fixture(scope="module")
def profiles() -> dict[UUID, DeviceProfile]:
    """The recorded profile catalog."""
    return decode_profiles(PROFILES)
