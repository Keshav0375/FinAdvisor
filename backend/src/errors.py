from __future__ import annotations


class FinAdvisorError(Exception): ...


class AuthorizationError(FinAdvisorError): ...


class AuthenticationError(FinAdvisorError):
    """401. The message is a fixed reason for the log; the client never sees it."""


class AuthUnavailableError(FinAdvisorError):
    """503: no token can be checked, so none is accepted."""
