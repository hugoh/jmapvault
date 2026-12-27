"""Address book and calendar exclusions, run against both through one adapter."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest

from jmapvault.state import StateDB, state_db_path
from tests.mail_helpers import backup, make_profile

pytestmark = pytest.mark.anyio


@dataclass
class Kind:
    data_type: str
    object_type: str
    container_type: str
    membership: str
    section: str
    key: str
    export: str
    plural: str
    add_container: Callable[..., None]
    add_object: Callable[..., str]
    update_object: Callable[..., None]
    containers: Callable[[], list[dict[str, Any]]]
    objects: Callable[[], dict[str, dict[str, Any]]]


def contacts_kind(pim) -> Kind:
    return Kind(
        data_type="contacts",
        object_type="ContactCard",
        container_type="AddressBook",
        membership="addressBookIds",
        section="contacts",
        key="exclude_address_books",
        export="vcard",
        plural="address books",
        add_container=pim.add_address_book,
        add_object=lambda name, ids: pim.add_contact("A1", name, books=ids),
        update_object=lambda object_id, **f: pim.update_contact("A1", object_id, **f),
        containers=lambda: pim.address_books["A1"],
        objects=lambda: pim.cards["A1"],
    )


def calendars_kind(pim) -> Kind:
    return Kind(
        data_type="calendars",
        object_type="CalendarEvent",
        container_type="Calendar",
        membership="calendarIds",
        section="calendars",
        key="exclude_calendars",
        export="ics",
        plural="calendars",
        add_container=pim.add_calendar,
        add_object=lambda name, ids: pim.add_event("A1", name, calendars=ids),
        update_object=lambda object_id, **f: pim.update_event("A1", object_id, **f),
        containers=lambda: pim.calendars["A1"],
        objects=lambda: pim.events["A1"],
    )


@pytest.fixture(params=["contacts", "calendars"])
def kind(request, pim) -> Kind:
    made = contacts_kind(pim) if request.param == "contacts" else calendars_kind(pim)
    made.add_container("A1", "k1", "Personal")
    made.add_container("A1", "k2", "Shared with me")
    made.add_container("A1", "k3", "Shared with me")
    return made


def profile(destination, kind: Kind, *patterns, exports=None, **overrides):
    section: dict[str, Any] = {kind.key: list(patterns)}
    if exports is not None:
        section["exports"] = exports
    return make_profile(destination, types=[kind.data_type], **{kind.section: section}, **overrides)


def item(destination, kind: Kind, object_id):
    with StateDB(state_db_path(destination)) as db:
        return db.get_item("A1", kind.object_type, object_id)


def move(pim, kind: Kind, object_id, container_ids):
    kind.objects()[object_id][kind.membership] = dict.fromkeys(container_ids, True)
    pim.accounts["A1"].record(kind.object_type, "updated", object_id)


def rename(pim, kind: Kind, container_id, name):
    next(c for c in kind.containers() if c["id"] == container_id)["name"] = name
    pim.accounts["A1"].record(kind.container_type, "updated", container_id)


def stats(report, kind: Kind):
    return report.stats[f"A1/{kind.data_type}"]


async def test_objects_only_in_excluded_containers_are_not_written(pim, kind, destination):
    kept = kind.add_object("kept", ["k1"])
    skipped = kind.add_object("skipped", ["k2"])
    both = kind.add_object("both", ["k1", "k3"])

    report = await backup(profile(destination, kind, "Shared*"))

    assert report.exit_code == 0, report.errors
    assert (stats(report, kind).new, stats(report, kind).excluded) == (2, 1)
    assert item(destination, kind, kept) is not None
    assert item(destination, kind, both) is not None
    assert item(destination, kind, skipped) is None
    assert not list(destination.rglob(f"{skipped}.*"))


async def test_a_dry_run_counts_skipped_objects(pim, kind, destination):
    kind.add_object("kept", ["k1"])
    kind.add_object("skipped", ["k2"])

    report = await backup(profile(destination, kind, "Shared*"), dry_run=True)

    assert report.plan == [
        f"A1 {kind.data_type}: 1 new, 0 updated, 0 deleted, "
        f"1 skipped (excluded {kind.plural}), 2 {kind.plural} excluded"
    ]


async def test_an_id_singles_out_one_of_two_containers_with_the_same_name(pim, kind, destination):
    in_k2 = kind.add_object("in k2", ["k2"])
    in_k3 = kind.add_object("in k3", ["k3"])

    await backup(profile(destination, kind, "k3"))

    assert item(destination, kind, in_k2) is not None
    assert item(destination, kind, in_k3) is None


async def test_an_object_moved_out_of_an_excluded_container_is_written(pim, kind, destination):
    object_id = kind.add_object("later", ["k2"])
    excluded = profile(destination, kind, "Shared*")
    await backup(excluded)
    move(pim, kind, object_id, ["k1"])

    report = await backup(excluded)

    assert stats(report, kind).new == 1
    assert item(destination, kind, object_id).path.endswith(f"/k1/{object_id}.json")


async def test_without_allow_delete_excluded_stored_objects_are_kept_and_frozen(
    pim, kind, destination
):
    object_id = kind.add_object("old", ["k2"])
    await backup(profile(destination, kind))
    before = item(destination, kind, object_id)
    kind.update_object(object_id, title="changed", name={"full": "changed"})

    report = await backup(profile(destination, kind, "Shared*"))

    after = item(destination, kind, object_id)
    assert stats(report, kind).excluded == 0
    assert after.deleted_at is None
    assert after.sha256 == before.sha256
    assert all((destination / path).exists() for path in after.meta["files"])
    assert not list(destination.rglob(".trash/**/*.json"))


async def test_with_allow_delete_excluded_objects_go_after_the_grace_period(pim, kind, destination):
    object_id = kind.add_object("old", ["k2"])
    await backup(profile(destination, kind))
    files = item(destination, kind, object_id).meta["files"]

    report = await backup(profile(destination, kind, "Shared*", allow_delete=True))

    assert stats(report, kind).excluded == 1
    assert item(destination, kind, object_id).deleted_at is not None
    assert all((destination / path).exists() for path in files)

    await backup(profile(destination, kind, "Shared*", allow_delete=True, delete_grace_days=0))

    assert item(destination, kind, object_id) is None
    assert not any((destination / path).exists() for path in files)


async def test_removing_an_exclusion_lists_everything_and_writes_what_was_skipped(
    pim, kind, destination
):
    object_id = kind.add_object("skipped", ["k2"])
    await backup(profile(destination, kind, "Shared*"))
    pim.api_calls.clear()

    report = await backup(profile(destination, kind))

    assert f"{kind.object_type}/query" in pim.methods_called()
    assert stats(report, kind).new == 1
    assert item(destination, kind, object_id) is not None
    pim.api_calls.clear()

    await backup(profile(destination, kind))

    assert f"{kind.object_type}/query" not in pim.methods_called()


async def test_renaming_an_excluded_container_so_it_no_longer_matches_writes_its_objects(
    pim, kind, destination
):
    object_id = kind.add_object("skipped", ["k2"])
    excluded = profile(destination, kind, "Shared*")
    await backup(excluded)
    rename(pim, kind, "k2", "Family")

    report = await backup(excluded)

    assert stats(report, kind).new == 1
    assert item(destination, kind, object_id) is not None


async def test_turning_an_export_on_does_not_refetch_excluded_objects(pim, kind, destination):
    object_id = kind.add_object("old", ["k2"])
    await backup(profile(destination, kind, exports=[]))
    pim.api_calls.clear()

    await backup(profile(destination, kind, "Shared*", exports=[kind.export]))

    fetched = [
        args.get("ids")
        for name, args in pim.api_calls
        if name == f"{kind.object_type}/get" and args.get("ids")
    ]
    assert object_id not in [i for ids in fetched for i in ids]
    assert item(destination, kind, object_id).meta["files"] == [
        item(destination, kind, object_id).path
    ]


@pytest.mark.parametrize("file_lost", [False, True])
async def test_with_allow_delete_an_object_moved_into_an_excluded_container_goes(
    pim, kind, destination, file_lost
):
    object_id = kind.add_object("old", ["k1"])
    excluding = profile(destination, kind, "Shared*", allow_delete=True)
    await backup(excluding)
    if file_lost:
        (destination / item(destination, kind, object_id).path).unlink()
    move(pim, kind, object_id, ["k2"])

    report = await backup(excluding)

    assert stats(report, kind).excluded == 1
    assert item(destination, kind, object_id).deleted_at is not None


async def test_without_allow_delete_an_object_moved_into_an_excluded_container_stays(
    pim, kind, destination
):
    object_id = kind.add_object("old", ["k1"])
    excluding = profile(destination, kind, "Shared*")
    await backup(excluding)
    before = item(destination, kind, object_id)
    move(pim, kind, object_id, ["k2"])

    await backup(excluding)

    after = item(destination, kind, object_id)
    assert after.deleted_at is None
    assert (after.path, after.sha256) == (before.path, before.sha256)
    assert after.meta == {**before.meta, kind.membership: ["k2"]}
    assert all((destination / path).exists() for path in after.meta["files"])
