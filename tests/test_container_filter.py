from pathlib import Path

import pytest

from jmapvault.config import ProfileConfig, parse_config
from jmapvault.container_filter import ContainerEntry, ContainerFilter
from jmapvault.errors import ConfigError

MAILBOXES = [
    ContainerEntry("inbox", "Inbox", None, "inbox"),
    ContainerEntry("junk", "Spam", None, "junk"),
    ContainerEntry("junk-old", "Old", "junk", None),
    ContainerEntry("archive", "Archive", None, "archive"),
    ContainerEntry("a2020", "2020", "archive", None),
    ContainerEntry("a2020q1", "Q1", "a2020", None),
    ContainerEntry("lists", "Lists", None, None),
    ContainerEntry("rust", "rust-lang", "lists", None),
    ContainerEntry("py", "python", "lists", None),
]


def make_filter(patterns=(), roles=()) -> ContainerFilter:
    return ContainerFilter(patterns, roles, MAILBOXES, hierarchical=True)


def test_nothing_is_excluded_by_default():
    mailbox_filter = make_filter()

    assert not mailbox_filter.active
    assert mailbox_filter.excluded_ids == set()
    assert all(d.included for d in mailbox_filter.decisions())


def test_a_pattern_excludes_the_mailbox_and_its_subfolders():
    assert make_filter(["Archive"]).excluded_ids == {"archive", "a2020", "a2020q1"}
    assert make_filter(["Archive/2020"]).excluded_ids == {"a2020", "a2020q1"}


def test_a_wildcard_matches_within_one_segment():
    assert make_filter(["Lists/*"]).excluded_ids == {"rust", "py"}
    assert make_filter(["Lists/r*"]).excluded_ids == {"rust"}
    assert make_filter(["*/2020"]).excluded_ids == {"a2020", "a2020q1"}
    assert make_filter(["*2020"]).excluded_ids == set()
    assert make_filter(["Arch?ve/[12]*"]).excluded_ids == {"a2020", "a2020q1"}


def test_patterns_are_case_sensitive():
    assert make_filter(["archive"]).excluded_ids == set()


def test_a_role_excludes_the_mailbox_and_its_subfolders():
    mailbox_filter = make_filter(roles=["junk"])

    assert mailbox_filter.excluded_ids == {"junk", "junk-old"}
    decisions = {d.container.id: d for d in mailbox_filter.decisions()}
    assert decisions["junk-old"].path == "Spam/Old"
    assert decisions["junk-old"].excluded_by == "role junk"


def test_a_folder_named_like_a_role_is_not_a_role():
    mailboxes = [ContainerEntry("x", "junk", None, None), ContainerEntry("y", "Spam", None, "junk")]
    by_role = ContainerFilter([], ["junk"], mailboxes, hierarchical=True)
    by_name = ContainerFilter(["junk"], [], mailboxes, hierarchical=True)

    assert by_role.excluded_ids == {"y"}
    assert by_name.excluded_ids == {"x"}


def test_an_email_is_excluded_only_when_all_its_mailboxes_are():
    mailbox_filter = make_filter(["Archive"], ["junk"])

    assert mailbox_filter.excludes({"archive": True})
    assert mailbox_filter.excludes({"archive": True, "junk": True})
    assert not mailbox_filter.excludes({"archive": True, "inbox": True})
    assert not mailbox_filter.excludes({"archive": False, "inbox": True})
    assert not mailbox_filter.excludes({"unknown": True})
    assert not mailbox_filter.excludes({})
    assert not mailbox_filter.excludes(None)


def test_mailbox_ids_are_not_patterns():
    assert make_filter(["a2020"]).excluded_ids == set()


def test_membership_can_be_a_list_of_ids():
    mailbox_filter = make_filter(["Archive"])

    assert mailbox_filter.excludes(["archive", "a2020"])
    assert not mailbox_filter.excludes(["archive", "inbox"])
    assert not mailbox_filter.excludes([])


BOOKS = [
    ContainerEntry("ab1", "Personal"),
    ContainerEntry("ab2", "Work/Clients"),
    ContainerEntry("ab3", "Work"),
    ContainerEntry("ab4", "Work"),
]


def test_flat_containers_match_the_whole_name():
    def flat(*patterns):
        return ContainerFilter(patterns, [], BOOKS, hierarchical=False).excluded_ids

    assert flat("Work") == {"ab3", "ab4"}
    assert flat("Work*") == {"ab2", "ab3", "ab4"}
    assert flat("Work/*") == {"ab2"}
    assert flat("ab4") == {"ab4"}
    assert flat("work") == set()


def test_unused_rules_are_reported_even_when_another_rule_also_matches():
    mailbox_filter = make_filter(["Spam", "Archives", "Archive/2020"], ["junk", "trash"])

    assert mailbox_filter.unused_rules() == ["pattern 'Archives'", "role trash"]


def test_decisions_name_the_first_matching_rule_roles_first():
    decisions = {d.container.id: d for d in make_filter(["Spam"], ["junk"]).decisions()}

    assert decisions["junk"].excluded_by == "role junk"
    assert decisions["inbox"].excluded_by is None


def profile(**mail):
    return {"profiles": {"p": {"user": "a@example.com", "destination": "/b", "mail": mail}}}


def test_config_normalizes_roles():
    config = parse_config(profile(exclude_roles=[" Junk ", "trash"]), Path("x.toml"))

    assert config.profiles["p"].mail.exclude_roles == ["junk", "trash"]
    assert ProfileConfig.model_validate(profile()["profiles"]["p"]).mail.exclude_mailboxes == []


@pytest.mark.parametrize("pattern", ["", "Archive/", "/Archive", "A//B"])
def test_config_rejects_empty_path_segments(pattern):
    with pytest.raises(ConfigError, match="empty path segment"):
        parse_config(profile(exclude_mailboxes=[pattern]), Path("x.toml"))


@pytest.mark.parametrize(
    ("section", "key"), [("contacts", "exclude_address_books"), ("calendars", "exclude_calendars")]
)
def test_config_accepts_flat_exclusions_and_rejects_empty_ones(section, key):
    values = {"user": "a@example.com", "destination": "/b", section: {key: ["Work"]}}
    parsed = parse_config({"profiles": {"p": values}}, Path("x.toml"))
    assert getattr(getattr(parsed.profiles["p"], section), key) == ["Work"]

    values[section] = {key: [""]}
    with pytest.raises(ConfigError, match="must not be empty"):
        parse_config({"profiles": {"p": values}}, Path("x.toml"))


def test_config_rejects_empty_roles():
    with pytest.raises(ConfigError, match="roles must not be empty"):
        parse_config(profile(exclude_roles=[" "]), Path("x.toml"))
