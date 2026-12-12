from collections.abc import Sequence

from jmap.aio import AsyncJMAPClient
from jmap.core.ids import Id
from pydantic import BaseModel

from jmapvault.config import ProfileConfig
from jmapvault.container_filter import ContainerFilter, container_entries
from jmapvault.engine import accounts_to_back_up
from jmapvault.syncers.calendars import CalendarsSyncer
from jmapvault.syncers.contacts import ContactsSyncer
from jmapvault.syncers.exclusions import ContainerKind
from jmapvault.syncers.mail import MAIL_KIND, MailSyncer

EXCLUDABLE = {
    "mail": (MailSyncer(), MAIL_KIND),
    "contacts": (ContactsSyncer(), ContactsSyncer.kind),
    "calendars": (CalendarsSyncer(), CalendarsSyncer.kind),
}


class ContainerRow(BaseModel):
    id: str
    path: str
    role: str | None
    total: int | None
    backed_up: bool
    excluded_by: str | None


class AccountContainers(BaseModel):
    account_id: str
    containers: list[ContainerRow]
    unused_rules: list[str]


class TypeContainers(BaseModel):
    data_type: str
    patterns: list[str]
    roles: list[str]
    accounts: list[AccountContainers]


class ContainerReport(BaseModel):
    types: list[TypeContainers]


async def container_report(
    profile: ProfileConfig, client: AsyncJMAPClient, data_types: Sequence[str]
) -> ContainerReport:
    """Every container of each type and account a backup would cover, and its fate."""
    return ContainerReport(
        types=[await _type_report(profile, client, data_type) for data_type in data_types]
    )


async def _type_report(
    profile: ProfileConfig, client: AsyncJMAPClient, data_type: str
) -> TypeContainers:
    syncer, kind = EXCLUDABLE[data_type]
    patterns, roles = kind.rules(profile)
    accounts = [
        await _account_report(client, kind, account_id, patterns, roles)
        for account_id in accounts_to_back_up(syncer, profile, client.session)
    ]
    return TypeContainers(data_type=data_type, patterns=patterns, roles=roles, accounts=accounts)


async def _account_report(
    client: AsyncJMAPClient,
    kind: ContainerKind,
    account_id: Id,
    patterns: list[str],
    roles: list[str],
) -> AccountContainers:
    response = await client.call(f"{kind.container_type}/get", {"ids": None}, account_id=account_id)
    container_filter = ContainerFilter(
        patterns, roles, container_entries(response.items), hierarchical=kind.hierarchical
    )
    rows = [
        ContainerRow(
            id=decision.container.id,
            path=decision.path,
            role=decision.container.role,
            total=decision.container.total,
            backed_up=decision.included,
            excluded_by=decision.excluded_by,
        )
        for decision in container_filter.decisions()
    ]
    return AccountContainers(
        account_id=account_id, containers=rows, unused_rules=container_filter.unused_rules()
    )
