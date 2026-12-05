import io
import json
import logging

from rich.console import Console

from jmapvault.logging_setup import LogFormat, configure_logging


def emit(log_format, verbose=False):
    stream = io.StringIO()
    console = Console(file=stream, width=200)
    configure_logging(log_format, verbose, console, json_stream=stream)
    return stream


def test_json_lines_carry_standard_and_extra_fields():
    stream = emit(LogFormat.json)

    logging.getLogger("jmapvault.engine").warning(
        "bad blob", extra={"account": "A1", "data_type": "mail", "item_id": "e1"}
    )

    record = json.loads(stream.getvalue().splitlines()[-1])
    assert record["level"] == "WARNING"
    assert record["logger"] == "jmapvault.engine"
    assert record["message"] == "bad blob"
    assert (record["account"], record["data_type"], record["item_id"]) == ("A1", "mail", "e1")
    assert record["timestamp"].endswith("+00:00")


def test_json_omits_absent_extras_and_includes_exception():
    stream = emit(LogFormat.json)

    try:
        raise ValueError("nope")
    except ValueError:
        logging.getLogger("jmapvault.x").exception("failed")

    record = json.loads(stream.getvalue().splitlines()[-1])
    assert "account" not in record
    assert "ValueError: nope" in record["exception"]


def test_verbose_enables_debug_only_for_jmapvault():
    stream = emit(LogFormat.json, verbose=True)

    logging.getLogger("jmapvault.x").debug("deep")
    logging.getLogger("httpx").debug("secret headers")

    assert "deep" in stream.getvalue()
    assert "secret headers" not in stream.getvalue()


def test_default_level_is_info_for_jmapvault_and_text_goes_to_console():
    stream = emit(LogFormat.text)

    logging.getLogger("jmapvault.x").info("A1 mail: 2 new")
    logging.getLogger("jmapvault.x").debug("hidden")

    assert "A1 mail: 2 new" in stream.getvalue()
    assert "hidden" not in stream.getvalue()


def test_reconfiguring_does_not_duplicate_handlers():
    emit(LogFormat.json)
    stream = emit(LogFormat.json)

    logging.getLogger("jmapvault.x").info("once")

    assert stream.getvalue().count("once") == 1
