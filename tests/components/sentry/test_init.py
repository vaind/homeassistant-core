"""Tests for Sentry integration."""

from collections.abc import Generator
import logging
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.components.sentry import DATA_COLLECTION, _drop_query_breadcrumb
from homeassistant.components.sentry.ai_tracing import SentryLLMInstrumentation
from homeassistant.components.sentry.const import (
    CONF_AI_DATA,
    CONF_DSN,
    CONF_ENVIRONMENT,
    CONF_EVENT_MISUSE,
    CONF_LOGGING_EVENT_LEVEL,
    CONF_LOGS,
    CONF_LOGS_LEVEL,
    CONF_SETUP_METRICS,
    CONF_TRACING,
    CONF_TRACING_SAMPLE_RATE,
    DOMAIN,
    ISSUE_DSN_REJECTED,
    MISUSE_LOGGERS,
    SETUP_DURATION_METRIC,
)
from homeassistant.components.sentry.event_processor import SentryEventProcessor
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    EVENT_LABS_UPDATED,
    __version__ as current_version,
)
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import issue_registry as ir, llm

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
        "transport": call_args["transport"],
        "in_app_include": ["homeassistant", "custom_components"],
        "trace_propagation_targets": [],
        "before_breadcrumb": _drop_query_breadcrumb,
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

    call_args = sentry_mock.init.call_args[1]
    assert call_args["traces_sample_rate"] == 0.5
    assert "before_breadcrumb" not in call_args
    assert len(call_args["integrations"]) == 3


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


async def _setup(hass: HomeAssistant, options: dict[str, Any]) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_DSN: DSN}, options=options, minor_version=2
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.mark.usefixtures("sentry_mock")
async def test_misuse_reports(hass: HomeAssistant) -> None:
    """Test warnings about misusing integrations are sent as events."""
    with patch("homeassistant.components.sentry.EventHandler") as handler_mock:
        entry = await _setup(hass, {CONF_EVENT_MISUSE: True})

    handler_mock.assert_called_once_with(level=logging.WARNING)
    handler = handler_mock.return_value
    for name in MISUSE_LOGGERS:
        assert handler in logging.getLogger(name).handlers

    assert await hass.config_entries.async_unload(entry.entry_id)

    for name in MISUSE_LOGGERS:
        assert handler not in logging.getLogger(name).handlers


@pytest.mark.usefixtures("sentry_mock")
@pytest.mark.parametrize(
    "options",
    [
        pytest.param({}, id="disabled"),
        pytest.param(
            {CONF_EVENT_MISUSE: True, CONF_LOGGING_EVENT_LEVEL: logging.WARNING},
            id="already_events",
        ),
    ],
)
async def test_no_misuse_reports(hass: HomeAssistant, options: dict[str, Any]) -> None:
    """Test misuse warnings get no extra handler when not needed."""
    with patch("homeassistant.components.sentry.EventHandler") as handler_mock:
        await _setup(hass, options)

    handler_mock.assert_not_called()


async def test_preview_features(hass: HomeAssistant, sentry_mock: MagicMock) -> None:
    """Test enabled Labs preview features are tracked."""
    enabled = {("frontend", "winter_mode")}
    hass.set_state(CoreState.not_running)

    with (
        patch(
            "homeassistant.components.sentry.LABS_PREVIEW_FEATURES",
            {"frontend": {"winter_mode": {}}, "camera": {"two_way_audio": {}}},
        ),
        patch(
            "homeassistant.components.sentry.async_is_preview_feature_enabled",
            side_effect=lambda hass, domain, feature: (domain, feature) in enabled,
        ),
    ):
        await _setup(hass, {})
        processor: SentryEventProcessor = sentry_mock.init.call_args[1]["before_send"]
        assert processor.preview_features == frozenset()

        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()
        assert processor.preview_features == {("frontend", "winter_mode")}

        enabled.add(("camera", "two_way_audio"))
        hass.bus.async_fire(EVENT_LABS_UPDATED)
        await hass.async_block_till_done()
        assert processor.preview_features == {
            ("frontend", "winter_mode"),
            ("camera", "two_way_audio"),
        }


