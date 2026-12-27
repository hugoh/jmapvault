from jmapvault.vcard import escape_text, fold_line, jscontact_to_vcard


def lines(card: dict) -> list[str]:
    text = jscontact_to_vcard(card)
    assert text.endswith("\r\n")
    unfolded = text.replace("\r\n ", "")
    return unfolded.split("\r\n")[:-1]


def test_escape_text_handles_special_characters_and_newlines():
    assert escape_text("a,b;c\\d") == "a\\,b\\;c\\\\d"
    assert escape_text("one\ntwo\r\nthree\rfour") == "one\\ntwo\\nthree\\nfour"


def test_fold_line_keeps_short_lines_untouched():
    assert fold_line("NOTE:short") == "NOTE:short"


def test_fold_line_wraps_at_75_octets_with_crlf_and_space():
    folded = fold_line("NOTE:" + "x" * 200)
    physical = folded.split("\r\n")
    assert len(physical) > 1
    assert all(len(part.encode()) <= 75 for part in physical)
    assert all(part.startswith(" ") for part in physical[1:])
    assert folded.replace("\r\n ", "") == "NOTE:" + "x" * 200


def test_fold_line_never_splits_a_multibyte_character():
    original = "NOTE:" + "é" * 100
    folded = fold_line(original)
    for part in folded.split("\r\n"):
        assert len(part.encode()) <= 75
        part.encode().decode()
    assert folded.replace("\r\n ", "") == original


def test_output_is_crlf_delimited_vcard_4():
    text = jscontact_to_vcard({"name": {"full": "Ada Lovelace"}})
    assert text.startswith("BEGIN:VCARD\r\nVERSION:4.0\r\n")
    assert text.endswith("END:VCARD\r\n")
    assert "\n" not in text.replace("\r\n", "")


def test_name_produces_n_and_fn():
    card = {
        "uid": "urn:uuid:1",
        "kind": "individual",
        "name": {
            "full": "Dr. Ada King Lovelace Jr.",
            "components": [
                {"kind": "title", "value": "Dr."},
                {"kind": "given", "value": "Ada"},
                {"kind": "given2", "value": "King"},
                {"kind": "surname", "value": "Lovelace"},
                {"kind": "credential", "value": "Jr."},
            ],
        },
    }
    result = lines(card)
    assert "UID:urn:uuid:1" in result
    assert "KIND:individual" in result
    assert "FN:Dr. Ada King Lovelace Jr." in result
    assert "N:Lovelace;Ada;King;Dr.;Jr." in result


def test_fn_is_built_from_components_when_full_is_missing():
    card = {
        "name": {
            "components": [
                {"kind": "given", "value": "Ada"},
                {"kind": "surname", "value": "Lovelace"},
            ]
        }
    }
    result = lines(card)
    assert "FN:Ada Lovelace" in result
    assert "N:Lovelace;Ada;;;" in result


def test_missing_name_falls_back_to_email_then_organization():
    with_email = lines({"emails": {"e": {"address": "ada@example.com"}}})
    assert "FN:ada@example.com" in with_email
    assert not any(line.startswith("N:") for line in with_email)
    org_only = lines({"organizations": {"o": {"name": "Analytical Engines"}}})
    assert "FN:Analytical Engines" in org_only


def test_org_card_prefers_organization_for_fn():
    card = {
        "kind": "org",
        "organizations": {"o": {"name": "ACME", "units": [{"name": "R&D"}]}},
        "emails": {"e": {"address": "info@acme.test"}},
    }
    result = lines(card)
    assert "FN:ACME" in result
    assert "ORG:ACME;R&D" in result


def test_multiple_emails_and_phones_carry_types_and_pref():
    card = {
        "name": {"full": "Ada"},
        "emails": {
            "e1": {"address": "work@example.com", "contexts": {"work": True}, "pref": 1},
            "e2": {"address": "home@example.com", "contexts": {"private": True}},
        },
        "phones": {
            "p1": {
                "number": "+1 555 0100",
                "features": {"mobile": True, "voice": True},
                "contexts": {"work": True},
            },
            "p2": {"number": "tel:+1-555-0101", "features": {"fax": True}},
        },
    }
    result = lines(card)
    assert "EMAIL;TYPE=work;PREF=1:work@example.com" in result
    assert "EMAIL;TYPE=home:home@example.com" in result
    assert "TEL;TYPE=work,cell,voice:+1 555 0100" in result
    assert "TEL;VALUE=uri;TYPE=fax:tel:+1-555-0101" in result


