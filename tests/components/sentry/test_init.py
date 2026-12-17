"""Tests for Sentry integration."""

from collections.abc import Generator
import logging
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.components.sentry import DATA_COLLECTION
from homeassistant.components.sentry.const import (
    CONF_DSN,
    CONF_ENVIRONMENT,
    CONF_LOGS,
    CONF_LOGS_LEVEL,
    CONF_TRACING,
    CONF_TRACING_SAMPLE_RATE,
    DOMAIN,
)
from homeassistant.components.sentry.event_processor import SentryEventProcessor
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import __version__ as current_version
from homeassistant.core import HomeAssistant

DSN = "http://public@example.com/1"


@pytest.fixture(name="sentry_mock")
def sentry_mock_fixture() -> Generator[MagicMock]:
    """Mock the Sentry SDK."""
    with (
        patch("homeassistant.components.sentry.AioHttpIntegration"),
        patch("homeassistant.components.sentry.SqlalchemyIntegration"),
        patch("homeassistant.components.sentry.LoggingIntegration"),
        patch("homeassistant.components.sentry.sentry_sdk") as sentry_mock,
    ):
        yield sentry_mock


async def test_setup_entry(hass: HomeAssistant) -> None:
    """Test integration setup from entry."""
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_DSN: DSN}, options={CONF_ENVIRONMENT: "production"}
    )
    entry.add_to_hass(hass)

    with (
        patch(
            "homeassistant.components.sentry.AioHttpIntegration"
        ) as sentry_aiohttp_mock,
        patch(
            "homeassistant.components.sentry.SqlalchemyIntegration"
        ) as sentry_sqlalchemy_mock,
        patch(
            "homeassistant.components.sentry.LoggingIntegration"
        ) as sentry_logging_mock,
        patch("homeassistant.components.sentry.sentry_sdk") as sentry_mock,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    sentry_logging_mock.assert_called_once_with(
        level=None, event_level=logging.ERROR, breadcrumb_level=logging.WARNING
    )
    assert sentry_aiohttp_mock.call_count == 1
    assert sentry_sqlalchemy_mock.call_count == 1
    assert sentry_mock.init.call_count == 1

    call_args = sentry_mock.init.call_args[1]
    assert call_args == {
        "dsn": DSN,
        "environment": "production",
        "integrations": [
            sentry_logging_mock.return_value,
            sentry_aiohttp_mock.return_value,
            sentry_sqlalchemy_mock.return_value,
        ],
        "release": current_version,
        "data_collection": DATA_COLLECTION,
        "before_send": call_args["before_send"],
        "before_send_log": call_args["before_send"].process_log,
        "trace_propagation_targets": [],
    }
    assert isinstance(call_args["before_send"], SentryEventProcessor)


async def test_setup_entry_with_tracing(
    hass: HomeAssistant, sentry_mock: MagicMock
) -> None:
    """Test integration setup from entry with tracing enabled."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_DSN: DSN},
        options={CONF_TRACING: True, CONF_TRACING_SAMPLE_RATE: 0.5},
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert sentry_mock.init.call_args[1]["traces_sample_rate"] == 0.5


@pytest.mark.parametrize(
    ("data", "options", "expected_options"),
    [
        pytest.param(
            {CONF_DSN: DSN, CONF_ENVIRONMENT: "production"},
            {},
            {CONF_ENVIRONMENT: "production"},
            id="environment_in_data",
        ),
        pytest.param(
            {CONF_DSN: DSN, CONF_ENVIRONMENT: ""},
            {"event_handled": False},
            {},
            id="handled_events_option",
        ),
    ],
)
async def test_migrate_entry(
    hass: HomeAssistant,
    sentry_mock: MagicMock,
    data: dict[str, Any],
    options: dict[str, Any],
    expected_options: dict[str, Any],
) -> None:
    """Test migration of config entry version 1.1."""
    entry = MockConfigEntry(domain=DOMAIN, data=data, options=options)
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.minor_version == 2
    assert entry.data == {CONF_DSN: DSN}
    assert entry.options == expected_options


async def test_migrate_future_version(
    hass: HomeAssistant, sentry_mock: MagicMock
) -> None:
    """Test a config entry from a future version is not set up."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_DSN: DSN}, version=2)
    entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.MIGRATION_ERROR
    sentry_mock.init.assert_not_called()


async def test_unload_entry(hass: HomeAssistant, sentry_mock: MagicMock) -> None:
    """Test unloading flushes and closes the Sentry client."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_DSN: DSN}, minor_version=2)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.NOT_LOADED
    sentry_mock.get_client.return_value.close.assert_called_once_with(2.0)


async def test_component_loaded_updates_integrations(
    hass: HomeAssistant, sentry_mock: MagicMock
) -> None:
    """Test integrations loaded after setup are added to events."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_DSN: DSN}, minor_version=2)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    processor: SentryEventProcessor = sentry_mock.init.call_args[1]["before_send"]

    with patch.object(processor, "async_update_integrations") as update_mock:
        hass.bus.async_fire("component_loaded", {"component": "puppies"})
        await hass.async_block_till_done()

    update_mock.assert_called_once_with()


async def test_setup_entry_with_logs(hass: HomeAssistant) -> None:
    """Test Sentry Logs are captured from the configured level."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_DSN: DSN},
        options={CONF_LOGS: True, CONF_LOGS_LEVEL: logging.INFO},
        minor_version=2,
    )
    entry.add_to_hass(hass)

    with (
        patch("homeassistant.components.sentry.AioHttpIntegration"),
        patch("homeassistant.components.sentry.SqlalchemyIntegration"),
        patch(
            "homeassistant.components.sentry.LoggingIntegration"
        ) as sentry_logging_mock,
        patch("homeassistant.components.sentry.sentry_sdk"),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    sentry_logging_mock.assert_called_once_with(
        level=logging.INFO, event_level=logging.ERROR, breadcrumb_level=logging.WARNING
    )
