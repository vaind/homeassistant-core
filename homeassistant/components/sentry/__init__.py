"""The sentry integration."""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
import logging
from typing import Any

import sentry_sdk
from sentry_sdk.integrations.aiohttp import AioHttpIntegration
from sentry_sdk.integrations.logging import EventHandler, LoggingIntegration
from sentry_sdk.integrations.sqlalchemy import SqlalchemyIntegration
from sentry_sdk.types import Breadcrumb, BreadcrumbHint, DataCollectionUserOptions

from homeassistant.components.labs import async_is_preview_feature_enabled
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EVENT_COMPONENT_LOADED,
    EVENT_LABS_UPDATED,
    __version__ as current_version,
)
from homeassistant.core import Event, HomeAssistant, callback, get_release_channel
from homeassistant.generated.labs import LABS_PREVIEW_FEATURES
from homeassistant.helpers import instance_id, issue_registry as ir, llm
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.system_info import async_get_system_info
from homeassistant.setup import SetupPhases, async_get_setup_timings, async_pause_setup

from .ai_tracing import SentryLLMInstrumentation
from .const import (
    CONF_AI_DATA,
    CONF_DSN,
    CONF_ENVIRONMENT,
    CONF_EVENT_MISUSE,
    CONF_LOGGING_EVENT_LEVEL,
    CONF_LOGGING_LEVEL,
    CONF_LOGS,
    CONF_LOGS_LEVEL,
    CONF_SETUP_METRICS,
    CONF_TRACING,
    CONF_TRACING_SAMPLE_RATE,
    DEFAULT_LOGGING_EVENT_LEVEL,
    DEFAULT_LOGGING_LEVEL,
    DEFAULT_LOGS_LEVEL,
    DEFAULT_TRACING_SAMPLE_RATE,
    DOMAIN,
    ISSUE_DSN_REJECTED,
    MISUSE_LOGGERS,
    SETUP_DURATION_METRIC,
)
from .event_processor import SentryEventProcessor
from .transport import make_transport_class

type SentryConfigEntry = ConfigEntry[SentryData]


@dataclass(slots=True)
class SentryData:
    """Runtime data of the Sentry integration."""

    processor: SentryEventProcessor
    dropped_envelopes: Counter[str]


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


def _data_collection(options: Mapping[str, Any]) -> DataCollectionUserOptions:
    """Return what the SDK collects, with AI data only when the user opts in."""
    if not options.get(CONF_AI_DATA):
        return DATA_COLLECTION
    return {
        **DATA_COLLECTION,
        "gen_ai": {"inputs": True, "outputs": True},
        "mcp": {"inputs": True, "outputs": True},
    }


SYSTEM_INFO_UPDATE_INTERVAL = timedelta(hours=1)
CLIENT_CLOSE_TIMEOUT = 2.0


async def async_migrate_entry(hass: HomeAssistant, entry: SentryConfigEntry) -> None:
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


