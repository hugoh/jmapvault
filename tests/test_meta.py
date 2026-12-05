import tomllib

import pytest

from jmapvault.errors import ConfigError
from jmapvault.meta import FORMAT_VERSION, ensure_meta


def read_meta(destination):
    return tomllib.loads((destination / ".jmapvault" / "meta.toml").read_text())


def test_creates_meta_with_identity_and_version(tmp_path):
    ensure_meta(tmp_path, server="https://mail.example.com", user="a@b.c")

    meta = read_meta(tmp_path)
    assert meta["server"] == "https://mail.example.com"
    assert meta["user"] == "a@b.c"
    assert meta["format_version"] == FORMAT_VERSION == 1
    assert meta["created_at"]


def test_matching_meta_is_left_untouched(tmp_path):
    ensure_meta(tmp_path, server="https://mail.example.com", user="a@b.c")
    before = (tmp_path / ".jmapvault" / "meta.toml").read_text()

    ensure_meta(tmp_path, server="https://mail.example.com", user="a@b.c")

    assert (tmp_path / ".jmapvault" / "meta.toml").read_text() == before


@pytest.mark.parametrize(
    ("server", "user"),
    [("https://other.example.com", "a@b.c"), ("https://mail.example.com", "z@b.c")],
)
def test_different_identity_is_refused(tmp_path, server, user):
    ensure_meta(tmp_path, server="https://mail.example.com", user="a@b.c")

    with pytest.raises(ConfigError, match="different"):
        ensure_meta(tmp_path, server=server, user=user)


def test_discovered_server_matches_any_recorded_server(tmp_path):
    ensure_meta(tmp_path, server="https://mail.example.com", user="a@b.c")

    ensure_meta(tmp_path, server=None, user="a@b.c")


def test_meta_write_leaves_no_temp_files(tmp_path):
    ensure_meta(tmp_path, server=None, user="a@b.c")

    assert [p.name for p in (tmp_path / ".jmapvault").iterdir()] == ["meta.toml"]
