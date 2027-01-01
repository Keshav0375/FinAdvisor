from __future__ import annotations


class FinAdvisorError(Exception): ...


class AuthorizationError(FinAdvisorError): ...


class AuthenticationError(FinAdvisorError):
    """401. The message is a fixed reason for the log; the client never sees it."""


class AuthUnavailableError(FinAdvisorError):
    """503: no token can be checked, so none is accepted."""


class WrongCellError(FinAdvisorError):
    """421: the caller's tenant is homed in another cell (ADR-049)."""


class DirectoryInvalid(FinAdvisorError):  # noqa: N818 (the name the ticket gives)
    """The cell directory does not verify or lacks the running cell; startup stops."""


class Busy(FinAdvisorError):  # noqa: N818 (the name the ticket gives)
    """No free answer slot within the queue wait; the client may try again."""

    code = "BUSY"


class ApiError(FinAdvisorError):
    """A refusal before the stream starts: a stable code and a fixed message (arch 06 6.1)."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        retryable: bool = False,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message
        self.retryable = retryable
        self.headers = headers