async def async_setup_entry(hass: HomeAssistant, entry: SentryConfigEntry) -> None:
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

    # A reload, like after reconfiguring the DSN, checks the DSN again
    ir.async_delete_issue(hass, DOMAIN, ISSUE_DSN_REJECTED)

    def _on_rejected() -> None:
        hass.loop.call_soon_threadsafe(_async_create_dsn_rejected_issue, hass)

    transport, dropped_envelopes = make_transport_class(_on_rejected)
    entry.runtime_data = SentryData(processor, dropped_envelopes)

    sdk_options: dict[str, Any]
    if entry.options.get(CONF_TRACING):
        sdk_options = {
            "traces_sample_rate": entry.options.get(
                CONF_TRACING_SAMPLE_RATE, DEFAULT_TRACING_SAMPLE_RATE
            ),
        }
    else:
        # The SDK sets up an integration once per process, so the SQLAlchemy
        # integration stays set up and tracing can be turned on without a
        # restart. Without tracing it only adds a breadcrumb for every
        # recorder query, which pushes the useful breadcrumbs out of events.
        sdk_options = {"before_breadcrumb": _drop_query_breadcrumb}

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
                transport=transport,
                in_app_include=["homeassistant", "custom_components"],
                data_collection=_data_collection(entry.options),
                before_send=processor,
                before_send_log=processor.process_log,
                # Never send Sentry trace headers to third-party services
                trace_propagation_targets=[],
                **sdk_options,
            )

        await hass.async_add_import_executor_job(_init_sdk)

    async def _async_close_client() -> None:
        await hass.async_add_executor_job(
            sentry_sdk.get_client().close, CLIENT_CLOSE_TIMEOUT
        )

    entry.async_on_unload(_async_close_client)

    if entry.options.get(CONF_TRACING):
        entry.async_on_unload(
            llm.async_register_instrumentation(hass, SentryLLMInstrumentation())
        )

    event_level = entry.options.get(
        CONF_LOGGING_EVENT_LEVEL, DEFAULT_LOGGING_EVENT_LEVEL
    )
    if entry.options.get(CONF_EVENT_MISUSE) and event_level > logging.WARNING:
        _async_capture_misuse_reports(entry)

    @callback
    def _async_component_loaded(event: Event) -> None:
        processor.async_update_integrations()

    entry.async_on_unload(
        hass.bus.async_listen(EVENT_COMPONENT_LOADED, _async_component_loaded)
    )

    async def _async_update_system_info(*_: object) -> None:
        processor.system_info = await async_get_system_info(hass)

    @callback
    def _async_update_preview_features(*_: object) -> None:
        processor.preview_features = frozenset(
            (domain, feature)
            for domain, features in LABS_PREVIEW_FEATURES.items()
            for feature in features
            if async_is_preview_feature_enabled(hass, domain, feature)
        )

    entry.async_on_unload(
        hass.bus.async_listen(EVENT_LABS_UPDATED, _async_update_preview_features)
    )

    # Setup times are only recorded while Home Assistant starts, report them
    # once for that start and not again when the entry is reloaded
    report_setup_times = not hass.is_running and entry.options.get(
        CONF_SETUP_METRICS, False
    )

    @callback
    def _async_started(_: HomeAssistant) -> None:
        # Platforms set up from YAML fire no component loaded event
        processor.async_update_integrations()
        _async_update_preview_features()
        if report_setup_times:
            _async_report_setup_times(hass, processor)
        hass.async_create_task(_async_update_system_info())
        entry.async_on_unload(
            async_track_time_interval(
                hass, _async_update_system_info, SYSTEM_INFO_UPDATE_INTERVAL
            )
        )

    entry.async_on_unload(async_at_started(hass, _async_started))


async def async_unload_entry(hass: HomeAssistant, entry: SentryConfigEntry) -> None:
    """Unload a config entry."""


@callback
def _async_capture_misuse_reports(entry: SentryConfigEntry) -> None:
    """Send warnings about integrations misusing Home Assistant as events."""
    handler = EventHandler(level=logging.WARNING)
    loggers = [logging.getLogger(name) for name in MISUSE_LOGGERS]
    for logger in loggers:
        logger.addHandler(handler)

    @callback
    def _async_remove_handler() -> None:
        for logger in loggers:
            logger.removeHandler(handler)

    entry.async_on_unload(_async_remove_handler)


def _drop_query_breadcrumb(
    crumb: Breadcrumb, hint: BreadcrumbHint
) -> Breadcrumb | None:
    """Drop the breadcrumbs of database queries."""
    return None if crumb.get("category") == "query" else crumb


@callback
def _async_report_setup_times(
    hass: HomeAssistant, processor: SentryEventProcessor
) -> None:
    """Send the time each integration took to set up as Sentry metrics."""
    for domain, seconds in async_get_setup_timings(hass).items():
        if (attributes := processor.integration_attributes(domain)) is not None:
            sentry_sdk.metrics.distribution(
                SETUP_DURATION_METRIC, seconds, unit="second", attributes=attributes
            )


@callback
def _async_create_dsn_rejected_issue(hass: HomeAssistant) -> None:
    """Tell the user Sentry rejects the configured DSN."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_DSN_REJECTED,
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_DSN_REJECTED,
    )
