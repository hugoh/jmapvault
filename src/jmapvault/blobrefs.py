"""Blob references inside JSContact and JSCalendar objects.

A reference is a ``blobId`` property anywhere in the object, or a patch path ending in
``/blobId`` in ``recurrenceOverrides``.
"""

from collections.abc import Iterator, Mapping
from typing import Any

BLOB_ID = "blobId"
MEDIA_TYPE_KEYS = ("mediaType", "contentType")


def _is_reference(key: str, value: Any) -> bool:
    return isinstance(value, str) and (key == BLOB_ID or key.endswith(f"/{BLOB_ID}"))


def _references(value: Any) -> Iterator[tuple[str, str | None]]:
    if isinstance(value, Mapping):
        media_type = next(
            (value[k] for k in MEDIA_TYPE_KEYS if isinstance(value.get(k), str)), None
        )
        for key, child in value.items():
            if _is_reference(key, child):
                yield child, media_type
            else:
                yield from _references(child)
    elif isinstance(value, list):
        for child in value:
            yield from _references(child)


def blob_references(wire: Mapping[str, Any]) -> dict[str, str | None]:
    """Each blob id the object refers to, with its media type when the object gives one."""
    found: dict[str, str | None] = {}
    for blob_id, media_type in _references(wire):
        found[blob_id] = found.get(blob_id) or media_type
    return found


def replace_blob_ids(value: Any, replacements: Mapping[str, str]) -> Any:
    """A copy of ``value`` with blob ids replaced; what refers to any other blob is dropped."""
    if isinstance(value, list):
        return [replace_blob_ids(v, replacements) for v in value if not _dangling(v, replacements)]
    if not isinstance(value, Mapping):
        return value
    result: dict[str, Any] = {}
    for key, child in value.items():
        if _is_reference(key, child):
            if child in replacements:
                result[key] = replacements[child]
        elif not _dangling(child, replacements):
            result[key] = replace_blob_ids(child, replacements)
    return result


def _dangling(value: Any, replacements: Mapping[str, str]) -> bool:
    if not isinstance(value, Mapping):
        return False
    blob_id = value.get(BLOB_ID)
    return isinstance(blob_id, str) and blob_id not in replacements
