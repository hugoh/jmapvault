from enum import StrEnum
from typing import Any, get_args

from jmap.core.session import CORE_URN, Session
from pydantic import BaseModel

from jmapvault.config import DataType

JMAP = "urn:ietf:params:jmap:"
MASKED_EMAIL = "https://www.fastmail.com/dev/maskedemail"

SUPPORTED_TYPES: dict[DataType, tuple[str, ...]] = {
    "mail": (f"{JMAP}mail",),
    "contacts": (f"{JMAP}contacts",),
    "calendars": (f"{JMAP}calendars",),
    "sieve": (f"{JMAP}sieve",),
    "settings": (f"{JMAP}submission", f"{JMAP}vacationresponse", MASKED_EMAIL),
}

assert set(SUPPORTED_TYPES) == set(get_args(DataType))


class CapabilityStatus(StrEnum):
    SUPPORTED = "supported"
    SUPPORTED_BETA = "supported-beta"
    INFORMATIONAL = "informational"
    NOT_APPLICABLE = "not-applicable"
    NOT_SUPPORTED = "not-supported"


BETA_URNS = frozenset({f"{JMAP}calendars"})
INFORMATIONAL_URNS = frozenset({f"{JMAP}quota"})
NOT_APPLICABLE_URNS = frozenset(
    {
        CORE_URN,
        f"{JMAP}websocket",
        f"{JMAP}principals",
        f"{JMAP}principals:owner",
        f"{JMAP}blob",
    }
)


def data_type_for(urn: str) -> DataType | None:
    for data_type, urns in SUPPORTED_TYPES.items():
        if urn in urns:
            return data_type
    return None


def status_for(urn: str) -> CapabilityStatus:
    if urn in BETA_URNS:
        return CapabilityStatus.SUPPORTED_BETA
    if data_type_for(urn):
        return CapabilityStatus.SUPPORTED
    if urn in INFORMATIONAL_URNS:
        return CapabilityStatus.INFORMATIONAL
    if urn in NOT_APPLICABLE_URNS:
        return CapabilityStatus.NOT_APPLICABLE
    return CapabilityStatus.NOT_SUPPORTED


class CapabilityReport(BaseModel):
    urn: str
    status: CapabilityStatus
    data_type: DataType | None


class AccountReport(BaseModel):
    id: str
    name: str
    is_personal: bool
    is_read_only: bool
    capabilities: list[str]


class LimitsReport(BaseModel):
    max_objects_in_get: int
    max_concurrent_requests: int
    max_calls_in_request: int
    max_size_upload: int
    max_size_download: int | None


class DiscoveryReport(BaseModel):
    username: str
    capabilities: list[CapabilityReport]
    accounts: list[AccountReport]
    limits: LimitsReport


def _optional_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def discover_session(session: Session) -> DiscoveryReport:
    limits = session.limits
    core: Any = session.capabilities.get(CORE_URN) or {}
    return DiscoveryReport(
        username=session.username,
        capabilities=[
            CapabilityReport(urn=urn, status=status_for(urn), data_type=data_type_for(urn))
            for urn in session.capabilities
        ],
        accounts=[
            AccountReport(
                id=str(account.id),
                name=account.name,
                is_personal=account.is_personal,
                is_read_only=account.is_read_only,
                capabilities=list(account.account_capabilities),
            )
            for account in session.accounts.values()
        ],
        limits=LimitsReport(
            max_objects_in_get=limits.max_objects_in_get,
            max_concurrent_requests=limits.max_concurrent_requests,
            max_calls_in_request=limits.max_calls_in_request,
            max_size_upload=limits.max_size_upload,
            max_size_download=_optional_int(core.get("maxSizeDownload")),
        ),
    )
