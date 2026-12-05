import json
import os
import shlex
import subprocess
from dataclasses import dataclass

import httpx
import keyring
from jmap import JMAPError
from jmap.auth import (
    BasicAuth,
    BearerAuth,
    OAuth2Auth,
    OAuth2Token,
    OAuthClient,
    OAuthError,
)
from keyring.errors import KeyringError, PasswordDeleteError

from jmapvault.config import ProfileConfig
from jmapvault.errors import CredentialError

KEYRING_SERVICE = "jmapvault"
OAUTH_KEYRING_SERVICE = "jmapvault-oauth"
LOGIN_HINT = "run `jmapvault auth login`"
PASSWORD_ENV_VAR = "JMAPVAULT_PASSWORD"
TOKEN_ENV_VAR = "JMAPVAULT_TOKEN"
PASSWORD_COMMAND_TIMEOUT_SECONDS = 60


def resolve_secret(profile: ProfileConfig) -> str:
    env_var = TOKEN_ENV_VAR if profile.auth == "bearer" else PASSWORD_ENV_VAR
    secret = os.environ.get(env_var)
    if secret:
        return secret
    if profile.password_command:
        return _run_password_command(profile.password_command)
    secret = _read_keyring(profile.user)
    if secret:
        return secret
    raise CredentialError(
        f"no credential found for {profile.user}: set {env_var}, configure "
        "password_command, or run `jmapvault init --store-in-keyring`"
    )


def store_secret(profile: ProfileConfig, secret: str) -> None:
    try:
        keyring.set_password(KEYRING_SERVICE, profile.user, secret)
    except KeyringError as error:
        raise CredentialError(f"cannot store the secret in the keyring: {error}") from error


@dataclass(frozen=True)
class StoredGrant:
    client_id: str
    issuer: str
    token: OAuth2Token


class KeyringTokenStore:
    def __init__(self, user: str) -> None:
        self._user = user

    def load(self) -> StoredGrant | None:
        try:
            raw = keyring.get_password(OAUTH_KEYRING_SERVICE, self._user)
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
            keyring.set_password(OAUTH_KEYRING_SERVICE, self._user, json.dumps(record))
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
        if self.load() is None:
            return False
        try:
            keyring.delete_password(OAUTH_KEYRING_SERVICE, self._user)
        except PasswordDeleteError:
            return False
        except KeyringError as error:
            raise CredentialError(f"cannot delete the OAuth token: {error}") from error
        return True


def _build_oauth2_auth(profile: ProfileConfig) -> OAuth2Auth:
    store = KeyringTokenStore(profile.user)
    grant = store.load()
    if grant is None:
        raise CredentialError(f"no OAuth token stored for {profile.user}; {LOGIN_HINT}")
    return OAuth2Auth(grant.token, refresh=_refresher(grant), store=store)


def _refresher(grant: StoredGrant):
    def refresh(token: OAuth2Token) -> OAuth2Token:
        if token.refresh_token is None:
            raise CredentialError(f"the stored OAuth token cannot be refreshed; {LOGIN_HINT}")
        try:
            metadata = OAuthClient.discover_from_issuer(grant.issuer)
            with OAuthClient(metadata, client_id=grant.client_id) as client:
                return client.refresh(token.refresh_token)
        except OAuthError as error:
            raise CredentialError(
                f"the OAuth token was refused ({error.error}); {LOGIN_HINT}"
            ) from error
        except JMAPError as error:
            raise CredentialError(f"cannot refresh the OAuth token: {error}") from error

    return refresh


def build_auth(profile: ProfileConfig) -> httpx.Auth:
    if profile.auth == "oauth2":
        return _build_oauth2_auth(profile)
    secret = resolve_secret(profile)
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


def _read_keyring(user: str) -> str | None:
    try:
        return keyring.get_password(KEYRING_SERVICE, user)
    except KeyringError:
        return None
