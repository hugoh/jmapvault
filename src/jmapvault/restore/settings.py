import json
from pathlib import Path
from typing import Any

from jmapvault.restore.common import Conflict, RestoreError, Target
from jmapvault.store import Store
from jmapvault.syncers.settings import SUBMISSION, VACATION

# Each with its value when unset (RFC 8621 section 6).
IDENTITY_PROPERTIES = {
    "name": "",
    "replyTo": None,
    "bcc": None,
    "textSignature": "",
    "htmlSignature": "",
}
VACATION_TEXTS = ("subject", "textBody", "htmlBody")
VACATION_PROPERTIES = (*VACATION_TEXTS, "fromDate", "toDate")
SINGLETON = "singleton"


async def restore_settings(target: Target, destination: Path) -> None:
    """Restore identities and the vacation response; the server decides the other settings."""
    account = target.result.source_account
    if account is None:
        raise RestoreError("the backup holds no settings")
    offered = target.client.session.accounts[target.account_id].account_capabilities
    identities = _read(target, destination, account, "identities")
    if identities:
        if SUBMISSION in offered:
            await _restore_identities(target, identities)
        else:
            target.result.notes.append("identities not restored: the account offers none")
    vacation = _read(target, destination, account, "vacation")
    if vacation and any(vacation.get(key) for key in VACATION_TEXTS):
        if VACATION in offered:
            await _restore_vacation(target, vacation)
        else:
            target.result.notes.append("vacation response not restored: the account offers none")
    if masked := _read(target, destination, account, "maskedemail"):
        target.result.notes.append(
            f"{len(masked)} masked email(s) not restored: the server chooses their addresses"
        )


def _read(target: Target, destination: Path, account: str, name: str) -> Any:
    store = Store(destination)
    path = store.absolute(store.settings_path(account, name))
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        target.result.fail(name, error)
        return None


async def _restore_identities(target: Target, backed_up: list[dict[str, Any]]) -> None:
    result = target.result
    present = await target.get_all("Identity")
    creations: dict[str, dict[str, Any]] = {}
    patches: dict[str, tuple[str, dict[str, Any]]] = {}
    for identity in backed_up:
        wanted = {k: identity.get(k) or unset for k, unset in IDENTITY_PROPERTIES.items()}
        key = (identity.get("email"), identity.get("name") or "")
        same = next((r for r in present if (r.get("email"), r.get("name") or "") == key), None)
        if same is None:
            creations[identity["id"]] = {
                **{k: v for k, v in wanted.items() if v},
                "email": identity["email"],
            }
            continue
        patch = {k: v for k, v in wanted.items() if (same.get(k) or IDENTITY_PROPERTIES[k]) != v}
        if patch and target.options.conflict is Conflict.replace:
            patches[identity["id"]] = (same["id"], patch)
        else:
            result.skipped += 1
    if target.options.apply:

        def created(_item_id: str) -> None:
            result.created += 1

        def replaced(_item_id: str) -> None:
            result.replaced += 1

        await target.create("Identity/set", creations, created)
        await target.update("Identity/set", patches, replaced)
    else:
        result.created += len(creations)
        result.replaced += len(patches)


async def _restore_vacation(target: Target, backed_up: dict[str, Any]) -> None:
    result = target.result
    current = next(iter(await target.get_all("VacationResponse")), {})
    wanted = {key: backed_up.get(key) for key in VACATION_PROPERTIES}
    if all(current.get(key) == value for key, value in wanted.items()):
        result.skipped += 1
        return
    occupied = any(current.get(key) for key in VACATION_TEXTS)
    if occupied and target.options.conflict is not Conflict.replace:
        result.skipped += 1
        result.notes.append(
            "the account has another vacation response; --on-conflict replace overwrites it"
        )
        return

    def done(_item_id: str) -> None:
        result.replaced += 1
        result.notes.append("the vacation response is restored disabled")

    if not target.options.apply:
        done("vacation")
        return
    patch = {**wanted, "isEnabled": False}
    await target.update("VacationResponse/set", {"vacation": (SINGLETON, patch)}, done)
