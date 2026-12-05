import os
import shlex
import subprocess

import httpx
import keyring
from jmap.auth import BasicAuth, BearerAuth
from keyring.errors import KeyringError

from jmapvault.config import ProfileConfig
from jmapvault.errors import CredentialError

KEYRING_SERVICE = "jmapvault"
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


def build_auth(profile: ProfileConfig) -> httpx.Auth:
    if profile.auth == "oauth2":
        raise CredentialError("auth = oauth2 is not supported yet; use basic or bearer")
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
