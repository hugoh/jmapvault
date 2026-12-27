from dataclasses import dataclass, field
from typing import Any

from jmap.core.errors import JMAPError

from jmapvault.discovery import MASKED_EMAIL
from jmapvault.engine import Plan, SyncContext, describe_error
from jmapvault.errors import reraise_if_authentication_failure
from jmapvault.rawcall import raw_call
from jmapvault.store import json_bytes, write_bytes_if_changed

SUBMISSION = "urn:ietf:params:jmap:submission"
VACATION = "urn:ietf:params:jmap:vacationresponse"
QUOTA = "urn:ietf:params:jmap:quota"


@dataclass
class SettingsPlan(Plan):
    files: dict[str, bytes] = field(default_factory=dict)
    changed: list[str] = field(default_factory=list)


class SettingsSyncer:
    """Identities, vacation, quotas and masked emails: small, so fetched in full every run.

    Runs for an account advertising any of submission, vacationresponse, quota or Fastmail
    maskedemail, and fetches each part only when its own capability is advertised.
    """

    data_type = "settings"
    object_type = None
    capabilities = (SUBMISSION, VACATION, QUOTA, MASKED_EMAIL)

    async def plan(self, ctx: SyncContext) -> SettingsPlan:
        plan = SettingsPlan(count=0, summary="")
        fetches = [("identities", "Identity/get", SUBMISSION)]
        fetches.append(("vacation", "VacationResponse/get", VACATION))
        fetches.append(("quota", "Quota/get", QUOTA))
        fetches.append(("maskedemail", "MaskedEmail/get", MASKED_EMAIL))
        for name, method, urn in fetches:
            if not self._advertised(ctx, urn):
                continue
            try:
                if urn == MASKED_EMAIL:
                    rows = sorted(
                        await raw_call(
                            ctx.client,
                            method,
                            {"ids": None},
                            capability=urn,
                            account_id=ctx.account_id,
                        ),
                        key=_row_id,
                    )
                else:
                    response = await ctx.client.call(
                        method, {"ids": None}, account_id=ctx.account_id
                    )
                    rows = sorted((item.to_wire() for item in response.items), key=_row_id)
            except JMAPError as error:
                reraise_if_authentication_failure(error)
                ctx.record_error(f"{method}: {describe_error(error)}")
                continue
            value: Any = (rows[0] if rows else None) if name == "vacation" else rows
            if value is None:
                continue
            try:
                plan.files[name] = json_bytes(value)
            except UnicodeEncodeError as error:  # an unpaired surrogate, from raw_call
                ctx.record_error(f"{method}: {describe_error(error)}")
        plan.changed = [name for name, data in plan.files.items() if self._differs(ctx, name, data)]
        plan.count = len(plan.changed)
        plan.summary = f"{plan.count} settings files to write"
        return plan

    @staticmethod
    def _advertised(ctx: SyncContext, urn: str) -> bool:
        session = ctx.client.session
        return urn in session.accounts[ctx.account_id].account_capabilities

    @staticmethod
    def _differs(ctx: SyncContext, name: str, data: bytes) -> bool:
        path = ctx.store.absolute(ctx.store.settings_path(ctx.account_id, name))
        return not path.exists() or path.read_bytes() != data

    async def apply(self, ctx: SyncContext, plan: Plan) -> None:
        assert isinstance(plan, SettingsPlan)
        for name in plan.changed:
            path = ctx.store.absolute(ctx.store.settings_path(ctx.account_id, name))
            existed = path.exists()
            try:
                write_bytes_if_changed(path, plan.files[name])
            except OSError as error:
                ctx.record_error(describe_error(error), item_id=name)
                continue
            if existed:
                ctx.stats.updated += 1
            else:
                ctx.stats.new += 1


def _row_id(row: dict[str, Any]) -> str:
    return str(row.get("id", ""))
