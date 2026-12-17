"""The sentry integration."""

from datetime import timedelta

import sentry_sdk
from sentry_sdk.integrations.aiohttp import AioHttpIntegration
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.sqlalchemy import SqlalchemyIntegration
from sentry_sdk.types import DataCollectionUserOptions

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_COMPONENT_LOADED, __version__ as current_version
from homeassistant.core import Event, HomeAssistant, callback, get_release_channel
from homeassistant.helpers import instance_id
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.system_info import async_get_system_info
from homeassistant.setup import SetupPhases, async_pause_setup

from .const import (
    CONF_DSN,
    CONF_ENVIRONMENT,
    CONF_LOGGING_EVENT_LEVEL,
    CONF_LOGGING_LEVEL,
    CONF_LOGS,
    CONF_LOGS_LEVEL,
    CONF_TRACING,
    CONF_TRACING_SAMPLE_RATE,
    DEFAULT_LOGGING_EVENT_LEVEL,
    DEFAULT_LOGGING_LEVEL,
    DEFAULT_LOGS_LEVEL,
    DEFAULT_TRACING_SAMPLE_RATE,
)
from .event_processor import SentryEventProcessor

_PII_TERMS = ["forwarded", "-ip", "remote-", "via", "-user"]

# Collect about what send_default_pii=False collected in SDK 2.x. Local
# variables in stack frames often hold credentials, so they are filtered.
DATA_COLLECTION: DataCollectionUserOptions = {
    "user_info": False,
    "http_bodies": [],
    "graphql": {"document": False, "variables": False},
    "gen_ai": {"inputs": False, "outputs": False},
    "mcp": {"inputs": False, "outputs": False},
    "database_query_data": False,
    "queues": False,
    "http_headers": {"request": {"mode": "denylist", "terms": _PII_TERMS}},
    "cookies": {"mode": "denylist", "terms": _PII_TERMS},
    "url_query_params": {"mode": "denylist", "terms": _PII_TERMS},
    "stack_frame_variables": {"mode": "denylist"},
}

SYSTEM_INFO_UPDATE_INTERVAL = timedelta(hours=1)
CLIENT_CLOSE_TIMEOUT = 2.0


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Migrate an old config entry."""
    if entry.version == 1 and entry.minor_version < 2:
        data = {**entry.data}
        options = {**entry.options}
        if environment := data.pop(CONF_ENVIRONMENT, None):
            options.setdefault(CONF_ENVIRONMENT, environment)
        # The option never filtered anything, as it read a tag the SDK no
        # longer sets
        options.pop("event_handled", None)
        hass.config_entries.async_update_entry(
            entry, data=data, options=options, minor_version=2
        )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Set up Sentry from a config entry."""
    # https://docs.sentry.io/platforms/python/integrations/logging/
    sentry_logging = LoggingIntegration(
        level=entry.options.get(CONF_LOGS_LEVEL, DEFAULT_LOGS_LEVEL)
        if entry.options.get(CONF_LOGS)
        else None,
        event_level=entry.options.get(
            CONF_LOGGING_EVENT_LEVEL, DEFAULT_LOGGING_EVENT_LEVEL
        ),
        breadcrumb_level=entry.options.get(CONF_LOGGING_LEVEL, DEFAULT_LOGGING_LEVEL),
    )

    processor = SentryEventProcessor(
        hass,
        lambda: entry.options,
        channel=get_release_channel(),
        huuid=await instance_id.async_get(hass),
        system_info=await async_get_system_info(hass),
    )
    processor.async_update_integrations()

    tracing = {}
    if entry.options.get(CONF_TRACING):
        tracing = {
            "traces_sample_rate": entry.options.get(
                CONF_TRACING_SAMPLE_RATE, DEFAULT_TRACING_SAMPLE_RATE
            ),
        }

    with async_pause_setup(hass, SetupPhases.WAIT_IMPORT_PACKAGES):
        # sentry_sdk.init imports modules based on the selected integrations
        def _init_sdk() -> None:
            """Initialize the Sentry SDK."""
            sentry_sdk.init(
                dsn=entry.data[CONF_DSN],
                environment=entry.options.get(CONF_ENVIRONMENT),
                integrations=[
                    sentry_logging,
                    AioHttpIntegration(),
                    SqlalchemyIntegration(),
                ],
                release=current_version,
                data_collection=DATA_COLLECTION,
                before_send=processor,
                before_send_log=processor.process_log,
                # Never send Sentry trace headers to third-party services
                trace_propagation_targets=[],
                **tracing,
            )

        await hass.async_add_import_executor_job(_init_sdk)

    async def _async_close_client() -> None:
        await hass.async_add_executor_job(
            sentry_sdk.get_client().close, CLIENT_CLOSE_TIMEOUT
        )

    entry.async_on_unload(_async_close_client)

    @callback
    def _async_component_loaded(event: Event) -> None:
        processor.async_update_integrations()

    entry.async_on_unload(
        hass.bus.async_listen(EVENT_COMPONENT_LOADED, _async_component_loaded)
    )

    async def _async_update_system_info(*_: object) -> None:
        processor.system_info = await async_get_system_info(hass)

    @callback
    def _async_started(_: HomeAssistant) -> None:
        # Platforms set up from YAML fire no component loaded event
        processor.async_update_integrations()
        hass.async_create_task(_async_update_system_info())
        entry.async_on_unload(
            async_track_time_interval(
                hass, _async_update_system_info, SYSTEM_INFO_UPDATE_INTERVAL
            )
        )

    entry.async_on_unload(async_at_started(hass, _async_started))


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Unload a config entry."""