async def test_dsn_rejected_issue(
    hass: HomeAssistant, sentry_mock: MagicMock, issue_registry: ir.IssueRegistry
) -> None:
    """Test a repair issue is raised when Sentry rejects the DSN."""
    entry = await _setup(hass, {})
    transport = sentry_mock.init.call_args[1]["transport"]

    await hass.async_add_executor_job(
        transport.on_dropped_event, MagicMock(), "status_401"
    )
    await hass.async_add_executor_job(
        transport.on_dropped_event, MagicMock(), "status_401"
    )
    await hass.async_add_executor_job(
        transport.on_dropped_event, MagicMock(), "status_429"
    )
    await hass.async_block_till_done()

    issue = issue_registry.async_get_issue(DOMAIN, ISSUE_DSN_REJECTED)
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.ERROR
    assert dict(entry.runtime_data.dropped_envelopes) == {
        "status_401": 2,
        "status_429": 1,
    }

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert issue_registry.async_get_issue(DOMAIN, ISSUE_DSN_REJECTED) is None


@pytest.mark.parametrize(
    ("options", "state", "expected_metrics"),
    [
        pytest.param(
            {CONF_SETUP_METRICS: True}, CoreState.not_running, 2, id="at_startup"
        ),
        pytest.param({}, CoreState.not_running, 0, id="option_off"),
        pytest.param(
            {CONF_SETUP_METRICS: True}, CoreState.running, 0, id="after_startup"
        ),
    ],
)
async def test_setup_metrics(
    hass: HomeAssistant,
    sentry_mock: MagicMock,
    options: dict[str, Any],
    state: CoreState,
    expected_metrics: int,
) -> None:
    """Test integration setup times are sent as metrics once at startup."""
    hass.set_state(state)
    with patch(
        "homeassistant.components.sentry.async_get_setup_timings",
        return_value={"light": 0.25, "auth": 0.5, "hue": 1.5},
    ):
        entry = await _setup(hass, options)
        hass.set_state(CoreState.running)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()

        # Setup times are not reported again on reload
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    distribution = sentry_mock.metrics.distribution
    assert distribution.call_count == expected_metrics
    if expected_metrics:
        reported = {
            call.kwargs["attributes"]["integration"]: call.args
            for call in distribution.call_args_list
        }
        # "auth" is never reported, as its name makes Sentry scrub the data
        assert reported == {
            "light": (SETUP_DURATION_METRIC, 0.25),
            "hue": (SETUP_DURATION_METRIC, 1.5),
        }
        assert distribution.call_args.kwargs["unit"] == "second"


def test_drop_query_breadcrumb() -> None:
    """Test only database query breadcrumbs are dropped."""
    assert (
        _drop_query_breadcrumb({"category": "query", "message": "SELECT 1"}, {}) is None
    )
    crumb = {"category": "httplib", "message": "GET"}
    assert _drop_query_breadcrumb(crumb, {}) is crumb


@pytest.mark.parametrize(
    ("options", "registered"),
    [
        pytest.param({CONF_TRACING: True}, True, id="tracing"),
        pytest.param({}, False, id="no_tracing"),
    ],
)
async def test_ai_tracing(
    hass: HomeAssistant,
    sentry_mock: MagicMock,
    options: dict[str, Any],
    registered: bool,
) -> None:
    """Test AI agents are traced only with tracing on, until unload."""
    entry = await _setup(hass, options)

    assert (
        any(
            isinstance(instrumentation, SentryLLMInstrumentation)
            for instrumentation in hass.data.get(llm.DATA_INSTRUMENTATIONS, [])
        )
        is registered
    )
    assert sentry_mock.init.call_args[1]["data_collection"] is DATA_COLLECTION

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not hass.data.get(llm.DATA_INSTRUMENTATIONS)


async def test_ai_data(hass: HomeAssistant, sentry_mock: MagicMock) -> None:
    """Test the SDK collects AI data when the user opts in."""
    await _setup(hass, {CONF_AI_DATA: True})

    data_collection = sentry_mock.init.call_args[1]["data_collection"]
    assert data_collection["gen_ai"] == {"inputs": True, "outputs": True}
