import logging

import pytest

from jmapvault.config import ProfileConfig
from tests.fake_jmap import CONTACTS
from tests.mail_helpers import backup, make_profile

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def propagated_logs(monkeypatch):
    monkeypatch.setattr(logging.getLogger("jmapvault"), "propagate", True)


def skipped(caplog):
    return [r.levelno for r in caplog.records if "contacts: not offered" in r.getMessage()]


async def test_listed_type_the_server_lacks_is_a_warning(server, destination, caplog):
    report = await backup(make_profile(destination, types=["mail", "contacts"]))

    assert report.exit_code == 0
    assert skipped(caplog) == [logging.WARNING]


async def test_default_type_the_server_lacks_is_an_info_line(server, destination, caplog):
    caplog.set_level(logging.INFO, "jmapvault")
    values = make_profile(destination).model_dump(exclude={"types"}, exclude_unset=True)

    report = await backup(ProfileConfig.model_validate(values))

    assert report.exit_code == 0
    assert skipped(caplog) == [logging.INFO]


@pytest.mark.parametrize("accounts", ["primary", "all", ["A1"]])
@pytest.mark.parametrize("still_primary", [True, False])
async def test_losing_a_backed_up_type_is_an_error(
    pim, destination, accounts, still_primary, monkeypatch
):
    pim.add_address_book("A1", "ab1", "Personal")
    pim.add_contact("A1", "Ada")
    profile = make_profile(destination, types=["mail", "contacts"], accounts=accounts)
    assert (await backup(profile)).exit_code == 0

    del pim.accounts["A1"].capabilities[CONTACTS]
    if not still_primary:
        session = pim.session()
        del session["primaryAccounts"][CONTACTS]
        monkeypatch.setattr(pim, "session", lambda: session)
    report = await backup(profile)

    assert report.exit_code == 1
    assert [(e.account, e.data_type) for e in report.errors] == [("A1", "contacts")]
    assert "no longer offered" in report.errors[0].message


async def test_an_account_gone_from_the_session_is_an_error_with_all_accounts(server, destination):
    server.add_email("A1", b"one\r\n")
    server.add_email("A2", b"two\r\n")
    everything = make_profile(destination, accounts="all")
    assert (await backup(everything)).exit_code == 0

    del server.accounts["A2"]
    report = await backup(everything)

    assert report.exit_code == 1
    assert [(e.account, e.data_type) for e in report.errors] == [("A2", "mail")]
    assert "no longer in the session" in report.errors[0].message
    assert (await backup(make_profile(destination, accounts=["A1"]))).exit_code == 0
