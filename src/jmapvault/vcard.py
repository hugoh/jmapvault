"""JSContact (RFC 9553) to vCard 4.0 (RFC 6350) following the mapping of RFC 9555.

Only the common properties are mapped; anything else is skipped because the
JSContact JSON is the lossless copy.
"""

import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

CRLF = "\r\n"
MAX_LINE_OCTETS = 75
CONTEXT_TYPES = {"work": "work", "private": "home"}
PHONE_FEATURE_TYPES = {
    "mobile": "cell",
    "voice": "voice",
    "fax": "fax",
    "text": "text",
    "video": "video",
    "pager": "pager",
    "textphone": "textphone",
}
STREET_KINDS = ("number", "name", "block", "direction", "subdistrict", "district")
EXTENDED_KINDS = ("room", "apartment", "floor", "building", "landmark")
ANNIVERSARY_PROPERTIES = {"birth": "BDAY", "death": "DEATHDATE", "wedding": "ANNIVERSARY"}

Card = Mapping[str, Any]
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")
_TEXT_CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def uri_value(value: str) -> str:
    return _CONTROL_CHARACTERS.sub("", value)


def _rev(updated: object) -> str | None:
    try:
        moment = datetime.fromisoformat(str(updated))
    except ValueError:
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone(UTC)
    return moment.strftime("%Y%m%dT%H%M%SZ")


def escape_text(value: str) -> str:
    return (
        _TEXT_CONTROL_CHARACTERS.sub("", value)
        .replace("\\", "\\\\")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
        .replace(",", "\\,")
        .replace(";", "\\;")
    )


def fold_line(line: str) -> str:
    if len(line.encode()) <= MAX_LINE_OCTETS:
        return line
    parts: list[str] = []
    current = ""
    size = 0
    limit = MAX_LINE_OCTETS
    for character in line:
        width = len(character.encode())
        if size + width > limit:
            parts.append(current)
            current, size, limit = "", 0, MAX_LINE_OCTETS - 1
        current += character
        size += width
    parts.append(current)
    return (CRLF + " ").join(parts)


def _quoted(value: str) -> str:
    value = value.replace('"', "'").replace("\r\n", "\n").replace("\r", "\n")
    return '"' + value.replace("\n", "\\n") + '"'


def _param_value(value: str) -> str:
    return _quoted(value) if any(c in value for c in ':;,\r\n"') else value


def _line(name: str, value: str, params: Iterable[tuple[str, str]] = ()) -> str:
    rendered = "".join(f";{key}={val}" for key, val in params)
    return f"{name}{rendered}:{value}"


def _type_params(
    entry: Card, extra_types: Iterable[str] = (), *, uri: bool = False
) -> list[tuple[str, str]]:
    types = [
        CONTEXT_TYPES[c]
        for c, on in (entry.get("contexts") or {}).items()
        if on and c in CONTEXT_TYPES
    ]
    types.extend(extra_types)
    params: list[tuple[str, str]] = [("VALUE", "uri")] if uri else []
    if types:
        params.append(("TYPE", ",".join(_param_value(t) for t in dict.fromkeys(types))))
    if isinstance(entry.get("pref"), int):
        params.append(("PREF", str(entry["pref"])))
    return params


def _entries(card: Card, key: str) -> list[Card]:
    value = card.get(key)
    if not isinstance(value, Mapping):
        return []
    return [entry for entry in value.values() if isinstance(entry, Mapping)]


def _component_values(components: list[Card], kinds: Iterable[str]) -> str:
    wanted = tuple(kinds)
    return ",".join(
        escape_text(str(c["value"]))
        for c in components
        if c.get("kind") in wanted and c.get("value")
    )


def _name_components(card: Card) -> list[Card]:
    name = card.get("name")
    components = name.get("components") if isinstance(name, Mapping) else None
    return [c for c in components or [] if isinstance(c, Mapping)]


def _display_name(card: Card) -> str:
    name = card.get("name")
    if isinstance(name, Mapping) and name.get("full"):
        return str(name["full"])
    components = [str(c["value"]) for c in _name_components(card) if c.get("value")]
    if components:
        return " ".join(components)
    organizations = [str(o["name"]) for o in _entries(card, "organizations") if o.get("name")]
    emails = [str(e["address"]) for e in _entries(card, "emails") if e.get("address")]
    candidates = [organizations, emails] if card.get("kind") == "org" else [emails, organizations]
    for candidate in candidates:
        if candidate:
            return candidate[0]
    return str(card.get("uid") or "Unnamed")


def _date_text(date: Any) -> str | None:
    if isinstance(date, str):
        return date.replace("-", "")[:8] or None
    if not isinstance(date, Mapping):
        return None
    if date.get("utc"):
        return str(date["utc"]).replace("-", "")[:8]
    year, month, day = date.get("year"), date.get("month"), date.get("day")
    if year and month and day:
        return f"{year:04d}{month:02d}{day:02d}"
    if year and month:
        return f"{year:04d}-{month:02d}"
    if year:
        return f"{year:04d}"
    if month and day:
        return f"--{month:02d}{day:02d}"
    return None


