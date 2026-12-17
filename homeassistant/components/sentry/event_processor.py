"""Enrich and filter Sentry events with Home Assistant context."""

from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import os
from types import TracebackType
from typing import Any

from sentry_sdk.consts import SPANDATA
from sentry_sdk.types import Event, Hint, Log

from homeassistant import components as ha_components
from homeassistant.config_entries import current_entry
from homeassistant.const import BASE_PLATFORMS, __version__ as current_version
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_platform
from homeassistant.helpers.trace import trace_id_get
from homeassistant.loader import (
    PACKAGE_BUILTIN,
    PACKAGE_CUSTOM_COMPONENTS,
    Integration,
    IntegrationNotLoaded,
    async_get_loaded_integration,
)
from homeassistant.setup import current_setup_group

from .const import (
    CONF_CUSTOM_INTEGRATION_RELEASE,
    CONF_EVENT_CUSTOM_COMPONENTS,
    CONF_EVENT_THIRD_PARTY_PACKAGES,
    DEFAULT_CUSTOM_INTEGRATION_RELEASE,
)

# The "auth" integration is excluded from the list of loaded integrations,
# because its name triggers Sentry's data scrubbing rules, hiding all data.
EXCLUDED_INTEGRATIONS = {"auth"}


@dataclass(frozen=True, slots=True)
class IntegrationInfo:
    """Metadata of a loaded integration, safe to read from any thread."""

    domain: str
    name: str
    version: str | None
    is_built_in: bool
    integration_type: str
    quality_scale: str | None
    documentation: str | None
    issue_tracker: str | None
    codeowners: tuple[str, ...]

    @classmethod
    def from_integration(cls, integration: Integration) -> IntegrationInfo:
        """Create from a loader integration."""
        return cls(
            domain=integration.domain,
            name=integration.name,
            version=str(integration.version) if integration.version else None,
            is_built_in=integration.is_built_in,
            integration_type=integration.integration_type,
            quality_scale=integration.quality_scale,
            documentation=integration.documentation,
            issue_tracker=integration.issue_tracker,
            codeowners=tuple(integration.manifest.get("codeowners", ())),
        )

    def as_context(self) -> dict[str, Any]:
        """Return the integration as a Sentry context."""
        return {
            "domain": self.domain,
            "name": self.name,
            "version": self.version,
            "custom": not self.is_built_in,
            "integration_type": self.integration_type,
            "quality_scale": self.quality_scale,
            "documentation": self.documentation,
            "issue_tracker": self.issue_tracker,
            "codeowners": list(self.codeowners),
        }


@dataclass(frozen=True, slots=True)
class EventSource:
    """The integration an event is attributed to."""

    domain: str
    platform: str | None = None
    custom: bool = False


def _split_module_path(parts: list[str], custom: bool) -> EventSource | None:
    """Create a source from the module path below the integrations package."""
    if not parts or not parts[0]:
        return None
    platform = parts[1] if len(parts) > 1 and parts[1] in BASE_PLATFORMS else None
    return EventSource(parts[0], platform, custom)


@dataclass(frozen=True, slots=True)
class _Attribution:
    """The integration and tags an event or log is attributed to."""

    tags: dict[str, str]
    integration: IntegrationInfo | None
    release: str | None


