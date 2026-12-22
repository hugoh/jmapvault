import json
import logging
import os
import shlex
import subprocess
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
import keyring
from jmap import JMAPError
from jmap.auth import (
    BasicAuth,
    BearerAuth,
    DiscoveryError,
    OAuth2Auth,
    OAuth2Token,
    OAuthClient,
    OAuthError,
)
from jmap.core.errors import TransportError
from keyring.errors import KeyringError, PasswordDeleteError

from jmapvault.config import ProfileConfig
from jmapvault.errors import CredentialError

logger = logging.getLogger(__name__)

KEYRING_SERVICE = "jmapvault"
OAUTH_KEYRING_SERVICE = "jmapvault-oauth"
TEMPORARY_OAUTH_ERRORS = frozenset({"server_error", "temporarily_unavailable"})
LOGIN_HINT = "run `jmapvault auth login`"
PASSWORD_ENV_VAR = "JMAPVAULT_PASSWORD"
TOKEN_ENV_VAR = "JMAPVAULT_TOKEN"
PASSWORD_COMMAND_TIMEOUT_SECONDS = 60


def keyring_username(profile: ProfileConfig) -> str:
    """The keyring entry for a profile: the user, plus the server host when one is set.

    The same login on two servers then keeps two secrets. Entries written under the
    bare user by earlier versions are still read (see ``_keyring_names``).
    """
    if not profile.server:
        return profile.user
    return f"{profile.user}@{urlsplit(profile.server).netloc or profile.server}"


def _keyring_names(profile: ProfileConfig) -> list[str]:
    return list(dict.fromkeys([keyring_username(profile), profile.user]))


def resolve_secret(profile: ProfileConfig, *, use_env: bool = True) -> str:
    """The profile's secret. ``use_env=False`` ignores the environment variable, which
    belongs to one login and must not be sent to every server when several run."""
    env_var = TOKEN_ENV_VAR if profile.auth == "bearer" else PASSWORD_ENV_VAR
    secret = os.environ.get(env_var)
    if secret and use_env:
        return secret
    if secret:
        logger.warning(
            "JMAPVAULT_PASSWORD and JMAPVAULT_TOKEN are ignored for %s: "
            "they cannot be shared by several profiles",
            profile.user,
        )
    if profile.password_command:
        return _run_password_command(profile.password_command)
    secret = _read_keyring(profile)
    if secret:
        return secret
    from_env = f"set {env_var}, " if use_env else ""
    raise CredentialError(
        f"no credential found for {profile.user}: {from_env}configure "
        "password_command, or run `jmapvault init --store-in-keyring`"
    )


def store_secret(profile: ProfileConfig, secret: str) -> None:
    try:
        keyring.set_password(KEYRING_SERVICE, keyring_username(profile), secret)
    except KeyringError as error:
        raise CredentialError(f"cannot store the secret in the keyring: {error}") from error


@dataclass(frozen=True)
class StoredGrant:
    client_id: str
    issuer: str
    token: OAuth2Token


class KeyringTokenStore:
    def __init__(self, profile: ProfileConfig) -> None:
        self._user = profile.user
        self._names = _keyring_names(profile)

    def load(self) -> StoredGrant | None:
        try:
            raw = next(
                (
                    found
                    for name in self._names
                    if (found := keyring.get_password(OAUTH_KEYRING_SERVICE, name)) is not None
                ),
                None,
            )
        except KeyringError as error:
            raise CredentialError(
                f"cannot read the OAuth token from the keyring: {error}"
            ) from error
        if raw is None:
            return None
        try:
            record = json.loads(raw)
            return StoredGrant(
                client_id=record["client_id"],
                issuer=record["issuer"],
                token=OAuth2Token(**record["token"]),
            )
        except (ValueError, KeyError, TypeError) as error:
            raise CredentialError(
                f"the stored OAuth token for {self._user} is unreadable; {LOGIN_HINT}"
            ) from error

    def write(self, grant: StoredGrant) -> None:
        token = grant.token
        record = {
            "client_id": grant.client_id,
            "issuer": grant.issuer,
            "token": {
                "access_token": token.access_token,
                "refresh_token": token.refresh_token,
                "expires_at": token.expires_at,
                "scope": token.scope,
            },
        }
        try:
            keyring.set_password(OAUTH_KEYRING_SERVICE, self._names[0], json.dumps(record))
        except KeyringError as error:
            raise CredentialError(
                f"cannot store the OAuth token in the keyring: {error}"
            ) from error

    def save(self, token: OAuth2Token) -> None:
        grant = self.load()
        if grant is None:
            raise CredentialError(f"no stored OAuth grant for {self._user}; {LOGIN_HINT}")
        self.write(StoredGrant(grant.client_id, grant.issuer, token))

    def delete(self) -> bool:
        """Delete the token under every name it may be stored as; whether any was."""
        removed = False
        for name in self._names:
            try:
                if keyring.get_password(OAUTH_KEYRING_SERVICE, name) is None:
                    continue
                keyring.delete_password(OAUTH_KEYRING_SERVICE, name)
            except PasswordDeleteError:
                continue
            except KeyringError as error:
                raise CredentialError(f"cannot delete the OAuth token: {error}") from error
            removed = True
        return removed


