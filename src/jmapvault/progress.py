import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum
from types import TracebackType
from typing import Self

import humanize
from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    ProgressColumn,
    TaskID,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
)
from rich.text import Text

from jmapvault.runreport_view import human_bytes

logger = logging.getLogger("jmapvault.report")

DEFAULT_LOG_INTERVAL_SECONDS = 30.0
PERCENT_STEP = 10


class ProgressMode(StrEnum):
    auto = "auto"
    rich = "rich"
    log = "log"
    none = "none"


class QuietReporter:
    """Reports nothing but log lines, which go through logging."""

    def start(self, data_type: str, total: int | None, total_bytes: int | None = None) -> None:
        pass

    def advance(self, data_type: str, n: int = 1, bytes: int = 0) -> None:
        pass

    def finish(self, data_type: str) -> None:
        pass

    def log(self, message: str) -> None:
        logger.info(message)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        pass


class _BytesColumn(ProgressColumn):
    def render(self, task) -> Text:
        return Text(human_bytes(task.fields.get("bytes", 0)), style="cyan")


class RichReporter(QuietReporter):
    def __init__(self, console: Console) -> None:
        self._progress = Progress(
            TextColumn("{task.description}"),
            BarColumn(),
            MofNCompleteColumn(),
            _BytesColumn(),
            TimeElapsedColumn(),
            TimeRemainingColumn(),
            console=console,
        )
        self._tasks: dict[str, TaskID] = {}

    def __enter__(self) -> Self:
        self._progress.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._progress.stop()

    def start(self, data_type: str, total: int | None, total_bytes: int | None = None) -> None:
        self._tasks[data_type] = self._progress.add_task(data_type, total=total, bytes=0)

    def advance(self, data_type: str, n: int = 1, bytes: int = 0) -> None:
        task = self._progress.tasks[self._tasks[data_type]]
        self._progress.update(task.id, advance=n, bytes=task.fields["bytes"] + bytes)

    def finish(self, data_type: str) -> None:
        task = self._progress.tasks[self._tasks[data_type]]
        if task.total is not None:
            self._progress.update(task.id, completed=task.total)
        self._progress.stop_task(task.id)


@dataclass
class _Tracked:
    total: int | None
    total_bytes: int | None
    started: float
    last_logged: float
    last_bucket: int = 0
    done: int = 0
    bytes: int = 0


@dataclass
class LogReporter(QuietReporter):
    """Logs a progress line per type every ``interval`` seconds, every 10% and at the end."""

    interval: float = DEFAULT_LOG_INTERVAL_SECONDS
    clock: Callable[[], float] = time.monotonic
    _tracked: dict[str, _Tracked] = field(default_factory=dict, init=False)

    def start(self, data_type: str, total: int | None, total_bytes: int | None = None) -> None:
        now = self.clock()
        self._tracked[data_type] = _Tracked(
            total=total, total_bytes=total_bytes, started=now, last_logged=now
        )

    def advance(self, data_type: str, n: int = 1, bytes: int = 0) -> None:
        tracked = self._tracked[data_type]
        tracked.done += n
        tracked.bytes += bytes
        now = self.clock()
        bucket = self._bucket(tracked)
        if bucket > tracked.last_bucket or now - tracked.last_logged >= self.interval:
            tracked.last_bucket = bucket
            tracked.last_logged = now
            self._log_line(data_type, tracked, now)

    def finish(self, data_type: str) -> None:
        tracked = self._tracked[data_type]
        self._log_line(data_type, tracked, self.clock())

    @staticmethod
    def _bucket(tracked: _Tracked) -> int:
        if not tracked.total:
            return 0
        return tracked.done * 100 // tracked.total // PERCENT_STEP

    @staticmethod
    def _log_line(data_type: str, tracked: _Tracked, now: float) -> None:
        elapsed = now - tracked.started
        if tracked.total:
            progress = (
                f"{tracked.done}/{tracked.total} items ({tracked.done * 100 // tracked.total}%)"
            )
        else:
            progress = f"{tracked.done} items"
        size = human_bytes(tracked.bytes)
        line = f"{data_type}: {progress}, {size}, {_duration(elapsed)} elapsed"
        remaining = LogReporter._remaining_seconds(tracked, elapsed)
        if remaining is not None:
            line += f", ~{_duration(remaining)} left"
        logger.info(line)

    @staticmethod
    def _remaining_seconds(tracked: _Tracked, elapsed: float) -> float | None:
        if tracked.total_bytes:
            if not tracked.bytes:
                return None
            return elapsed * max(tracked.total_bytes - tracked.bytes, 0) / tracked.bytes
        if tracked.total and tracked.done:
            return elapsed * (tracked.total - tracked.done) / tracked.done
        return None


def _duration(seconds: float) -> str:
    return humanize.precisedelta(
        timedelta(seconds=round(seconds)), minimum_unit="seconds", format="%d"
    )


def choose_reporter(mode: ProgressMode, console: Console) -> QuietReporter:
    if mode is ProgressMode.auto:
        mode = ProgressMode.rich if console.is_terminal else ProgressMode.log
    match mode:
        case ProgressMode.rich:
            return RichReporter(console)
        case ProgressMode.log:
            return LogReporter()
        case _:
            return QuietReporter()
