from rich.console import Console
from rich.table import Table

from jmapvault.discovery import DiscoveryReport
from jmapvault.tables import add_plain_row


def render_report(report: DiscoveryReport, console: Console) -> None:
    capabilities = Table("Capability", "Status", "Data type", title="Capabilities")
    for capability in report.capabilities:
        add_plain_row(
            capabilities, capability.urn, capability.status.value, capability.data_type or "-"
        )

    accounts = Table("Id", "Name", "Kind", "Access", "Capabilities", title="Accounts")
    for account in report.accounts:
        add_plain_row(
            accounts,
            account.id,
            account.name,
            "personal" if account.is_personal else "shared",
            "read-only" if account.is_read_only else "read-write",
            "\n".join(account.capabilities),
        )

    limits = Table("Limit", "Value", title="Limits")
    add_plain_row(limits, "maxObjectsInGet", str(report.limits.max_objects_in_get))
    add_plain_row(limits, "maxConcurrentRequests", str(report.limits.max_concurrent_requests))
    add_plain_row(limits, "maxCallsInRequest", str(report.limits.max_calls_in_request))
    add_plain_row(limits, "maxSizeUpload", str(report.limits.max_size_upload))
    if report.limits.max_size_download is not None:
        add_plain_row(limits, "maxSizeDownload", str(report.limits.max_size_download))

    for table in (capabilities, accounts, limits):
        console.print(table)