class SentryEventProcessor:
    """Attribute Sentry events to integrations and enrich them with context.

    The processor is called by the Sentry SDK from whichever thread captured
    the event. All state it reads is replaced atomically from the event loop.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        get_options: Callable[[], Mapping[str, Any]],
        channel: str,
        huuid: str,
        system_info: Mapping[str, Any],
    ) -> None:
        """Initialize the processor."""
        self._hass = hass
        self._get_options = get_options
        self._channel = channel
        self._huuid = huuid
        self.system_info = system_info
        self._integrations: dict[str, IntegrationInfo] = {}
        # Third-party loggers declared in manifests, mapped to their integration
        self._loggers: dict[str, str] = {}
        self._builtin_path = os.path.join(ha_components.__path__[0], "")
        self._custom_path = os.path.join(
            hass.config.path(PACKAGE_CUSTOM_COMPONENTS), ""
        )

    @callback
    def async_update_integrations(self) -> None:
        """Refresh the metadata of all loaded integrations."""
        integrations: dict[str, IntegrationInfo] = {}
        # Integrations that declare each logger, built-in and custom ones
        declared: defaultdict[str, tuple[set[str], set[str]]] = defaultdict(
            lambda: (set(), set())
        )
        # Includes integrations only used as platforms, like a custom sensor
        # platform set up from YAML
        for domain in self._hass.config.all_components:
            if domain in EXCLUDED_INTEGRATIONS:
                continue
            try:
                integration = async_get_loaded_integration(self._hass, domain)
            except IntegrationNotLoaded:
                continue
            integrations[domain] = IntegrationInfo.from_integration(integration)
            for logger in integration.loggers or ():
                declared[logger][0 if integration.is_built_in else 1].add(domain)
        loggers: dict[str, str] = {}
        for logger, (built_in, custom) in declared.items():
            # A library shared by several integrations is attributed to none
            # of them, and a custom integration cannot take over a library a
            # built-in integration declares
            owners = built_in or custom
            if len(owners) == 1:
                loggers[logger] = next(iter(owners))
        self._integrations = integrations
        self._loggers = loggers

    def _integration_info(self, domain: str) -> IntegrationInfo | None:
        """Return the metadata of an integration.

        An integration that failed to set up is not a loaded component, but
        the loader knows it. Reading the loader cache is a single dictionary
        lookup, which is safe from any thread.
        """
        if (info := self._integrations.get(domain)) is not None:
            return info
        if domain in EXCLUDED_INTEGRATIONS:
            return None
        try:
            integration = async_get_loaded_integration(self._hass, domain)
        except IntegrationNotLoaded:
            return None
        return IntegrationInfo.from_integration(integration)

    def __call__(self, event: Event, hint: Hint) -> Event | None:
        """Process an event before it is sent to Sentry."""
        if (
            attribution := self._attribute(event.get("logger"), hint.get("exc_info"))
        ) is None:
            return None

        contexts = event.setdefault("contexts", {})
        if attribution.integration is not None:
            contexts["Integration"] = attribution.integration.as_context()
        if attribution.release is not None:
            event["release"] = attribution.release
        if (trace_id := trace_id_get()) is not None:
            trace_key, run_id = trace_id
            contexts["Trace"] = {"item": trace_key, "run_id": run_id}

        event.setdefault("tags", {}).update(attribution.tags)
        event.setdefault("user", {})["id"] = self._huuid
        integrations = self._integrations
        contexts["Home Assistant"] = {
            "version": current_version,
            "channel": self._channel,
            "custom_components": "\n".join(
                sorted(
                    f"{info.domain}@{info.version}"
                    for info in integrations.values()
                    if not info.is_built_in
                )
            ),
            "integrations": "\n".join(sorted(integrations)),
            **self.system_info,
        }
        return event

    def process_log(self, log: Log, hint: Hint) -> Log | None:
        """Process a Sentry log before it is sent to Sentry."""
        attributes = log["attributes"]
        logger = attributes.get("logger.name")
        if (
            attribution := self._attribute(
                logger if isinstance(logger, str) else None, None
            )
        ) is None:
            return None

        attributes.update(attribution.tags)
        if attribution.release is not None:
            attributes[SPANDATA.SENTRY_RELEASE] = attribution.release
        if (trace_id := trace_id_get()) is not None:
            attributes["trace_run_id"] = trace_id[1]
        return log

    def _attribute(self, logger: str | None, exc_info: Any) -> _Attribution | None:
        """Attribute telemetry to its integration, or return None to drop it."""
        options = self._get_options()
        tags: dict[str, str] = {
            "channel": self._channel,
            "installation_type": str(self.system_info["installation_type"]),
            "uuid": self._huuid,
            "ha_version": current_version,
        }

        source = self._resolve_source(logger, exc_info)
        if source is None:
            if logger and not logger.startswith("homeassistant."):
                if not options.get(CONF_EVENT_THIRD_PARTY_PACKAGES):
                    return None
                tags["package"] = logger.partition(".")[0]
            elif logger and (parts := logger.split(".")) and len(parts) > 2:
                # Not an integration, could be a helper, or something else.
                tags[parts[1]] = parts[2]

        info: IntegrationInfo | None = None
        release: str | None = None
        if source is not None:
            info = self._integration_info(source.domain)
            custom = source.custom or (info is not None and not info.is_built_in)
            if custom and not options.get(CONF_EVENT_CUSTOM_COMPONENTS):
                return None
            tags["integration"] = source.domain
            tags["custom_component"] = "yes" if custom else "no"
            if source.platform:
                tags["platform"] = source.platform
            if info is not None and custom and info.version:
                tags["integration_version"] = info.version
                if options.get(
                    CONF_CUSTOM_INTEGRATION_RELEASE,
                    DEFAULT_CUSTOM_INTEGRATION_RELEASE,
                ):
                    release = f"{info.domain}@{info.version}"

        if (trace_id := trace_id_get()) is not None:
            # Lets the automation or script run be looked up in its trace
            tags["trace_item"] = trace_id[0]

        return _Attribution(tags, info, release)

    def _resolve_source(self, logger: str | None, exc_info: Any) -> EventSource | None:
        """Find the integration responsible for an event.

        Custom integrations are the least vetted code running in Home
        Assistant, so when one is on the stack of the exception or emitted
        the log record, the event is attributed to it. Otherwise the
        innermost built-in integration frame wins, then the logger name and
        finally the setup or platform the event happened in.
        """
        frames = self._traceback_sources(exc_info)
        logger_source = self._logger_source(logger)

        for source in frames:
            if source.custom:
                return source
        if logger_source is not None and logger_source.custom:
            return logger_source
        if frames:
            return frames[0]
        if logger_source is not None:
            return logger_source
        return _context_source()

    def _traceback_sources(self, exc_info: Any) -> list[EventSource]:
        """Return the integrations on an exception's stack, innermost first."""
        if not isinstance(exc_info, tuple) or len(exc_info) != 3:
            return []
        tb: TracebackType | None = exc_info[2]
        sources: list[EventSource] = []
        while tb is not None:
            filename = tb.tb_frame.f_code.co_filename
            if filename.startswith(self._custom_path):
                rel, custom = filename[len(self._custom_path) :], True
            elif filename.startswith(self._builtin_path):
                rel, custom = filename[len(self._builtin_path) :], False
            else:
                tb = tb.tb_next
                continue
            parts = rel.removesuffix(".py").split(os.sep)
            # Files directly in the integrations folder belong to no integration
            if (
                len(parts) > 1
                and (source := _split_module_path(parts, custom)) is not None
            ):
                sources.append(source)
            tb = tb.tb_next
        sources.reverse()
        return sources

    def _logger_source(self, logger: str | None) -> EventSource | None:
        """Find the integration that owns a logger."""
        if not logger:
            return None
        parts = logger.split(".")
        if logger.startswith(f"{PACKAGE_BUILTIN}."):
            return _split_module_path(parts[2:], custom=False)
        if logger.startswith(f"{PACKAGE_CUSTOM_COMPONENTS}."):
            return _split_module_path(parts[1:], custom=True)
        loggers = self._loggers
        for end in range(len(parts), 0, -1):
            if (domain := loggers.get(".".join(parts[:end]))) is not None:
                return EventSource(domain)
        return None


def _context_source() -> EventSource | None:
    """Find the integration from the code that is running now."""
    if (platform := entity_platform.current_platform.get()) is not None:
        return EventSource(platform.platform_name, platform.domain)
    if (entry := current_entry.get()) is not None:
        return EventSource(entry.domain)
    if (setup_group := current_setup_group.get()) is not None:
        return EventSource(setup_group[0])
    return None
