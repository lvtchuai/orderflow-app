"""Metrics exposed by both the API and the worker."""

from prometheus_client import Gauge

APP_INFO = Gauge("app_info", "Running service and version (always 1)", ["service", "version"])
