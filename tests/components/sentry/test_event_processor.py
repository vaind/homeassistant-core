"""Tests for the Sentry event processor."""

from collections.abc import Callable
import os
import sys
from types import TracebackType
from typing import Any
from unittest.mock import Mock, patch

import pytest
from pytest_homeassistant.common import MockModule, mock_integration
from sentry_sdk.types import Log
from sentry_sdk.utils import event_from_exception
from syrupy.assertion import SnapshotAssertion
from syrupy.filters import props

from homeassistant import components as ha_components
from homeassistant.components.sentry.const import (
    CONF_CUSTOM_INTEGRATION_RELEASE,
    CONF_EVENT_CUSTOM_COMPONENTS,
    CONF_EVENT_THIRD_PARTY_PACKAGES,
)
from homeassistant.components.sentry.event_processor import SentryEventProcessor
from homeassistant.config_entries import current_entry
from homeassistant.const import __version__ as current_version
from homeassistant.core import HomeAssistant
from homeassistant.helpers import frame
from homeassistant.helpers.trace import trace_id_cv
from homeassistant.setup import current_setup_group

type ExcInfo = tuple[type[BaseException], BaseException, TracebackType]

BASE_TAGS = {
    "channel": "test",
    "installation_type": "pytest",
    "uuid": "12345",
    "ha_version": current_version,
}


def _core_file(module: str) -> str:
    return os.path.join(ha_components.__path__[0], *module.split(".")) + ".py"


def _exc_info(*filenames: str) -> ExcInfo:
    """Raise an exception through functions defined in the given files.

    The first file is the outermost frame, the last one raises.
    """
    namespace: dict[str, Any] = {}
    calls = [f"call_{index + 1}()" for index in range(len(filenames) - 1)]
    calls.append("raise ValueError('boom')")
    for index, (filename, body) in enumerate(zip(filenames, calls, strict=True)):
        code = compile(f"def call_{index}():\n    {body}\n", filename, "exec")
        exec(code, namespace)  # noqa: S102
    try:
        namespace["call_0"]()
    except ValueError:
        exc_info = sys.exc_info()
    return exc_info  # type: ignore[return-value]


