import pytest
from jmap.core.session import Session

from jmapvault.discovery import SUPPORTED_TYPES, CapabilityStatus, discover_session

MAIL = "urn:ietf:params:jmap:mail"
CORE = "urn:ietf:params:jmap:core"


def make_session(capabilities, accounts=None, primary=None):
    return Session.from_wire(
        {
            "capabilities": capabilities,
            "accounts": accounts
            or {
                "A1": {
                    "name": "alice@example.com",
                    "isPersonal": True,
                    "isReadOnly": False,
                    "accountCapabilities": {MAIL: {}},
                },
                "A2": {
                    "name": "shared@example.com",
                    "isPersonal": False,
                    "isReadOnly": True,
                    "accountCapabilities": {},
                },
            },
            "primaryAccounts": primary or {MAIL: "A1"},
            "username": "alice@example.com",
            "apiUrl": "https://mail.example.com/api",
            "downloadUrl": "https://mail.example.com/d",
            "uploadUrl": "https://mail.example.com/u",
            "eventSourceUrl": "https://mail.example.com/e",
            "state": "s",
        }
    )


def status_of(report, urn):
    return next(c for c in report.capabilities if c.urn == urn)


@pytest.mark.parametrize(
    ("urn", "status", "data_type"),
    [
        (MAIL, CapabilityStatus.SUPPORTED, "mail"),
        ("urn:ietf:params:jmap:contacts", CapabilityStatus.SUPPORTED, "contacts"),
        ("urn:ietf:params:jmap:calendars", CapabilityStatus.SUPPORTED_BETA, "calendars"),
        ("urn:ietf:params:jmap:sieve", CapabilityStatus.SUPPORTED, "sieve"),
        ("urn:ietf:params:jmap:submission", CapabilityStatus.SUPPORTED, "settings"),
        ("urn:ietf:params:jmap:vacationresponse", CapabilityStatus.SUPPORTED, "settings"),
        ("urn:ietf:params:jmap:quota", CapabilityStatus.INFORMATIONAL, None),
        ("urn:ietf:params:jmap:filenode", CapabilityStatus.NOT_SUPPORTED, None),
        ("urn:ietf:params:jmap:websocket", CapabilityStatus.NOT_APPLICABLE, None),
        (CORE, CapabilityStatus.NOT_APPLICABLE, None),
        ("urn:example:unknown", CapabilityStatus.NOT_SUPPORTED, None),
    ],
)
def test_capability_mapping(urn, status, data_type):
    report = discover_session(make_session({CORE: {}, urn: {}}))

    entry = status_of(report, urn)
    assert entry.status == status
    assert entry.data_type == data_type


def test_supported_types_table_maps_data_types_to_urns():
    assert set(SUPPORTED_TYPES) == {"mail", "contacts", "calendars", "sieve", "settings"}
    assert MAIL in SUPPORTED_TYPES["mail"]
    assert "urn:ietf:params:jmap:submission" in SUPPORTED_TYPES["settings"]


def test_accounts_list_capabilities_available():
    report = discover_session(make_session({CORE: {}, MAIL: {}}))

    first, second = report.accounts
    assert (first.id, first.name, first.is_personal, first.is_read_only) == (
        "A1",
        "alice@example.com",
        True,
        False,
    )
    assert first.capabilities == [MAIL]
    assert second.is_read_only
    assert second.capabilities == []


def test_limits_from_core_capability():
    core = {
        "maxObjectsInGet": 100,
        "maxConcurrentRequests": 8,
        "maxCallsInRequest": 32,
        "maxSizeDownload": 1234,
    }

    report = discover_session(make_session({CORE: core, MAIL: {}}))

    assert report.limits.max_objects_in_get == 100
    assert report.limits.max_concurrent_requests == 8
    assert report.limits.max_calls_in_request == 32
    assert report.limits.max_size_download == 1234


def test_limits_default_and_missing_download_size():
    report = discover_session(make_session({CORE: {}, MAIL: {}}))

    assert report.limits.max_objects_in_get == 500
    assert report.limits.max_size_download is None


def test_report_is_json_serialisable():
    report = discover_session(make_session({CORE: {}, MAIL: {}}))

    data = report.model_dump(mode="json")

    assert data["capabilities"][0]["status"] in {s.value for s in CapabilityStatus}
