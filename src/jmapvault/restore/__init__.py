"""Writing a backup back to a server; see *Restore* in DESIGN.md."""

from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from functools import partial
from pathlib import Path

import anyio
from jmap.aio import AsyncJMAPClient
from jmap.core.errors import JMAPError

from jmapvault.config import ProfileConfig
from jmapvault.engine import Reporter, describe_error
from jmapvault.errors import AuthenticationFailed, authentication_failure
from jmapvault.export.common import choose_account
from jmapvault.restore.common import (
    Conflict,
    RestoreError,
    RestoreOptions,
    RestoreResult,
    Target,
    choose_target_account,
    read_backup,
)
from jmapvault.restore.mail import restore_mail
from jmapvault.restore.objects import CALENDARS, CONTACTS, restore_objects
from jmapvault.restore.settings import restore_settings
from jmapvault.restore.sieve import restore_sieve
from jmapvault.state import Item
from jmapvault.store import Store, decode_component
from jmapvault.syncers import default_syncers
from jmapvault.syncers.settings import VACATION

__all__ = ["Conflict", "RestoreError", "RestoreOptions", "RestoreResult", "run_restore"]

ItemRestore = Callable[[Target, Path, list[Item]], Awaitable[None]]
ITEM_RESTORES: Mapping[str, ItemRestore] = {
    "mail": restore_mail,
    "contacts": partial(restore_objects, kind=CONTACTS),
    "calendars": partial(restore_objects, kind=CALENDARS),
    "sieve": restore_sieve,
}
SETTINGS = "settings"


async def run_restore(
    destination: Path,
    data_type: str,
    profile: ProfileConfig,
    client: AsyncJMAPClient,
    options: RestoreOptions,
    reporter: Reporter,
) -> RestoreResult:
    """Restore one data type from ``destination`` to the account ``client`` is logged in to.

    Problems before the first request raise; later ones end up in the result, so what was
    done is always reported.
    """
    items = read_backup(destination)
    _ = options.into_path  # refuse a malformed one before connecting to anything
    source, sources = _source_account(destination, items, data_type, options.account)
    syncer = default_syncers()[data_type]
    session = client.session
    offered = [
        urn
        for urn in syncer.capabilities
        if any(urn in account.account_capabilities for account in session.accounts.values())
    ]
    capability = offered[0] if offered else syncer.capabilities[0]
    if data_type == SETTINGS and VACATION in offered and capability not in session.primary_accounts:
        capability = VACATION
    account_id = choose_target_account(
        client, profile, destination, capability, sources, source, options.to_account
    )
    result = RestoreResult(
        data_type=data_type,
        source_account=source,
        target_account=account_id,
        target_name=session.accounts[account_id].name or "",
        applied=options.apply,
    )
    parallel = min(profile.concurrency, session.limits.max_concurrent_upload)
    target = Target(
        client=client,
        profile=profile,
        account_id=account_id,
        reporter=reporter,
        limiter=anyio.CapacityLimiter(max(1, parallel)),
        options=options,
        result=result,
    )
    try:
        if data_type == SETTINGS:
            await restore_settings(target, destination)
        else:
            mine = [item for item in items if item.account_id == source]
            await ITEM_RESTORES[data_type](target, destination, mine)
    except (RestoreError, JMAPError, AuthenticationFailed) as error:
        failure = authentication_failure(error)
        if failure is not None or isinstance(error, RestoreError):
            result.fatal = str(failure or error)
        else:
            result.fatal = describe_error(error)
    return result


def _account_directories(destination: Path) -> set[str]:
    """Accounts with settings: those are files only, not items of ``state.db``."""
    accounts: set[str] = set()
    for directory in destination.glob("*/settings"):
        with suppress(ValueError):
            accounts.add(decode_component(directory.parent.name))
    return accounts


def _source_account(
    destination: Path, items: list[Item], data_type: str, requested: str | None
) -> tuple[str | None, set[str]]:
    """The account to restore from, and every account the backup holds."""
    known = {item.account_id for item in items} | _account_directories(destination)
    if data_type != SETTINGS:
        object_type = default_syncers()[data_type].object_type
        assert object_type is not None
        source = choose_account(items, object_type, requested)
        if source is None:
            raise RestoreError(f"the backup holds no {data_type}")
        return source, known
    store = Store(destination)
    holding = sorted(
        account
        for account in known
        if store.absolute(store.settings_path(account, "identities")).exists()
        or store.absolute(store.settings_path(account, "vacation")).exists()
    )
    if requested is not None:
        if requested not in holding:
            raise RestoreError(f"no settings of account {requested!r} in the backup")
        return requested, known
    if len(holding) != 1:
        raise RestoreError(
            f"several accounts have settings ({', '.join(holding)}); pass --account"
            if holding
            else "the backup holds no settings"
        )
    return holding[0], known