def test_values_are_escaped():
    card = {
        "name": {"full": "Lovelace, Ada; Countess"},
        "notes": {"n": {"note": "line one\nline two, with ; and \\"}},
        "organizations": {"o": {"name": "A,B;C"}},
    }
    result = lines(card)
    assert "FN:Lovelace\\, Ada\\; Countess" in result
    assert "NOTE:line one\\nline two\\, with \\; and \\\\" in result
    assert "ORG:A\\,B\\;C" in result


def test_address_maps_components_to_adr():
    card = {
        "name": {"full": "Ada"},
        "addresses": {
            "a": {
                "contexts": {"work": True},
                "components": [
                    {"kind": "number", "value": "12"},
                    {"kind": "name", "value": "Main Street"},
                    {"kind": "locality", "value": "London"},
                    {"kind": "region", "value": "LDN"},
                    {"kind": "postcode", "value": "N1"},
                    {"kind": "country", "value": "UK"},
                ],
            }
        },
    }
    assert "ADR;TYPE=work:;;12 Main Street;London;LDN;N1;UK" in lines(card)


def test_address_without_components_uses_label():
    card = {"name": {"full": "Ada"}, "addresses": {"a": {"full": "1 Road\nTown"}}}
    assert 'ADR;LABEL="1 Road\\nTown":;;;;;;' in lines(card)


def test_online_services_links_notes_keywords_titles_nicknames():
    card = {
        "name": {"full": "Ada"},
        "nicknames": {"n": {"name": "Countess"}},
        "titles": {
            "t1": {"name": "Mathematician", "kind": "title"},
            "t2": {"name": "Analyst", "kind": "role"},
        },
        "links": {"l": {"uri": "https://example.com/ada"}},
        "onlineServices": {"o": {"uri": "https://social.example/@ada"}},
        "keywords": {"friend": True, "a,b": True},
        "notes": {"n": {"note": "hello"}},
        "updated": "2026-01-02T03:04:05Z",
    }
    result = lines(card)
    assert "NICKNAME:Countess" in result
    assert "TITLE:Mathematician" in result
    assert "ROLE:Analyst" in result
    assert "URL:https://example.com/ada" in result
    assert "URL:https://social.example/@ada" in result
    assert "CATEGORIES:a\\,b,friend" in result
    assert "NOTE:hello" in result
    assert "REV:20260102T030405Z" in result


def test_anniversaries_map_to_bday_and_anniversary():
    card = {
        "name": {"full": "Ada"},
        "anniversaries": {
            "b": {
                "kind": "birth",
                "date": {"@type": "PartialDate", "year": 1815, "month": 12, "day": 10},
            },
            "w": {"kind": "wedding", "date": {"@type": "Timestamp", "utc": "1835-07-08T00:00:00Z"}},
            "y": {"kind": "birth", "date": {"@type": "PartialDate", "month": 5, "day": 17}},
        },
    }
    result = lines(card)
    assert "BDAY:18151210" in result
    assert "ANNIVERSARY:18350708" in result


def test_unknown_properties_are_skipped():
    result = lines({"name": {"full": "Ada"}, "x:vendor": {"a": 1}, "media": {"m": {}}})
    assert result == ["BEGIN:VCARD", "VERSION:4.0", "FN:Ada", "END:VCARD"]


def test_long_lines_are_folded_in_output():
    text = jscontact_to_vcard({"name": {"full": "Ada"}, "notes": {"n": {"note": "x" * 300}}})
    assert all(len(part.encode()) <= 75 for part in text.split("\r\n"))


def test_uri_values_cannot_inject_lines():
    card = {
        "uid": "u\r\nFN:evil",
        "kind": "individual\nX-EVIL:1",
        "members": {"m\r1\nX:2": True},
        "links": {"l": {"uri": "http://x/\r\nNOTE:injected"}},
        "phones": {"p": {"number": "tel:+1\r\nNOTE:injected"}},
    }

    result = lines(card)

    assert not any(line.startswith(("FN:evil", "X-EVIL", "NOTE:", "X:")) for line in result)
    assert not any("\r" in line or "\n" in line for line in result)
    assert "UID:uFN:evil" in result


def test_control_characters_are_dropped_from_uri_values():
    result = lines({"links": {"l": {"uri": "http://x/\x00a\x1fb\x7f"}}})

    assert "URL:http://x/ab" in result


def test_rev_handles_fractional_seconds_and_offsets():
    assert "REV:20260102T030405Z" in lines({"updated": "2026-01-02T03:04:05.123Z"})
    assert "REV:20260102T030405Z" in lines({"updated": "2026-01-02T04:04:05+01:00"})
    assert not any(line.startswith("REV") for line in lines({"updated": "garbage"}))


def test_text_values_drop_control_characters_other_than_newlines():
    assert escape_text("a\x00b\x1bc\x7fd\te") == "abcd\te"
