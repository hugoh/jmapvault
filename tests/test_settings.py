import json

import httpx
import pytest
import respx

from tests.fake_jmap import API_URL
from tests.fake_jmap_pim import MASKED_EMAIL, QUOTA, SUBMISSION, VACATION
from tests.mail_helpers import backup, make_profile, snapshot

pytestmark = pytest.mark.anyio


def profile_for(destination):
    return make_profile(destination, types=["settings"])


def seed(pim):
    pim.identities["A1"] = [
        {"id": "i2", "name": "Work", "email": "alice@work.test", "mayDelete": True},
        {"id": "i1", "name": "Alice", "email": "alice@example.com", "mayDelete": False},
    ]
    pim.vacation["A1"] = {
        "id": "singleton",
        "isEnabled": True,
        "subject": "Away",
        "textBody": "Back soon",
    }
    pim.quotas["A1"] = [
        {"id": "q1", "resourceType": "octets", "used": 10, "hardLimit": 100, "scope": "account"}
    ]


def read(destination, name):
    return json.loads((destination / f"^a1/settings/{name}.json").read_text())


async def test_settings_files_are_written(pim, destination):
    seed(pim)

    report = await backup(profile_for(destination))

    assert report.exit_code == 0
    assert report.stats["A1/settings"].new == 3
    assert [i["id"] for i in read(destination, "identities")] == ["i1", "i2"]
    assert read(destination, "vacation")["subject"] == "Away"
    assert read(destination, "quota")[0]["hardLimit"] == 100


async def test_unchanged_settings_are_not_rewritten(pim, destination):
    seed(pim)
    await backup(profile_for(destination))
    paths = sorted((destination / "^a1/settings").glob("*.json"))
    mtimes = {path: path.stat().st_mtime_ns for path in paths}

    report = await backup(profile_for(destination))

    assert report.stats["A1/settings"].new == 0
    assert report.stats["A1/settings"].updated == 0
    assert {path: path.stat().st_mtime_ns for path in paths} == mtimes


async def test_changed_setting_is_rewritten(pim, destination):
    seed(pim)
    await backup(profile_for(destination))
    pim.vacation["A1"]["isEnabled"] = False

    report = await backup(profile_for(destination))

    assert report.stats["A1/settings"].updated == 1
    assert read(destination, "vacation")["isEnabled"] is False


async def test_only_advertised_parts_are_fetched(pim, destination):
    seed(pim)
    del pim.accounts["A1"].capabilities[VACATION]
    del pim.accounts["A1"].capabilities[QUOTA]

    report = await backup(profile_for(destination))

    assert report.exit_code == 0
    assert (destination / "^a1/settings/identities.json").exists()
    assert not (destination / "^a1/settings/vacation.json").exists()
    assert not (destination / "^a1/settings/quota.json").exists()
    methods = pim.methods_called()
    assert "VacationResponse/get" not in methods
    assert "Quota/get" not in methods


async def test_one_failing_part_does_not_stop_the_others(pim, destination):
    seed(pim)
    pim.api_failures["VacationResponse/get"] = "serverFail"

    report = await backup(profile_for(destination))

    assert report.exit_code == 1
    assert report.stats["A1/settings"].errors == 1
    assert (destination / "^a1/settings/identities.json").exists()
    assert (destination / "^a1/settings/quota.json").exists()
    assert not (destination / "^a1/settings/vacation.json").exists()


async def test_dry_run_writes_nothing(pim, destination):
    seed(pim)

    report = await backup(profile_for(destination), dry_run=True)

    assert report.stats["A1/settings"].new == 3
    assert not destination.exists() or snapshot(destination) == {}


async def test_identities_not_fetched_when_submission_not_advertised(pim, destination):
    seed(pim)
    del pim.accounts["A1"].capabilities[SUBMISSION]

    report = await backup(profile_for(destination))

    assert report.stats["A1/settings"].new == 2
    assert not (destination / "^a1/settings/identities.json").exists()
    assert "Identity/get" not in pim.methods_called()


async def test_account_with_only_vacation_is_synced(pim, destination):
    seed(pim)
    del pim.accounts["A1"].capabilities[SUBMISSION]
    del pim.accounts["A1"].capabilities[QUOTA]

    report = await backup(profile_for(destination))

    assert report.exit_code == 0
    assert report.stats["A1/settings"].new == 1
    assert read(destination, "vacation")["subject"] == "Away"
    assert not (destination / "^a1/settings/identities.json").exists()
    assert not (destination / "^a1/settings/quota.json").exists()
    methods = pim.methods_called()
    assert "Identity/get" not in methods
    assert "Quota/get" not in methods


