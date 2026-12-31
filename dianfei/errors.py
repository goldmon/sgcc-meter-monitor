"""Custom exceptions for the dianfei (电费) package.

Design principle: every failure mode the runner can hit maps to a specific
exception so the orchestration layer can decide "retry / skip day / alert"
without ever crashing the whole process.
"""
from __future__ import annotations


class DianFeiError(Exception):
    """Base class for all package errors."""


class ConfigError(DianFeiError):
    """Invalid or missing configuration."""


class StateGridError(DianFeiError):
    """Base class for State Grid data-source errors."""


class AuthError(StateGridError):
    """Login failed / session expired / new-device verification required."""


class RateLimitError(StateGridError):
    """Hit State Grid's per-day login limit. Do NOT retry aggressively."""


class DataUnavailableError(StateGridError):
    """The endpoint returned successfully but the field we need is absent.

    Common on provinces/account types where a field (e.g. balance) is not
    populated. Callers should treat this as "skip this metric", not fatal.
    """


class ApiChangedError(StateGridError):
    """Response shape changed (endpoint revision / signature added).

    Signals that the reverse-engineered client needs maintenance.
    """


class StorageError(DianFeiError):
    """Could not persist a record."""


class AlertError(DianFeiError):
    """Notification/alert delivery failed (non-fatal, but worth logging)."""