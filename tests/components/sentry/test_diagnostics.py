"""Tests for the Sentry diagnostics."""

from unittest.mock import MagicMock, patch

from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant.typing import ClientSessionGenerator
from syrupy.assertion import SnapshotAssertion

from homeassistant.components.sentry.const import CONF_DSN, DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component


async def test_diagnostics(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    snapshot: SnapshotAssertion,
) -> None:
    """Test diagnostics redact the DSN and report what was processed."""
    assert await async_setup_component(hass, "diagnostics", {})
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_DSN: "http://public@example.com/1"},
        options={"environment": "test"},
        minor_version=2,
        entry_id="sentry",
    )
    entry.add_to_hass(hass)

    with (
        patch("homeassistant.components.sentry.AioHttpIntegration"),
        patch("homeassistant.components.sentry.SqlalchemyIntegration"),
        patch("homeassistant.components.sentry.LoggingIntegration"),
        patch("homeassistant.components.sentry.sentry_sdk"),
        patch("homeassistant.components.sentry.diagnostics.sentry_sdk") as sdk_mock,
    ):
        sdk_mock.VERSION = "3.1.0"
        sdk_mock.get_client.return_value = MagicMock(
            is_active=MagicMock(return_value=True),
            integrations={"logging": None, "aiohttp": None},
        )
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        entry.runtime_data.dropped_envelopes["status_429"] += 1

        assert (
            await get_diagnostics_for_config_entry(hass, hass_client, entry) == snapshot
        )
