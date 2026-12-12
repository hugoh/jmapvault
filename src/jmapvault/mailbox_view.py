from rich.console import Console
from rich.table import Table

from jmapvault.mailbox_report import MailboxReport


def render_mailbox_report(report: MailboxReport, console: Console) -> None:
    several = len(report.accounts) > 1
    for account in report.accounts:
        title = f"Mailboxes of {account.account_id}" if several else "Mailboxes"
        table = Table("Mailbox", "Role", "Emails", "Backed up", "Excluded by", title=title)
        for row in account.mailboxes:
            table.add_row(
                row.path,
                row.role or "-",
                "-" if row.total_emails is None else str(row.total_emails),
                "yes" if row.backed_up else "no",
                row.excluded_by or "-",
            )
        console.print(table)
        for rule in account.unused_rules:
            console.print(
                f"warning: {account.account_id}: {rule} matches no mailbox",
                markup=False,
                highlight=False,
            )
    if not report.accounts:
        console.print("No account with mail to back up.")
    elif report.exclude_mailboxes or report.exclude_roles:
        console.print(
            "An email in an excluded mailbox is still backed up if it is also in a "
            "mailbox that is backed up.",
            markup=False,
            highlight=False,
        )
