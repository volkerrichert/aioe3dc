"""Exceptions raised by aioe3dc.

Hierarchy::

    E3DCError
    ├── E3DCConnectionError        network problems, the device is unreachable
    │   └── E3DCTimeoutError       no answer within the configured timeout
    ├── E3DCAuthenticationError    username / password rejected
    │   └── E3DCInvalidKeyError    RSCP key (encryption password) wrong
    ├── E3DCProtocolError          malformed data on the wire
    ├── E3DCUnsafeRequestError     request refused locally, nothing was sent
    └── E3DCRequestError           device rejected a single request
        ├── E3DCNotAvailableError  value / device currently not available
        │   └── E3DCNotSupportedError  this device does not implement it at all
        └── E3DCAccessDeniedError  user level insufficient for this request

A Home Assistant integration typically maps ``E3DCAuthenticationError`` to
``ConfigEntryAuthFailed`` and everything else to ``UpdateFailed`` /
``ConfigEntryNotReady`` / ``HomeAssistantError``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

    from .rscp.tags import RscpError, RscpTag


class E3DCError(Exception):
    """Base class for all errors raised by this library."""


class E3DCConnectionError(E3DCError):
    """The connection to the device failed or was lost."""


class E3DCTimeoutError(E3DCConnectionError, TimeoutError):
    """The device did not answer in time."""


class E3DCAuthenticationError(E3DCError):
    """The device rejected the username or password."""


class E3DCInvalidKeyError(E3DCAuthenticationError):
    """The RSCP key is wrong, the device could not decrypt our data."""


class E3DCProtocolError(E3DCError):
    """Received data that is not valid RSCP."""


class E3DCUnsafeRequestError(E3DCError, ValueError):
    """A request was refused locally because it can damage the device.

    Raised before anything is sent for tags that are known to change the
    device configuration (e.g. ``0x00000014`` wipes the RSCP password) and for
    unknown tags of the RSCP base group. See :mod:`aioe3dc.rscp.safety`.
    """

    def __init__(self, tags: Sequence[RscpTag | int]) -> None:
        """Initialize with the refused tags."""
        names = ", ".join(
            getattr(tag, "name", None) or f"0x{int(tag):08X}" for tag in tags
        )
        super().__init__(
            f"refusing to send {names}: may wipe the RSCP password or change the "
            "device configuration; pass allow_unsafe_requests=True to send anyway"
        )
        self.tags = tuple(tags)


class E3DCRequestError(E3DCError):
    """The device answered a request with an RSCP error."""

    def __init__(
        self,
        tag: RscpTag | int,
        error: RscpError | None,
        message: str | None = None,
    ) -> None:
        """Initialize with the failing tag and the RSCP error code."""
        tag_name = getattr(tag, "name", None) or f"0x{int(tag):08X}"
        error_name = error.name if error is not None else "unexpected response"
        super().__init__(message or f"{tag_name}: {error_name}")
        self.tag = tag
        self.error = error


class E3DCNotAvailableError(E3DCRequestError):
    """The requested value or device is not available on this system."""


class E3DCNotSupportedError(E3DCNotAvailableError):
    """The device does not implement this request (``RSCP_ERR_NOT_HANDLED``).

    Unlike a plain :class:`E3DCNotAvailableError` this will not change at
    runtime, e.g. a farm master has no error history (``EH_*``). Callers can
    disable the feature instead of retrying.
    """


class E3DCAccessDeniedError(E3DCRequestError):
    """The authenticated user is not allowed to perform this request."""