def _address_line(address: Card) -> str:
    components = [c for c in address.get("components") or [] if isinstance(c, Mapping)]
    params = _type_params(address)
    if not components:
        label = address.get("full")
        if label:
            params.insert(0, ("LABEL", _quoted(str(label))))
        return _line("ADR", ";;;;;;", params)
    street = " ".join(
        str(c["value"]) for c in components if c.get("kind") in STREET_KINDS and c.get("value")
    )
    fields = [
        _component_values(components, ["postOfficeBox"]),
        _component_values(components, EXTENDED_KINDS),
        escape_text(street),
        _component_values(components, ["locality"]),
        _component_values(components, ["region"]),
        _component_values(components, ["postcode"]),
        _component_values(components, ["country"]),
    ]
    return _line("ADR", ";".join(fields), params)


def _identity_lines(card: Card) -> list[str]:
    lines = []
    if card.get("uid"):
        lines.append(_line("UID", uri_value(str(card["uid"]))))
    if card.get("kind"):
        lines.append(_line("KIND", uri_value(str(card["kind"]))))
    members = card.get("members")
    if isinstance(members, Mapping):
        lines.extend(_line("MEMBER", uri_value(str(uid))) for uid, on in members.items() if on)
    lines.append(_line("FN", escape_text(_display_name(card))))
    components = _name_components(card)
    if components:
        fields = [
            _component_values(components, ["surname", "surname2"]),
            _component_values(components, ["given"]),
            _component_values(components, ["given2"]),
            _component_values(components, ["title"]),
            _component_values(components, ["credential", "generation"]),
        ]
        lines.append(_line("N", ";".join(fields)))
    lines.extend(
        _line("NICKNAME", escape_text(str(n["name"])))
        for n in _entries(card, "nicknames")
        if n.get("name")
    )
    return lines


def _work_lines(card: Card) -> list[str]:
    lines = []
    for organization in _entries(card, "organizations"):
        units = [
            u.get("name", "") for u in organization.get("units") or [] if isinstance(u, Mapping)
        ]
        parts = [organization.get("name", ""), *units]
        if any(parts):
            lines.append(_line("ORG", ";".join(escape_text(str(p)) for p in parts)))
    for title in _entries(card, "titles"):
        if title.get("name"):
            name = "ROLE" if title.get("kind") == "role" else "TITLE"
            lines.append(_line(name, escape_text(str(title["name"]))))
    return lines


def _contact_lines(card: Card) -> list[str]:
    lines = []
    for email in _entries(card, "emails"):
        if email.get("address"):
            lines.append(_line("EMAIL", escape_text(str(email["address"])), _type_params(email)))
    for phone in _entries(card, "phones"):
        if not phone.get("number"):
            continue
        number = str(phone["number"])
        features = [
            PHONE_FEATURE_TYPES[f]
            for f, on in (phone.get("features") or {}).items()
            if on and f in PHONE_FEATURE_TYPES
        ]
        is_uri = number.startswith("tel:")
        value = uri_value(number) if is_uri else escape_text(number)
        lines.append(_line("TEL", value, _type_params(phone, features, uri=is_uri)))
    lines.extend(_address_line(address) for address in _entries(card, "addresses"))
    for key in ("links", "onlineServices"):
        lines.extend(
            _line("URL", uri_value(str(e["uri"]))) for e in _entries(card, key) if e.get("uri")
        )
    return lines


def _personal_lines(card: Card) -> list[str]:
    lines = []
    seen: set[str] = set()
    for anniversary in _entries(card, "anniversaries"):
        name = ANNIVERSARY_PROPERTIES.get(str(anniversary.get("kind")))
        date = _date_text(anniversary.get("date"))
        if name and date and name not in seen:
            seen.add(name)
            lines.append(_line(name, date))
    lines.extend(
        _line("NOTE", escape_text(str(n["note"]))) for n in _entries(card, "notes") if n.get("note")
    )
    keywords = card.get("keywords")
    if isinstance(keywords, Mapping):
        names = sorted(k for k, on in keywords.items() if on)
        if names:
            lines.append(_line("CATEGORIES", ",".join(escape_text(k) for k in names)))
    revision = _rev(card["updated"]) if card.get("updated") else None
    if revision:
        lines.append(_line("REV", revision))
    return lines


def jscontact_to_vcard(card: Card) -> str:
    lines = [
        "BEGIN:VCARD",
        "VERSION:4.0",
        *_identity_lines(card),
        *_work_lines(card),
        *_contact_lines(card),
        *_personal_lines(card),
        "END:VCARD",
    ]
    return "".join(fold_line(line) + CRLF for line in lines)
