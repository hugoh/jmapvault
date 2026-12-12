from jmap.aio import AsyncJMAPClient
from pydantic import BaseModel

from jmapvault.config import ProfileConfig
from jmapvault.engine import accounts_to_back_up
from jmapvault.mailbox_filter import MailboxFilter, entries_from_mailboxes
from jmapvault.syncers.mail import MailSyncer


class MailboxRow(BaseModel):
    id: str
    path: str
    role: str | None
    total_emails: int | None
    backed_up: bool
    excluded_by: str | None


class AccountMailboxes(BaseModel):
    account_id: str
    mailboxes: list[MailboxRow]
    unused_rules: list[str]


class MailboxReport(BaseModel):
    exclude_mailboxes: list[str]
    exclude_roles: list[str]
    accounts: list[AccountMailboxes]


async def mailbox_report(profile: ProfileConfig, client: AsyncJMAPClient) -> MailboxReport:
    """Every mailbox of the accounts a backup would cover, and whether it is excluded."""
    accounts = []
    for account_id in accounts_to_back_up(MailSyncer(), profile, client.session):
        response = await client.call("Mailbox/get", {"ids": None}, account_id=account_id)
        mailbox_filter = MailboxFilter(profile.mail, entries_from_mailboxes(response.items))
        rows = [
            MailboxRow(
                id=decision.mailbox.id,
                path=decision.path,
                role=decision.mailbox.role,
                total_emails=decision.mailbox.total_emails,
                backed_up=decision.included,
                excluded_by=decision.excluded_by,
            )
            for decision in mailbox_filter.decisions()
        ]
        accounts.append(
            AccountMailboxes(
                account_id=account_id, mailboxes=rows, unused_rules=mailbox_filter.unused_rules()
            )
        )
    return MailboxReport(
        exclude_mailboxes=profile.mail.exclude_mailboxes,
        exclude_roles=profile.mail.exclude_roles,
        accounts=accounts,
    )
