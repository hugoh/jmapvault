from rich.console import Console
from rich.table import Table

from jmapvault.discovery import DiscoveryReport


def render_report(report: DiscoveryReport, console: Console) -> None:
    capabilities = Table("Capability", "Status", "Data type", title="Capabilities")
    for capability in report.capabilities:
        capabilities.add_row(capability.urn, capability.status.value, capability.data_type or "-")

    accounts = Table("Id", "Name", "Kind", "Access", "Capabilities", title="Accounts")
    for account in report.accounts:
        accounts.add_row(
            account.id,
            account.name,
            "personal" if account.is_personal else "shared",
            "read-only" if account.is_read_only else "read-write",
            "\n".join(account.capabilities),
        )

    limits = Table("Limit", "Value", title="Limits")
    limits.add_row("maxObjectsInGet", str(report.limits.max_objects_in_get))
    limits.add_row("maxConcurrentRequests", str(report.limits.max_concurrent_requests))
    limits.add_row("maxCallsInRequest", str(report.limits.max_calls_in_request))
    limits.add_row("maxSizeUpload", str(report.limits.max_size_upload))
    if report.limits.max_size_download is not None:
        limits.add_row("maxSizeDownload", str(report.limits.max_size_download))

    for table in (capabilities, accounts, limits):
        console.print(table)
