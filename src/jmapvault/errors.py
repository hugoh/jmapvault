from jmap.core.errors import AuthenticationError

AUTH_HINT = "check the secret (`jmapvault auth set`) or run `jmapvault auth login`"


class JmapvaultError(Exception):
    """A failure that ends the run with a message and no traceback."""


class ConfigError(JmapvaultError):
    pass


class CredentialError(JmapvaultError):
    pass


class AuthenticationFailed(JmapvaultError):
    """Credentials were refused mid-run; nothing else in the run can succeed."""


def authentication_failure(error: BaseException) -> AuthenticationFailed | None:
    if isinstance(error, AuthenticationFailed):
        return error
    if isinstance(error, AuthenticationError):
        failure = AuthenticationFailed(f"the server rejected the credentials; {AUTH_HINT}")
    elif isinstance(error, CredentialError):
        failure = AuthenticationFailed(str(error))
    else:
        return None
    failure.__cause__ = error
    return failure


def main_failure(group: BaseExceptionGroup) -> BaseException:
    """The failure to report for a task group: a refused credential first, since it is fatal."""
    leaves: list[BaseException] = []
    pending: list[BaseException] = [group]
    while pending:
        error = pending.pop(0)
        if isinstance(error, BaseExceptionGroup):
            pending.extend(error.exceptions)
        else:
            leaves.append(error)
    return min(
        leaves,
        key=lambda error: (
            not isinstance(error, AuthenticationFailed),
            isinstance(error, Exception),
        ),
    )


def reraise_if_authentication_failure(error: BaseException) -> None:
    """Raise ``AuthenticationFailed`` for a refused credential; ignore other errors.

    Call first in every handler that would record ``error`` as a per-item or
    per-type failure.
    """
    failure = authentication_failure(error)
    if failure is not None:
        raise failure
