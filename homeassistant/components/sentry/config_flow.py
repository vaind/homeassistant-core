"""Config flow for sentry integration."""

import logging
from typing import Any, override

import probatio
from sentry_sdk.utils import BadDsn, Dsn

from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.core import DOMAIN as HOMEASSISTANT_DOMAIN, callback

from . import SentryConfigEntry
from .const import (
    CONF_AI_DATA,
    CONF_CUSTOM_INTEGRATION_RELEASE,
    CONF_DSN,
    CONF_ENVIRONMENT,
    CONF_EVENT_CUSTOM_COMPONENTS,
    CONF_EVENT_MISUSE,
    CONF_EVENT_THIRD_PARTY_PACKAGES,
    CONF_LOGGING_EVENT_LEVEL,
    CONF_LOGGING_LEVEL,
    CONF_LOGS,
    CONF_LOGS_LEVEL,
    CONF_SETUP_METRICS,
    CONF_TRACING,
    CONF_TRACING_SAMPLE_RATE,
    DEFAULT_CUSTOM_INTEGRATION_RELEASE,
    DEFAULT_LOGGING_EVENT_LEVEL,
    DEFAULT_LOGGING_LEVEL,
    DEFAULT_LOGS_LEVEL,
    DEFAULT_TRACING_SAMPLE_RATE,
    DOMAIN,
    LOGGING_LEVELS,
)

_LOGGER = logging.getLogger(__name__)

DATA_SCHEMA = probatio.Schema({probatio.Required(CONF_DSN): str})


class SentryConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a Sentry config flow."""

    VERSION = 1
    MINOR_VERSION = 2

    @staticmethod
    @callback
    @override
    def async_get_options_flow(
        config_entry: SentryConfigEntry,
    ) -> SentryOptionsFlow:
        """Get the options flow for this handler."""
        return SentryOptionsFlow()

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle a user config flow."""
        if self._async_current_entries():
            return self.async_abort(
                reason="single_instance_allowed",
                translation_domain=HOMEASSISTANT_DOMAIN,
            )

        errors: dict[str, str] = {}
        if user_input is not None and not (errors := _validate_dsn(user_input)):
            return self.async_create_entry(title="Sentry", data=user_input)

        return self.async_show_form(
            step_id="user", data_schema=DATA_SCHEMA, errors=errors
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle changing the DSN."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None and not (errors := _validate_dsn(user_input)):
            return self.async_update_reload_and_abort(entry, data_updates=user_input)

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(DATA_SCHEMA, entry.data),
            errors=errors,
        )


def _validate_dsn(user_input: dict[str, Any]) -> dict[str, str]:
    """Return the errors of a DSN entered by the user."""
    try:
        Dsn(user_input[CONF_DSN])
    except BadDsn:
        return {"base": "bad_dsn"}
    except Exception:
        _LOGGER.exception("Unexpected exception")
        return {"base": "unknown"}
    return {}


class SentryOptionsFlow(OptionsFlowWithReload):
    """Handle Sentry options."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage Sentry options."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        return self.async_show_form(
            step_id="init",
            data_schema=probatio.Schema(
                {
                    probatio.Optional(
                        CONF_LOGGING_EVENT_LEVEL,
                        default=self.config_entry.options.get(
                            CONF_LOGGING_EVENT_LEVEL, DEFAULT_LOGGING_EVENT_LEVEL
                        ),
                    ): probatio.In(LOGGING_LEVELS),
                    probatio.Optional(
                        CONF_LOGGING_LEVEL,
                        default=self.config_entry.options.get(
                            CONF_LOGGING_LEVEL, DEFAULT_LOGGING_LEVEL
                        ),
                    ): probatio.In(LOGGING_LEVELS),
                    probatio.Optional(
                        CONF_LOGS,
                        default=self.config_entry.options.get(CONF_LOGS, False),
                    ): bool,
                    probatio.Optional(
                        CONF_LOGS_LEVEL,
                        default=self.config_entry.options.get(
                            CONF_LOGS_LEVEL, DEFAULT_LOGS_LEVEL
                        ),
                    ): probatio.In(LOGGING_LEVELS),
                    probatio.Optional(
                        CONF_SETUP_METRICS,
                        default=self.config_entry.options.get(
                            CONF_SETUP_METRICS, False
                        ),
                    ): bool,
                    probatio.Optional(
                        CONF_ENVIRONMENT,
                        default=self.config_entry.options.get(CONF_ENVIRONMENT),
                    ): str,
                    probatio.Optional(
                        CONF_EVENT_CUSTOM_COMPONENTS,
                        default=self.config_entry.options.get(
                            CONF_EVENT_CUSTOM_COMPONENTS, False
                        ),
                    ): bool,
                    probatio.Optional(
                        CONF_CUSTOM_INTEGRATION_RELEASE,
                        default=self.config_entry.options.get(
                            CONF_CUSTOM_INTEGRATION_RELEASE,
                            DEFAULT_CUSTOM_INTEGRATION_RELEASE,
                        ),
                    ): bool,
                    probatio.Optional(
                        CONF_EVENT_MISUSE,
                        default=self.config_entry.options.get(CONF_EVENT_MISUSE, False),
                    ): bool,
                    probatio.Optional(
                        CONF_EVENT_THIRD_PARTY_PACKAGES,
                        default=self.config_entry.options.get(
                            CONF_EVENT_THIRD_PARTY_PACKAGES, False
                        ),
                    ): bool,
                    probatio.Optional(
                        CONF_TRACING,
                        default=self.config_entry.options.get(CONF_TRACING, False),
                    ): bool,
                    probatio.Optional(
                        CONF_AI_DATA,
                        default=self.config_entry.options.get(CONF_AI_DATA, False),
                    ): bool,
                    probatio.Optional(
                        CONF_TRACING_SAMPLE_RATE,
                        default=self.config_entry.options.get(
                            CONF_TRACING_SAMPLE_RATE, DEFAULT_TRACING_SAMPLE_RATE
                        ),
                    ): probatio.All(
                        probatio.Coerce(float), probatio.Range(min=0.0, max=1.0)
                    ),
                }
            ),
        )
