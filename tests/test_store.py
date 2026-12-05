import hashlib
import json
from pathlib import Path

import pytest

from jmapvault import store
from jmapvault.store import (
    Store,
    atomic_write_bytes,
    decode_component,
    encode_component,
    validate_component,
)


def test_put_blob_content_addressed_and_idempotent(tmp_path: Path):
    vault = Store(tmp_path)
    data = b"Subject: hi\r\n\r\nbody"
    digest, relpath = vault.put_blob("a1", data, compress=False)
    assert digest == hashlib.sha256(data).hexdigest()
    assert relpath == f"a1/mail/objects/{digest[:2]}/{digest[2:4]}/{digest}.eml"
    assert (tmp_path / relpath).read_bytes() == data
    mtime = (tmp_path / relpath).stat().st_mtime_ns
    assert vault.put_blob("a1", data, compress=False) == (digest, relpath)
    assert (tmp_path / relpath).stat().st_mtime_ns == mtime


def test_put_blob_zstd_roundtrip(tmp_path: Path):
    zstandard = pytest.importorskip("zstandard")
    vault = Store(tmp_path)
    digest, relpath = vault.put_blob("a1", b"x" * 1000, compress=True)
    assert relpath.endswith(f"{digest}.eml.zst")
    raw = (tmp_path / relpath).read_bytes()
    assert zstandard.ZstdDecompressor().decompress(raw) == b"x" * 1000
    assert vault.put_blob("a1", b"x" * 1000, compress=False) == (digest, relpath)


def test_put_blob_zstd_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(store, "_zstandard", lambda: None)
    with pytest.raises(store.CompressionUnavailableError, match="zstd"):
        Store(tmp_path).put_blob("a1", b"x", compress=True)


def test_atomic_write_leaves_no_partial_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    target = tmp_path / "d" / "file.bin"
    atomic_write_bytes(target, b"old")

    def broken_fsync(fd: int) -> None:
        raise OSError("disk gone")

    monkeypatch.setattr(store.os, "fsync", broken_fsync)
    with pytest.raises(OSError, match="disk gone"):
        atomic_write_bytes(target, b"new")
    assert target.read_bytes() == b"old"
    assert [p.name for p in target.parent.iterdir()] == ["file.bin"]


def test_atomic_write_json_sorted_indent(tmp_path: Path):
    target = tmp_path / "x.json"
    store.atomic_write_json(target, {"b": 1, "a": [1]})
    assert target.read_text() == '{\n  "a": [\n    1\n  ],\n  "b": 1\n}\n'


def test_atomic_write_json_unserializable_leaves_nothing(tmp_path: Path):
    target = tmp_path / "x.json"
    with pytest.raises(TypeError):
        store.atomic_write_json(target, {"a": object()})
    assert list(tmp_path.iterdir()) == []


def test_atomic_write_jsonl(tmp_path: Path):
    target = tmp_path / "i.jsonl"
    store.atomic_write_jsonl(target, [{"b": 1, "a": 2}, {"c": 3}])
    lines = target.read_text().splitlines()
    assert lines == ['{"a": 2, "b": 1}', '{"c": 3}']
    assert [json.loads(line) for line in lines] == [{"a": 2, "b": 1}, {"c": 3}]


@pytest.mark.parametrize("bad", ["", ".", "..", "a/b", "a\x00b", "a\\b", "../x", "é"])
def test_validate_component_rejects(bad: str):
    with pytest.raises(ValueError):
        validate_component(bad)


def test_validate_component_accepts_jmap_ids():
    assert validate_component("Mabc-123_XYZ") == "Mabc-123_XYZ"


def test_layout_paths(tmp_path: Path):
    vault = Store(tmp_path)
    assert vault.contact_path("a1", "ab1", "c1") == "a1/contacts/ab1/c1.json"
    assert vault.contact_path("a1", "ab1", "c1", suffix=".vcf") == "a1/contacts/ab1/c1.vcf"
    assert vault.event_path("a1", "cal", "e1", suffix=".ics") == "a1/calendars/cal/e1.ics"
    assert vault.sieve_path("a1", "s1") == "a1/sieve/s1.sieve"
    assert vault.settings_path("a1", "identities") == "a1/settings/identities.json"
    assert vault.container_index_path("a1", "mail", "mailboxes") == "a1/mail/mailboxes.json"
    with pytest.raises(ValueError):
        vault.contact_path("a1", "../x", "c1")


def test_move_to_trash(tmp_path: Path):
    vault = Store(tmp_path)
    atomic_write_bytes(tmp_path / "a1/contacts/ab/c1.json", b"{}")
    trashed = vault.move_to_trash("a1/contacts/ab/c1.json")
    assert trashed == "a1/.trash/contacts/ab/c1.json"
    assert not (tmp_path / "a1/contacts/ab/c1.json").exists()
    assert (tmp_path / trashed).read_bytes() == b"{}"


def test_move_to_trash_missing_is_noop(tmp_path: Path):
    assert Store(tmp_path).move_to_trash("a1/contacts/nope.json") is None


def test_move_to_trash_rejects_escape(tmp_path: Path):
    with pytest.raises(ValueError):
        Store(tmp_path).move_to_trash("../outside")


def test_delete_file_removes_and_tolerates_missing(tmp_path: Path):
    vault = Store(tmp_path)
    _, relpath = vault.put_blob("a1", b"x", compress=False)
    vault.delete_file(relpath)
    vault.delete_file(relpath)
    assert not (tmp_path / relpath).exists()


def test_delete_file_rejects_escape(tmp_path: Path):
    with pytest.raises(ValueError):
        Store(tmp_path).delete_file("../outside")


def test_encode_component_escapes_uppercase_and_roundtrips():
    assert encode_component("Mab-C_9") == "^mab-^c_9"
    assert decode_component("^mab-^c_9") == "Mab-C_9"


def test_encode_component_is_lowercase_only():
    assert encode_component("AbCd").islower() or "^" in encode_component("AbCd")
    assert encode_component("AbCd") == encode_component("AbCd").lower()


def test_ids_differing_only_in_case_never_collide_case_insensitively(tmp_path: Path):
    vault = Store(tmp_path)
    paths = [
        vault.contact_path("Acc", "Book", "Abc"),
        vault.contact_path("Acc", "Book", "aBc"),
        vault.contact_path("acc", "book", "abc"),
        vault.sieve_path("Acc", "S1"),
        vault.sieve_path("Acc", "s1"),
    ]
    assert len({path.lower() for path in paths}) == len(paths)
    assert paths[0] == "^acc/contacts/^book/^abc.json"


def test_decode_component_rejects_malformed():
    with pytest.raises(ValueError):
        decode_component("ab^")
    with pytest.raises(ValueError):
        decode_component("^^a")
