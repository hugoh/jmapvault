from pathlib import Path

import pytest

from jmapvault.config import MailConfig, ProfileConfig, parse_config
from jmapvault.errors import ConfigError
from jmapvault.mailbox_filter import MailboxEntry, MailboxFilter

MAILBOXES = [
    MailboxEntry("inbox", "Inbox", None, "inbox"),
    MailboxEntry("junk", "Spam", None, "junk"),
    MailboxEntry("junk-old", "Old", "junk", None),
    MailboxEntry("archive", "Archive", None, "archive"),
    MailboxEntry("a2020", "2020", "archive", None),
    MailboxEntry("a2020q1", "Q1", "a2020", None),
    MailboxEntry("lists", "Lists", None, None),
    MailboxEntry("rust", "rust-lang", "lists", None),
    MailboxEntry("py", "python", "lists", None),
]


def make_filter(patterns=(), roles=()) -> MailboxFilter:
    return MailboxFilter(
        MailConfig(exclude_mailboxes=list(patterns), exclude_roles=list(roles)), MAILBOXES
    )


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
    decisions = {d.mailbox.id: d for d in mailbox_filter.decisions()}
    assert decisions["junk-old"].path == "Spam/Old"
    assert decisions["junk-old"].excluded_by == "role junk"


def test_a_folder_named_like_a_role_is_not_a_role():
    mailboxes = [MailboxEntry("x", "junk", None, None), MailboxEntry("y", "Spam", None, "junk")]
    by_role = MailboxFilter(MailConfig(exclude_roles=["junk"]), mailboxes)
    by_name = MailboxFilter(MailConfig(exclude_mailboxes=["junk"]), mailboxes)

    assert by_role.excluded_ids == {"y"}
    assert by_name.excluded_ids == {"x"}


def test_an_email_is_excluded_only_when_all_its_mailboxes_are():
    mailbox_filter = make_filter(["Archive"], ["junk"])

    assert mailbox_filter.excludes_email({"archive": True})
    assert mailbox_filter.excludes_email({"archive": True, "junk": True})
    assert not mailbox_filter.excludes_email({"archive": True, "inbox": True})
    assert not mailbox_filter.excludes_email({"archive": False, "inbox": True})
    assert not mailbox_filter.excludes_email({"unknown": True})
    assert not mailbox_filter.excludes_email({})
    assert not mailbox_filter.excludes_email(None)


def test_unused_rules_are_reported_even_when_another_rule_also_matches():
    mailbox_filter = make_filter(["Spam", "Archiv", "Archive/2020"], ["junk", "trash"])

    assert mailbox_filter.unused_rules() == ["pattern 'Archiv'", "role trash"]


def test_decisions_name_the_first_matching_rule_roles_first():
    decisions = {d.mailbox.id: d for d in make_filter(["Spam"], ["junk"]).decisions()}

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


def test_config_rejects_empty_roles():
    with pytest.raises(ConfigError, match="roles must not be empty"):
        parse_config(profile(exclude_roles=[" "]), Path("x.toml"))
