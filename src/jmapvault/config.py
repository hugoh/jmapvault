import logging
import os
import stat
import tomllib
from pathlib import Path
from typing import Annotated, Literal, Self

import platformdirs
import tomlkit
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from jmapvault.errors import ConfigError
from jmapvault.store import atomic_write_bytes

logger = logging.getLogger(__name__)

CONFIG_ENV_VAR = "JMAPVAULT_CONFIG"
PROFILE_ENV_VARS = {
    "user": "JMAPVAULT_USER",
    "destination": "JMAPVAULT_DESTINATION",
    "server": "JMAPVAULT_SERVER",
}
APP_NAME = "jmapvault"
PRIVATE_MODE = 0o600

DataType = Literal["mail", "contacts", "calendars", "sieve", "settings"]
AuthMethod = Literal["basic", "bearer", "oauth2"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _check_names(patterns: list[str]) -> list[str]:
    if any(not pattern for pattern in patterns):
        raise ValueError("exclusion patterns must not be empty")
    return patterns


class MailConfig(_Strict):
    compress: Literal["none", "zstd"] = "none"
    exports: list[str] = []
    exclude_mailboxes: list[str] = []
    exclude_roles: list[str] = []

    @field_validator("exports")
    @classmethod
    def _reject_unimplemented_exports(cls, exports: list[str]) -> list[str]:
        if exports:
            raise ValueError(f"mail export {exports[0]!r} is not supported yet")
        return exports

    @field_validator("exclude_mailboxes")
    @classmethod
    def _check_patterns(cls, patterns: list[str]) -> list[str]:
        for pattern in patterns:
            if not pattern or any(not part for part in pattern.split("/")):
                raise ValueError(f"mailbox pattern {pattern!r} has an empty path segment")
        return patterns

    @field_validator("exclude_roles")
    @classmethod
    def _normalize_roles(cls, roles: list[str]) -> list[str]:
        normalized = [role.strip().lower() for role in roles]
        if any(not role for role in normalized):
            raise ValueError("mailbox roles must not be empty")
        return normalized


class ContactsConfig(_Strict):
    exports: list[Literal["vcard"]] = ["vcard"]
    exclude_address_books: list[str] = []

    _check_exclusions = field_validator("exclude_address_books")(_check_names)


class CalendarsConfig(_Strict):
    exports: list[Literal["ics"]] = ["ics"]
    exclude_calendars: list[str] = []

    _check_exclusions = field_validator("exclude_calendars")(_check_names)


class RetriesConfig(_Strict):
    max_attempts: Annotated[int, Field(ge=1)] = 5
    initial_backoff_seconds: Annotated[float, Field(ge=0)] = 1.0
    max_wait_seconds: Annotated[float, Field(gt=0)] = 60.0


class OAuthConfig(_Strict):
    client_id: str | None = None
    issuer: str | None = None
    scopes: list[str] = []
    flow: Literal["device", "browser"] = "device"


class ProfileConfig(_Strict):
    server: str | None = None
    user: str
    auth: AuthMethod = "basic"
    password_command: str | None = None
    credential: Literal["keyring"] | None = None
    destination: Path
    types: list[DataType] = ["mail", "contacts", "calendars", "sieve", "settings"]
    accounts: Literal["primary", "all"] | list[str] = "primary"
    allow_delete: bool = False
    delete_grace_days: Annotated[int, Field(ge=0)] = 30
    concurrency: Annotated[int, Field(ge=1)] = 8
    retries: RetriesConfig = RetriesConfig()
    mail: MailConfig = MailConfig()
    contacts: ContactsConfig = ContactsConfig()
    calendars: CalendarsConfig = CalendarsConfig()
    oauth: OAuthConfig = OAuthConfig()

    @field_validator("destination")
    @classmethod
    def _expand_home(cls, destination: Path) -> Path:
        try:
            return destination.expanduser()
        except RuntimeError as error:
            raise ValueError(f"cannot expand {str(destination)!r}: {error}") from error

    @model_validator(mode="after")
    def _oauth_settings_need_oauth2(self) -> Self:
        if "oauth" in self.model_fields_set and self.auth != "oauth2":
            raise ValueError('oauth settings require auth = "oauth2"')
        return self


class Config(_Strict):
    profiles: dict[str, ProfileConfig] = {}


def default_config_path() -> Path:
    override = os.environ.get(CONFIG_ENV_VAR)
    if override:
        return Path(override)
    return Path(platformdirs.user_config_dir(APP_NAME)) / "config.toml"


def parse_config(data: dict, source: Path) -> Config:
    try:
        return Config.model_validate(data)
    except ValidationError as error:
        raise ConfigError(_describe(error, source)) from error


def load_config(path: Path) -> Config:
    """The config as the file has it, fit to be saved again."""
    return parse_config(_read_toml(path), path)


def load_effective_config(path: Path, profile_name: str | None) -> Config:
    """The config to run with: the environment overrides the selected profile.

    Never save it, or the overrides would end up in the file.
    """
    data = _read_toml(path)
    _apply_environment(data, profile_name)
    return parse_config(data, path)


def _apply_environment(data: dict, profile_name: str | None) -> None:
    overrides = {key: value for key, name in PROFILE_ENV_VARS.items() if (value := os.getenv(name))}
    profiles = data.get("profiles")
    if not overrides or not isinstance(profiles, dict):
        return
    if profile_name is None and len(profiles) > 1:
        logger.warning(
            "%s ignored: the config holds several profiles and none was chosen with --profile",
            ", ".join(PROFILE_ENV_VARS[key] for key in overrides),
        )
        return
    selected = profile_name or next(iter(profiles), None)
    if isinstance(profile := profiles.get(selected), dict):
        profile.update(overrides)


def _read_toml(path: Path) -> dict:
    try:
        text = path.read_text()
    except FileNotFoundError:
        raise ConfigError(
            f"config file {path} not found; run `jmapvault init` to create it"
        ) from None
    except OSError as error:
        raise ConfigError(f"cannot read config file {path}: {error}") from error
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"config file {path} is not valid TOML: {error}") from error


