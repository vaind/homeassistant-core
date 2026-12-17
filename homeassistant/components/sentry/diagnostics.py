"""Diagnostics support for Sentry."""

from typing import Any

import sentry_sdk

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import SentryConfigEntry
from .const import CONF_DSN

TO_REDACT = {CONF_DSN}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: SentryConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    processor = entry.runtime_data.processor
    client = sentry_sdk.get_client()
    return {
        "entry": {
            "data": async_redact_data(entry.data, TO_REDACT),
            "options": dict(entry.options),
        },
        "sdk": {
            "version": sentry_sdk.VERSION,
            "active": client.is_active(),
            "integrations": sorted(client.integrations),
        },
        "processed": dict(processor.stats),
        "dropped_envelopes": dict(entry.runtime_data.dropped_envelopes),
        **processor.as_diagnostics(),
    }
