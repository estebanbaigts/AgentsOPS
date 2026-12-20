"""Reuses the owner and member fixtures of tests/tenants; runs get a fake broker producer."""

import asyncio

import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncConnection

from tests.runtime.runs import BROKER, FakeProducer
from tests.tenants.conftest import add_member, owner  # noqa: F401


@pytest.fixture
async def producer(app: FastAPI, admin: AsyncConnection) -> FakeProducer:
    """A broker URL in the settings and a recording producer on app.state."""
    fake = FakeProducer(asyncio.get_running_loop())
    app.state.settings = app.state.settings.model_copy(
        update={"celery_broker_url": SecretStr(BROKER)}
    )
    app.state.run_producer = fake
    return fake
