import json
import logging
import sys
from datetime import UTC, datetime
from enum import StrEnum
from typing import TextIO

from rich.console import Console
from rich.logging import RichHandler

ROOT_LOGGER = "jmapvault"
EXTRA_FIELDS = ("account", "data_type", "item_id")


class LogFormat(StrEnum):
    text = "text"
    json = "json"


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for field in EXTRA_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(
    log_format: LogFormat,
    verbose: bool,
    console: Console,
    json_stream: TextIO | None = None,
) -> None:
    """Route ``jmapvault`` loggers to the console (text) or to stderr as JSON lines.

    Only our own loggers are raised to DEBUG, so ``-v`` never turns on HTTP-library
    logging that could expose request details.
    """
    handler: logging.Handler
    if log_format is LogFormat.json:
        handler = logging.StreamHandler(json_stream or sys.stderr)
        handler.setFormatter(JsonFormatter())
    else:
        handler = RichHandler(console=console, show_path=False, show_time=False)
    logger = logging.getLogger(ROOT_LOGGER)
    for existing in list(logger.handlers):
        logger.removeHandler(existing)
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.propagate = False
