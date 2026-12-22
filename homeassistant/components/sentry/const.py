"""Constants for the sentry integration."""

import logging

DOMAIN = "sentry"

ISSUE_DSN_REJECTED = "dsn_rejected"

CONF_AI_DATA = "ai_data"
CONF_CUSTOM_INTEGRATION_RELEASE = "custom_integration_release"
CONF_DSN = "dsn"
CONF_ENVIRONMENT = "environment"
CONF_EVENT_CUSTOM_COMPONENTS = "event_custom_components"
CONF_EVENT_MISUSE = "event_misuse"
CONF_EVENT_THIRD_PARTY_PACKAGES = "event_third_party_packages"
CONF_LOGGING_EVENT_LEVEL = "logging_event_level"
CONF_LOGGING_LEVEL = "logging_level"
CONF_LOGS = "logs"
CONF_LOGS_LEVEL = "logs_level"
CONF_SETUP_METRICS = "setup_metrics"
CONF_TRACING = "tracing"
CONF_TRACING_SAMPLE_RATE = "tracing_sample_rate"

DEFAULT_CUSTOM_INTEGRATION_RELEASE = True
DEFAULT_LOGGING_EVENT_LEVEL = logging.ERROR
DEFAULT_LOGGING_LEVEL = logging.WARNING
DEFAULT_LOGS_LEVEL = logging.WARNING
DEFAULT_TRACING_SAMPLE_RATE = 1.0

LOGGING_LEVELS = {
    logging.DEBUG: "debug",
    logging.INFO: "info",
    logging.WARNING: "warning",
    logging.ERROR: "error",
    logging.CRITICAL: "critical",
}

# Loggers of the helpers that report integrations using Home Assistant wrongly,
# like doing blocking I/O in the event loop or calling deprecated APIs
MISUSE_LOGGERS = ("homeassistant.helpers.frame", "homeassistant.util.loop")

# Name of the metric with the time each integration took to set up
SETUP_DURATION_METRIC = "homeassistant.integration.setup_duration"