def select_profile(config: Config, name: str | None) -> tuple[str, ProfileConfig]:
    if name is not None:
        if name not in config.profiles:
            raise ConfigError(f"profile {name!r} not found; available: {_names(config) or 'none'}")
        return name, config.profiles[name]
    if not config.profiles:
        raise ConfigError("no profiles configured; run `jmapvault init`")
    if len(config.profiles) > 1:
        raise ConfigError(
            f"several profiles configured ({_names(config)}); choose one with --profile"
        )
    return next(iter(config.profiles.items()))


def _names(config: Config) -> str:
    return ", ".join(sorted(config.profiles))


def _describe(error: ValidationError, source: Path) -> str:
    lines = [f"invalid config in {source}:"]
    for problem in error.errors():
        location = ".".join(str(part) for part in problem["loc"])
        lines.append(f"  {location}: {problem['msg']}")
    return "\n".join(lines)


def _profiles_as_data(config: Config) -> dict[str, dict]:
    return {
        name: profile.model_dump(mode="json", exclude_unset=True)
        for name, profile in config.profiles.items()
    }


def save_config(config: Config, path: Path) -> None:
    """Write ``config``, changing only the keys that differ so comments and layout stay."""
    wanted = _profiles_as_data(config)
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        text = path.read_text()
    except FileNotFoundError:
        data = tomlkit.dumps({"profiles": wanted})
        atomic_write_bytes(path, data.encode(), mode=PRIVATE_MODE)
        return
    document = tomlkit.parse(text)
    current = _profiles_as_data(parse_config(document.unwrap(), path))
    profiles = document.setdefault("profiles", tomlkit.table(is_super_table=True))
    for name, values in wanted.items():
        if name not in profiles:
            profiles[name] = values
            continue
        for key, value in values.items():
            if key not in current[name] or current[name][key] != value:
                profiles[name][key] = value
    atomic_write_bytes(path, tomlkit.dumps(document).encode(), mode=mode)