def _logged_exception(
    logger: str, exc_info: ExcInfo
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Create the event and hint the SDK creates for a logged exception."""
    event, hint = event_from_exception(
        exc_info, mechanism={"type": "logging", "handled": True}
    )
    event["logger"] = logger
    return event, hint


@pytest.fixture(name="options")
def options_fixture() -> dict[str, Any]:
    """Return the options of the processor, which tests can change."""
    return {CONF_EVENT_CUSTOM_COMPONENTS: True}


@pytest.fixture(name="processor")
def processor_fixture(
    hass: HomeAssistant, options: dict[str, Any]
) -> SentryEventProcessor:
    """Return a processor with core and custom integrations loaded."""
    integrations = [
        (MockModule("hue", partial_manifest={"loggers": ["aiohue"]}), True),
        (MockModule("recorder"), True),
        (MockModule("auth"), True),
        (
            MockModule(
                "ironing_robot",
                partial_manifest={
                    "version": "1.2.3",
                    "codeowners": ["@robot"],
                    "issue_tracker": "https://example.com/issues",
                    "loggers": ["pyironing"],
                },
            ),
            False,
        ),
    ]
    for module, built_in in integrations:
        mock_integration(hass, module, built_in=built_in)
        hass.config.components.add(module.DOMAIN)
    hass.config.components.add("hue.light")
    # Not loaded yet, so it has no metadata
    hass.config.components.add("loading")

    processor = SentryEventProcessor(
        hass,
        lambda: options,
        channel="test",
        huuid="12345",
        system_info={"installation_type": "pytest"},
    )
    processor.async_update_integrations()
    return processor


@pytest.fixture(name="custom_path")
def custom_path_fixture(hass: HomeAssistant) -> str:
    """Return the custom integrations folder."""
    return hass.config.path("custom_components")


def test_enriched_custom_integration_event(
    processor: SentryEventProcessor, custom_path: str, snapshot: SnapshotAssertion
) -> None:
    """Test a custom integration's event gets its own release and context."""
    event, hint = _logged_exception(
        "custom_components.ironing_robot.switch",
        _exc_info(os.path.join(custom_path, "ironing_robot", "switch.py")),
    )

    result = processor(event, hint)

    assert result is not None
    assert result["release"] == "ironing_robot@1.2.3"
    assert result["tags"]["ha_version"] == current_version
    assert result["tags"] == snapshot(name="tags", exclude=props("ha_version"))
    assert result["contexts"]["Integration"] == snapshot(name="integration")
    assert result["contexts"]["Home Assistant"] == snapshot(
        name="home_assistant", exclude=props("version")
    )
    assert result["contexts"]["Home Assistant"]["version"] == current_version
    assert result["user"] == {"id": "12345"}


@pytest.mark.parametrize(
    ("logger", "files", "tags", "release"),
    [
        pytest.param(
            "homeassistant.components.hue.light",
            [],
            {"integration": "hue", "platform": "light", "custom_component": "no"},
            None,
            id="core_logger_platform",
        ),
        pytest.param(
            "homeassistant.components.hue.coordinator",
            [],
            {"integration": "hue", "custom_component": "no"},
            None,
            id="core_logger",
        ),
        pytest.param(
            "custom_components.ironing_robot",
            [],
            {
                "integration": "ironing_robot",
                "custom_component": "yes",
                "integration_version": "1.2.3",
            },
            "ironing_robot@1.2.3",
            id="custom_logger",
        ),
        pytest.param(
            "aiohue.v2.controllers",
            [],
            {"integration": "hue", "custom_component": "no"},
            None,
            id="manifest_logger_core",
        ),
        pytest.param(
            "pyironing",
            [],
            {
                "integration": "ironing_robot",
                "custom_component": "yes",
                "integration_version": "1.2.3",
            },
            "ironing_robot@1.2.3",
            id="manifest_logger_custom",
        ),
        pytest.param(
            "homeassistant.helpers.entity",
            ["core:hue/light", "core:recorder/core"],
            {"integration": "recorder", "custom_component": "no"},
            None,
            id="traceback_innermost_core",
        ),
        pytest.param(
            "homeassistant.helpers.entity",
            ["core:hue/light", "custom:ironing_robot/sensor", "core:recorder/core"],
            {
                "integration": "ironing_robot",
                "platform": "sensor",
                "custom_component": "yes",
                "integration_version": "1.2.3",
            },
            "ironing_robot@1.2.3",
            id="traceback_custom_wins",
        ),
        pytest.param(
            "custom_components.ironing_robot",
            ["core:recorder/core"],
            {
                "integration": "ironing_robot",
                "custom_component": "yes",
                "integration_version": "1.2.3",
            },
            "ironing_robot@1.2.3",
            id="custom_logger_wins_over_core_traceback",
        ),
        pytest.param(
            "homeassistant.helpers.network",
            ["other:site-packages/yarl/_url"],
            {"helpers": "network"},
            None,
            id="helper",
        ),
        pytest.param(
            "homeassistant.core",
            ["core:__init__"],
            {},
            None,
            id="integrations_package",
        ),
        pytest.param(
            "custom_components.",
            [],
            {"package": "custom_components"},
            None,
            id="malformed_logger",
        ),
        pytest.param(
            "tuyapi.test",
            [],
            {"package": "tuyapi"},
            None,
            id="third_party",
        ),
    ],
)
def test_attribution(
    processor: SentryEventProcessor,
    options: dict[str, Any],
    custom_path: str,
    logger: str,
    files: list[str],
    tags: dict[str, str],
    release: str | None,
) -> None:
    """Test events are attributed to the responsible integration."""
    options[CONF_EVENT_THIRD_PARTY_PACKAGES] = True
    roots = {
        "core": ha_components.__path__[0],
        "custom": custom_path,
        "other": "/usr/lib/python3",
    }
    filenames = [
        os.path.join(roots[root], *path.split("/")) + ".py"
        for root, _, path in (file.partition(":") for file in files)
    ] or [__file__]

    result = processor(*_logged_exception(logger, _exc_info(*filenames)))

    assert result is not None
    assert result["tags"] == BASE_TAGS | tags
    assert result.get("release") == release


def test_no_custom_release(
    processor: SentryEventProcessor, options: dict[str, Any]
) -> None:
    """Test custom integration events can keep the Home Assistant release."""
    options[CONF_CUSTOM_INTEGRATION_RELEASE] = False

    result = processor({"logger": "custom_components.ironing_robot"}, {})

    assert result is not None
    assert "release" not in result
    assert result["tags"]["integration_version"] == "1.2.3"


@pytest.mark.parametrize(
    ("logger", "options", "sent"),
    [
        pytest.param("adguard", {CONF_EVENT_THIRD_PARTY_PACKAGES: True}, True),
        pytest.param("adguard", {CONF_EVENT_THIRD_PARTY_PACKAGES: False}, False),
        pytest.param("aiohue", {CONF_EVENT_THIRD_PARTY_PACKAGES: False}, True),
        pytest.param(
            "custom_components.ironing_robot.switch",
            {CONF_EVENT_CUSTOM_COMPONENTS: True},
            True,
        ),
        pytest.param(
            "custom_components.ironing_robot.switch",
            {CONF_EVENT_CUSTOM_COMPONENTS: False},
            False,
        ),
        pytest.param(
            "pyironing",
            {
                CONF_EVENT_CUSTOM_COMPONENTS: False,
                CONF_EVENT_THIRD_PARTY_PACKAGES: True,
            },
            False,
        ),
    ],
)
def test_filter_log_events(
    processor: SentryEventProcessor, logger: str, sent: bool
) -> None:
    """Test filtering of events based on configuration options."""
    assert (processor({"logger": logger}, {}) is not None) is sent


def test_handled_events_are_sent(processor: SentryEventProcessor) -> None:
    """Test exceptions caught and logged are sent."""
    event, hint = _logged_exception("homeassistant.components.hue", _exc_info(__file__))

    assert processor(event, hint) is not None


def test_platform_context(processor: SentryEventProcessor) -> None:
    """Test attribution to the entity platform being set up."""
    platform = Mock(platform_name="ironing_robot", domain="switch")

    with patch(
        "homeassistant.components.sentry.event_processor.entity_platform.current_platform"
    ) as current_platform:
        current_platform.get.return_value = platform
        result = processor({}, {})

    assert result is not None
    assert result["tags"] == BASE_TAGS | {
        "integration": "ironing_robot",
        "platform": "switch",
        "custom_component": "yes",
        "integration_version": "1.2.3",
    }
    assert result["release"] == "ironing_robot@1.2.3"


def test_config_entry_context(processor: SentryEventProcessor) -> None:
    """Test attribution to the config entry being set up."""
    token = current_entry.set(Mock(domain="hue"))
    try:
        result = processor({}, {})
    finally:
        current_entry.reset(token)

    assert result is not None
    assert result["tags"]["integration"] == "hue"


def test_setup_context(processor: SentryEventProcessor) -> None:
    """Test attribution to the integration being set up."""
    token = current_setup_group.set(("recorder", None))
    try:
        result = processor({}, {})
    finally:
        current_setup_group.reset(token)

    assert result is not None
    assert result["tags"]["integration"] == "recorder"


def test_automation_trace_context(processor: SentryEventProcessor) -> None:
    """Test events in an automation run reference its trace."""
    token = trace_id_cv.set(("automation.wake_up", "abc123"))
    try:
        result = processor({}, {})
    finally:
        trace_id_cv.reset(token)

    assert result is not None
    assert result["tags"]["trace_item"] == "automation.wake_up"
    assert result["contexts"]["Trace"] == {
        "item": "automation.wake_up",
        "run_id": "abc123",
    }


def test_integrations_refresh(
    hass: HomeAssistant, processor: SentryEventProcessor
) -> None:
    """Test integrations loaded later are picked up."""
    mock_integration(hass, MockModule("puppies"))
    hass.config.components.add("puppies")

    processor.async_update_integrations()
    result = processor({}, {})

    assert result is not None
    assert result["contexts"]["Home Assistant"]["integrations"] == (
        "hue\nironing_robot\npuppies\nrecorder"
    )


def _log(logger: str) -> Log:
    """Create a Sentry log as the SDK's logging integration does."""
    return {
        "severity_text": "warn",
        "severity_number": 13,
        "body": "Something happened",
        "attributes": {"logger.name": logger, "sentry.release": current_version},
        "time_unix_nano": 0,
        "trace_id": None,
        "span_id": None,
    }


@pytest.mark.parametrize(
    ("logger", "attributes"),
    [
        pytest.param(
            "custom_components.ironing_robot.switch",
            {
                "integration": "ironing_robot",
                "platform": "switch",
                "custom_component": "yes",
                "integration_version": "1.2.3",
                "sentry.release": "ironing_robot@1.2.3",
            },
            id="custom",
        ),
        pytest.param(
            "aiohue.v2",
            {"integration": "hue", "custom_component": "no"},
            id="core",
        ),
    ],
)
def test_log_attribution(
    processor: SentryEventProcessor, logger: str, attributes: dict[str, str]
) -> None:
    """Test Sentry logs are attributed like events."""
    result = processor.process_log(_log(logger), {})

    assert result is not None
    assert result["attributes"] == {
        "logger.name": logger,
        "sentry.release": current_version,
        **BASE_TAGS,
        **attributes,
    }


@pytest.mark.parametrize(
    "logger", ["custom_components.ironing_robot", "tuyapi"], ids=["custom", "package"]
)
def test_log_filtering(
    processor: SentryEventProcessor, options: dict[str, Any], logger: str
) -> None:
    """Test Sentry logs are filtered like events."""
    options[CONF_EVENT_CUSTOM_COMPONENTS] = False
    options[CONF_EVENT_THIRD_PARTY_PACKAGES] = False

    assert processor.process_log(_log(logger), {}) is None


def test_log_automation_trace(processor: SentryEventProcessor) -> None:
    """Test logs in an automation run reference its trace."""
    token = trace_id_cv.set(("automation.wake_up", "abc123"))
    try:
        result = processor.process_log(_log("homeassistant.components.hue"), {})
    finally:
        trace_id_cv.reset(token)

    assert result is not None
    assert result["attributes"]["trace_item"] == "automation.wake_up"
    assert result["attributes"]["trace_run_id"] == "abc123"


def _call_from(filename: str, func: Callable[[], Any]) -> Any:
    """Call a function from a frame that appears to be in the given file."""
    namespace: dict[str, Any] = {"func": func}
    exec(compile("def caller():\n    return func()\n", filename, "exec"), namespace)  # noqa: S102
    return namespace["caller"]()


def test_message_attributed_from_stack(
    processor: SentryEventProcessor, custom_path: str
) -> None:
    """Test a message without exception is attributed from the logging stack."""
    result = _call_from(
        os.path.join(custom_path, "ironing_robot", "sensor.py"),
        lambda: processor({"logger": "homeassistant.helpers.entity"}, {}),
    )

    assert result is not None
    assert result["tags"]["integration"] == "ironing_robot"
    assert result["tags"]["platform"] == "sensor"
    assert "fingerprint" not in result


def test_message_stack_skips_sentry(processor: SentryEventProcessor) -> None:
    """Test the Sentry integration's own frames are not used for attribution."""
    result = _call_from(
        os.path.join(ha_components.__path__[0], "sentry", "__init__.py"),
        lambda: processor({"logger": "homeassistant.helpers.entity"}, {}),
    )

    assert result is not None
    assert "integration" not in result["tags"]


def _misuse_event(logger: str, message: str) -> dict[str, Any]:
    return {"logger": logger, "logentry": {"message": message, "formatted": message}}


@pytest.mark.parametrize(
    ("logger", "message", "tags"),
    [
        pytest.param(
            "homeassistant.helpers.frame",
            "Detected that integration 'hue' calls async_publish with qos=None. "
            "Please report it",
            {"integration": "hue", "custom_component": "no"},
            id="frame_core",
        ),
        pytest.param(
            "homeassistant.helpers.frame",
            "Detected that custom integration 'ironing_robot' calls hass.add_job "
            "from a thread at custom_components/ironing_robot/switch.py, line 1",
            {
                "integration": "ironing_robot",
                "custom_component": "yes",
                "integration_version": "1.2.3",
            },
            id="frame_custom",
        ),
        pytest.param(
            "homeassistant.util.loop",
            "Detected blocking call to open with args ('x',) inside the event "
            "loop by integration 'hue' at homeassistant/components/hue/light.py",
            {"integration": "hue", "custom_component": "no"},
            id="loop",
        ),
    ],
)
def test_misuse_attributed_from_message(
    processor: SentryEventProcessor,
    logger: str,
    message: str,
    tags: dict[str, str],
) -> None:
    """Test misuse reports blame the integration the helper named.

    The report is logged from the integration it excluded, which is on the
    stack, like a core integration calling mqtt wrongly.
    """
    result = _call_from(
        _core_file("recorder.core"),
        lambda: processor(_misuse_event(logger, message), {}),
    )
    log = processor.process_log(
        {"body": message, "attributes": {"logger.name": logger}},
        {},  # type: ignore[typeddict-item]
    )

    assert result is not None
    assert {**BASE_TAGS, **tags}.items() <= result["tags"].items()
    # Misuse reports are grouped per integration
    assert result["fingerprint"] == ["{{ default }}", tags["integration"]]
    assert log is not None
    assert log["attributes"]["integration"] == tags["integration"]


def test_misuse_without_integration(processor: SentryEventProcessor) -> None:
    """Test a misuse report naming no integration is not blamed on the stack."""
    result = _call_from(
        _core_file("hue.light"),
        lambda: processor(
            _misuse_event(
                "homeassistant.helpers.frame",
                "Detected code that calls hass.add_job from a thread",
            ),
            {},
        ),
    )

    assert result is not None
    assert "integration" not in result["tags"]
    assert result["tags"]["helpers"] == "frame"
    assert "fingerprint" not in result


def test_preview_features_context(processor: SentryEventProcessor) -> None:
    """Test enabled Labs preview features are sent as feature flags."""
    processor.preview_features = frozenset(
        {("frontend", "winter_mode"), ("camera", "two_way_audio")}
    )

    result = processor({}, {})

    assert result is not None
    assert result["contexts"]["flags"] == {
        "values": [
            {"flag": "labs.camera.two_way_audio", "result": True},
            {"flag": "labs.frontend.winter_mode", "result": True},
        ]
    }


def test_stats_and_diagnostics(
    processor: SentryEventProcessor,
    options: dict[str, Any],
    snapshot: SnapshotAssertion,
) -> None:
    """Test processed events and logs are counted."""
    processor({"logger": "tuyapi"}, {})
    processor({"logger": "homeassistant.components.hue"}, {})
    processor.process_log(_log("tuyapi"), {})
    processor.process_log(_log("homeassistant.components.hue"), {})
    options[CONF_EVENT_CUSTOM_COMPONENTS] = False
    processor({"logger": "custom_components.ironing_robot"}, {})
    processor.preview_features = frozenset({("frontend", "winter_mode")})

    assert processor.stats == {
        "events_sent": 1,
        "events_dropped_third_party_package": 1,
        "events_dropped_custom_integration": 1,
        "logs_sent": 1,
        "logs_dropped_third_party_package": 1,
    }
    assert processor.as_diagnostics() == snapshot


@pytest.mark.parametrize(
    ("domain", "attributes"),
    [
        pytest.param(
            "hue", {"integration": "hue", "custom_component": "no"}, id="core"
        ),
        pytest.param(
            "ironing_robot",
            {
                "integration": "ironing_robot",
                "custom_component": "yes",
                "integration_version": "1.2.3",
                "sentry.release": "ironing_robot@1.2.3",
            },
            id="custom",
        ),
    ],
)
def test_integration_attributes(
    processor: SentryEventProcessor, domain: str, attributes: dict[str, str]
) -> None:
    """Test telemetry about an integration gets its attributes."""
    assert processor.integration_attributes(domain) == {**BASE_TAGS, **attributes}


@pytest.mark.parametrize(
    "domain", ["ironing_robot", "auth"], ids=["custom_filtered", "excluded"]
)
def test_integration_attributes_dropped(
    processor: SentryEventProcessor, options: dict[str, Any], domain: str
) -> None:
    """Test no telemetry is sent about filtered or excluded integrations."""
    options[CONF_EVENT_CUSTOM_COMPONENTS] = False

    assert processor.integration_attributes(domain) is None


def test_platform_only_custom_integration(
    hass: HomeAssistant, processor: SentryEventProcessor, options: dict[str, Any]
) -> None:
    """Test a custom integration only set up as a platform is known as custom."""
    mock_integration(
        hass, MockModule("yaml_lamp", partial_manifest={"version": "0.1"}), False
    )
    hass.config.components.add("yaml_lamp.light")
    processor.async_update_integrations()

    with patch(
        "homeassistant.components.sentry.event_processor.entity_platform.current_platform"
    ) as current_platform:
        current_platform.get.return_value = Mock(
            platform_name="yaml_lamp", domain="light"
        )
        result = processor({}, {})
        options[CONF_EVENT_CUSTOM_COMPONENTS] = False
        dropped = processor({}, {})

    assert result is not None
    assert result["tags"]["custom_component"] == "yes"
    assert result["release"] == "yaml_lamp@0.1"
    assert dropped is None


@pytest.mark.parametrize(
    ("modules", "expected"),
    [
        pytest.param(
            [("zerproc", True), ("kulersky", True)], None, id="shared_built_in"
        ),
        pytest.param([("evil_twin", False)], "bluetooth", id="custom_shadows"),
        pytest.param(
            [("evil_twin", False), ("other_twin", False)],
            "bluetooth",
            id="customs_shadow",
        ),
    ],
)
def test_shared_logger(
    hass: HomeAssistant,
    processor: SentryEventProcessor,
    options: dict[str, Any],
    modules: list[tuple[str, bool]],
    expected: str | None,
) -> None:
    """Test libraries declared by several integrations are attributed safely."""
    options[CONF_EVENT_THIRD_PARTY_PACKAGES] = True
    for domain, built_in in (("bluetooth", True), *modules):
        mock_integration(
            hass,
            MockModule(
                domain, partial_manifest={"version": "1.0", "loggers": ["bleak"]}
            ),
            built_in,
        )
        hass.config.components.add(domain)
    if expected is None:
        hass.config.components.remove("bluetooth")
    processor.async_update_integrations()

    result = processor({"logger": "bleak.backends"}, {})

    assert result is not None
    assert result["tags"].get("integration") == expected


def test_failed_custom_integration(
    hass: HomeAssistant, processor: SentryEventProcessor, options: dict[str, Any]
) -> None:
    """Test a custom integration that failed to set up is known as custom."""
    # Loaded by the loader, but never added to the components
    mock_integration(
        hass, MockModule("broken_lamp", partial_manifest={"version": "0.2"}), False
    )

    token = current_setup_group.set(("broken_lamp", None))
    try:
        result = processor({}, {})
        options[CONF_EVENT_CUSTOM_COMPONENTS] = False
        dropped = processor({}, {})
    finally:
        current_setup_group.reset(token)

    assert result is not None
    assert result["tags"]["custom_component"] == "yes"
    assert result["tags"]["integration_version"] == "0.2"
    assert result["release"] == "broken_lamp@0.2"
    assert dropped is None


@pytest.mark.parametrize("domain", ["auth", "not_loaded"])
def test_no_integration_metadata(processor: SentryEventProcessor, domain: str) -> None:
    """Test excluded and unknown integrations get no metadata."""
    token = current_setup_group.set((domain, None))
    try:
        result = processor({}, {})
    finally:
        current_setup_group.reset(token)

    assert result is not None
    assert result["tags"]["integration"] == domain
    assert result["tags"]["custom_component"] == "no"
    assert "Integration" not in result["contexts"]


@pytest.mark.parametrize(
    ("logger", "integration"),
    [
        pytest.param("homeassistant.components.automation", "automation", id="core"),
        pytest.param("homeassistant.helpers.template", "hue", id="helper"),
    ],
)
def test_message_not_blamed_on_callers(
    processor: SentryEventProcessor,
    options: dict[str, Any],
    custom_path: str,
    logger: str,
    integration: str,
) -> None:
    """Test a message is not blamed on a custom integration higher up the stack.

    Like a core listener logging an error while a custom sensor sets a state.
    """
    options[CONF_EVENT_CUSTOM_COMPONENTS] = False

    result = _call_from(
        os.path.join(custom_path, "ironing_robot", "sensor.py"),
        lambda: _call_from(
            _core_file("hue.light"), lambda: processor({"logger": logger}, {})
        ),
    )

    assert result is not None
    assert result["tags"]["integration"] == integration
    assert result["tags"]["custom_component"] == "no"


async def test_wrong_thread_report(
    hass: HomeAssistant,
    processor: SentryEventProcessor,
    custom_path: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test a wrong thread report, logged from the event loop, is attributed."""
    integration_frame = frame.IntegrationFrame(
        custom_integration=True,
        integration="ironing_robot",
        module="custom_components.ironing_robot.switch",
        relative_filename="custom_components/ironing_robot/switch.py",
        frame=sys._getframe(),
    )
    with (
        patch(
            "homeassistant.helpers.frame.get_integration_frame",
            return_value=integration_frame,
        ),
        # Logged, then raised in the calling thread
        pytest.raises(RuntimeError),
    ):
        await hass.async_add_executor_job(
            frame.report_non_thread_safe_operation, "hass.async_create_task"
        )
    (record,) = [r for r in caplog.records if r.name == "homeassistant.helpers.frame"]
    message = record.getMessage()

    # The SDK processes the event in the event loop, away from the caller
    result = processor(_misuse_event(record.name, message), {})

    assert result is not None
    assert result["tags"]["integration"] == "ironing_robot"
    assert result["tags"]["custom_component"] == "yes"
    assert result["fingerprint"] == ["{{ default }}", "ironing_robot"]


def test_integration_attributes_failed_custom(
    hass: HomeAssistant, processor: SentryEventProcessor
) -> None:
    """Test a custom integration that failed to set up is reported as custom."""
    mock_integration(
        hass, MockModule("broken_lamp", partial_manifest={"version": "0.2"}), False
    )

    attributes = processor.integration_attributes("broken_lamp")

    assert attributes is not None
    assert attributes["custom_component"] == "yes"
    assert attributes["integration_version"] == "0.2"
    assert attributes["sentry.release"] == "broken_lamp@0.2"