async def test_account_with_only_quota_is_synced(pim, destination):
    seed(pim)
    del pim.accounts["A1"].capabilities[SUBMISSION]
    del pim.accounts["A1"].capabilities[VACATION]

    report = await backup(profile_for(destination))

    assert report.stats["A1/settings"].new == 1
    assert read(destination, "quota")[0]["hardLimit"] == 100


async def test_skipped_when_no_settings_capability_is_advertised(pim, destination):
    seed(pim)
    for urn in (SUBMISSION, VACATION, QUOTA):
        del pim.accounts["A1"].capabilities[urn]

    report = await backup(profile_for(destination))

    assert "^a1/settings" not in report.stats


def seed_masked_emails(pim):
    pim.accounts["A1"].capabilities[MASKED_EMAIL] = {}
    pim.masked_emails["A1"] = [
        {"id": "m2", "email": "b@fastmail.com", "state": "enabled", "forDomain": "b.test"},
        {"id": "m1", "email": "a@fastmail.com", "state": "disabled", "forDomain": "a.test"},
    ]


async def test_masked_emails_are_written(pim, destination):
    seed(pim)
    seed_masked_emails(pim)

    report = await backup(profile_for(destination))

    assert report.exit_code == 0
    assert report.stats["A1/settings"].new == 4
    assert [m["id"] for m in read(destination, "maskedemail")] == ["m1", "m2"]
    assert read(destination, "maskedemail")[0]["state"] == "disabled"


async def test_masked_email_request_declares_its_capability(pim, destination):
    seed_masked_emails(pim)

    await backup(profile_for(destination))

    request = next(u for u in pim.using_seen if MASKED_EMAIL in u)
    assert "urn:ietf:params:jmap:core" in request


async def test_masked_emails_not_fetched_when_not_advertised(pim, destination):
    seed(pim)

    report = await backup(profile_for(destination))

    assert report.stats["A1/settings"].new == 3
    assert "MaskedEmail/get" not in pim.methods_called()
    assert not (destination / "^a1/settings/maskedemail.json").exists()


async def test_account_with_only_masked_email_is_synced(pim, destination):
    for urn in (SUBMISSION, VACATION, QUOTA):
        del pim.accounts["A1"].capabilities[urn]
    seed_masked_emails(pim)

    report = await backup(profile_for(destination))

    assert report.exit_code == 0
    assert report.stats["A1/settings"].new == 1


async def test_masked_email_failure_is_recorded(pim, destination):
    seed(pim)
    seed_masked_emails(pim)
    pim.api_failures["MaskedEmail/get"] = "serverFail"

    report = await backup(profile_for(destination))

    assert report.exit_code == 1
    assert report.stats["A1/settings"].errors == 1
    assert (destination / "^a1/settings/quota.json").exists()


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout("slow"),
        httpx.Response(200, text="<html>"),
        httpx.Response(200, json={"methodResponses": []}),
    ],
)
async def test_masked_email_failure_does_not_cost_the_other_settings(pim, destination, failure):
    seed(pim)
    pim.accounts["A1"].capabilities[MASKED_EMAIL] = {}

    def answer(request):
        if b"MaskedEmail/get" not in request.content:
            return pim._api_response(request)
        if isinstance(failure, Exception):
            raise failure
        return failure

    respx.post(API_URL).mock(side_effect=answer)
    report = await backup(profile_for(destination))

    assert report.exit_code == 1
    assert [e.message.split(":")[0] for e in report.errors] == ["MaskedEmail/get"]
    assert {"identities", "vacation", "quota"} == {
        path.stem for path in (destination / "^a1/settings").glob("*.json")
    }


async def test_an_unencodable_masked_email_does_not_cost_the_other_settings(
    pim, destination, monkeypatch
):
    seed(pim)
    seed_masked_emails(pim)

    async def surrogate(*args, **kwargs):
        return [{"id": "m1", "description": "\ud800"}]

    monkeypatch.setattr("jmapvault.syncers.settings.raw_call", surrogate)

    report = await backup(profile_for(destination))

    assert report.exit_code == 1
    assert [e.message.split(":")[0] for e in report.errors] == ["MaskedEmail/get"]
    assert report.stats["A1/settings"].new == 3
