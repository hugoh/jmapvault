from jmapvault.changes import ChangeSet


def merged(*pages: tuple[list[str], list[str], list[str]]) -> ChangeSet:
    changes = ChangeSet(new_state="s0")
    for number, (created, updated, destroyed) in enumerate(pages, start=1):
        changes.absorb(created, updated, destroyed, f"s{number}")
    return changes


def test_created_then_updated_stays_created():
    changes = merged((["a"], [], []), ([], ["a"], []))
    assert (list(changes.created), list(changes.updated)) == (["a"], [])


def test_updated_then_destroyed_is_destroyed():
    changes = merged(([], ["a"], []), ([], [], ["a"]))
    assert (list(changes.updated), list(changes.destroyed)) == ([], ["a"])


def test_created_then_destroyed_is_kept_as_destroyed():
    changes = merged((["a"], [], []), ([], [], ["a"]))
    assert (list(changes.created), list(changes.destroyed)) == ([], ["a"])


def test_destroyed_then_created_again_is_only_created():
    changes = merged(([], [], ["a"]), (["a"], [], []))
    assert (list(changes.created), list(changes.destroyed)) == (["a"], [])


def test_destroyed_then_updated_is_no_longer_destroyed():
    changes = merged(([], [], ["a"]), ([], ["a"], []))
    assert (list(changes.updated), list(changes.destroyed)) == (["a"], [])


def test_new_state_is_the_last_page():
    assert merged(([], [], []), ([], [], [])).new_state == "s2"
