from rich.console import Console
from rich.table import Table

from jmapvault.container_report import ContainerReport, TypeContainers
from jmapvault.tables import add_plain_row

# title, column, item noun; mailboxes also show a role and an email count
LABELS = {
    "mail": ("Mailboxes", "Mailbox", "email"),
    "contacts": ("Address books", "Address book", "contact"),
    "calendars": ("Calendars", "Calendar", "event"),
}


def render_container_report(report: ContainerReport, console: Console) -> None:
    for section in report.types:
        _render_type(section, console)


def _render_type(section: TypeContainers, console: Console) -> None:
    title, column, noun = LABELS[section.data_type]
    mail = section.data_type == "mail"
    several = len(section.accounts) > 1
    for account in section.accounts:
        columns = [column, *(["Role", "Emails"] if mail else []), "Backed up", "Excluded by"]
        table = Table(*columns, title=f"{title} of {account.account_id}" if several else title)
        for row in account.containers:
            counts = [row.role or "-", "-" if row.total is None else str(row.total)]
            add_plain_row(
                table,
                row.path,
                *(counts if mail else []),
                "yes" if row.backed_up else "no",
                row.excluded_by or "-",
            )
        console.print(table)
        for rule in account.unused_rules:
            console.print(
                f"warning: {account.account_id} {section.data_type}: {rule} matches nothing",
                markup=False,
                highlight=False,
            )
    if not section.accounts:
        console.print(f"No account with {section.data_type} to back up.")
    elif section.patterns or section.roles:
        console.print(
            f"An {noun} in an excluded {column.lower()} is still backed up if it is also "
            f"in one that is backed up.",
            markup=False,
            highlight=False,
        )