def _build_oauth2_auth(profile: ProfileConfig) -> OAuth2Auth:
    store = KeyringTokenStore(profile)
    grant = store.load()
    if grant is None:
        raise CredentialError(f"no OAuth token stored for {profile.user}; {LOGIN_HINT}")
    return OAuth2Auth(grant.token, refresh=_refresher(grant), store=store)


def _refresher(grant: StoredGrant):
    """The refresh callable for ``OAuth2Auth``, which runs it while sending a request.

    A refused token is a ``CredentialError``, which ends the run. When the authorization
    server cannot be reached or answers nonsense, the request was never sent: that is
    reported as ``httpx.ConnectError`` so the caller's usual retries apply.
    """

    def refresh(token: OAuth2Token) -> OAuth2Token:
        if token.refresh_token is None:
            raise CredentialError(f"the stored OAuth token cannot be refreshed; {LOGIN_HINT}")
        try:
            metadata = OAuthClient.discover_from_issuer(grant.issuer)
            with OAuthClient(metadata, client_id=grant.client_id) as client:
                return client.refresh(token.refresh_token)
        except OAuthError as error:
            if error.error in TEMPORARY_OAUTH_ERRORS:
                raise httpx.ConnectError(f"cannot refresh the OAuth token: {error}") from error
            raise CredentialError(
                f"the OAuth token was refused ({error.error}); {LOGIN_HINT}"
            ) from error
        except (TransportError, DiscoveryError) as error:
            raise httpx.ConnectError(f"cannot refresh the OAuth token: {error}") from error
        except JMAPError as error:
            raise CredentialError(f"cannot refresh the OAuth token: {error}") from error

    return refresh


def build_auth(profile: ProfileConfig, *, use_env: bool = True) -> httpx.Auth:
    if profile.auth == "oauth2":
        return _build_oauth2_auth(profile)
    secret = resolve_secret(profile, use_env=use_env)
    if profile.auth == "bearer":
        return BearerAuth(secret)
    return BasicAuth(profile.user, secret)


def _run_password_command(command: str) -> str:
    try:
        completed = subprocess.run(
            shlex.split(command),
            capture_output=True,
            text=True,
            check=False,
            timeout=PASSWORD_COMMAND_TIMEOUT_SECONDS,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        raise CredentialError(f"password_command could not run: {_reason(error)}") from error
    if completed.returncode != 0:
        raise CredentialError(f"password_command exited with status {completed.returncode}")
    secret = completed.stdout.rstrip("\r\n")
    if not secret:
        raise CredentialError("password_command produced empty output")
    return secret


def _reason(error: Exception) -> str:
    if isinstance(error, subprocess.TimeoutExpired):
        return f"timed out after {PASSWORD_COMMAND_TIMEOUT_SECONDS}s"
    return str(error)


def _read_keyring(profile: ProfileConfig) -> str | None:
    for name in _keyring_names(profile):
        try:
            secret = keyring.get_password(KEYRING_SERVICE, name)
        except KeyringError:
            return None
        if secret:
            return secret
    return None
