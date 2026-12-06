import io
import logging

import pytest
from rich.console import Console

from jmapvault.progress import LogReporter, ProgressMode, RichReporter, choose_reporter


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def lines(caplog):
    caplog.set_level(logging.INFO, logger="jmapvault")

    def read() -> list[str]:
        return [record.getMessage() for record in caplog.records]

    return read


def test_log_reporter_logs_on_each_ten_percent_and_at_finish(lines):
    clock = Clock()
    reporter = LogReporter(interval=30, clock=clock)
    reporter.start("^a1/mail", 100)
    for _ in range(25):
        reporter.advance("^a1/mail", 1, bytes=10)
    reporter.finish("^a1/mail")

    out = lines()
    assert any("^a1/mail" in line and "10/100" in line for line in out)
    assert any("20/100" in line for line in out)
    assert not any("11/100" in line for line in out)
    assert "25/100" in out[-1] and "250 B" in out[-1]


def test_log_reporter_logs_after_interval_even_without_percent_change(lines):
    clock = Clock()
    reporter = LogReporter(interval=30, clock=clock)
    reporter.start("mail", 1000)
    reporter.advance("mail", 1)
    before = len(lines())
    clock.now = 29
    reporter.advance("mail", 1)
    assert len(lines()) == before
    clock.now = 31
    reporter.advance("mail", 1)

    assert len(lines()) == before + 1


def test_log_reporter_without_total_logs_by_time_only(lines):
    clock = Clock()
    reporter = LogReporter(interval=30, clock=clock)
    reporter.start("mail", None)
    reporter.advance("mail", 5)
    assert lines() == []
    clock.now = 31
    reporter.advance("mail", 5)

    assert "10 items" in lines()[-1]


def test_log_reporter_shows_elapsed_and_remaining_as_readable_durations(lines):
    clock = Clock()
    reporter = LogReporter(interval=30, clock=clock)
    reporter.start("mail", 100)
    clock.now = 667
    reporter.advance("mail", 5)

    assert "11 minutes and 7 seconds elapsed" in lines()[-1]
    assert "~3 hours, 31 minutes and 13 seconds left" in lines()[-1]


def test_log_reporter_estimates_remaining_time_from_bytes_when_the_total_is_known(lines):
    clock = Clock()
    reporter = LogReporter(interval=30, clock=clock)
    reporter.start("mail", 100, total_bytes=1000)
    clock.now = 100
    reporter.advance("mail", 5, bytes=500)

    assert "~1 minute and 40 seconds left" in lines()[-1]


def test_log_reporter_has_no_estimate_before_any_bytes_arrive(lines):
    clock = Clock()
    reporter = LogReporter(interval=30, clock=clock)
    reporter.start("mail", 100, total_bytes=1000)
    clock.now = 31
    reporter.advance("mail", 5)

    assert "left" not in lines()[-1]


def test_log_reporter_log_goes_through_logging(lines):
    LogReporter().log("A1 mail: 2 new")

    assert lines() == ["A1 mail: 2 new"]


def test_rich_reporter_renders_description_counts_and_bytes():
    out = io.StringIO()
    console = Console(file=out, force_terminal=True, width=140, color_system=None)
    with RichReporter(console) as reporter:
        reporter.start("^a1/mail", 4)
        reporter.advance("^a1/mail", 2, bytes=2048)
        reporter.finish("^a1/mail")

    text = out.getvalue()
    assert "^a1/mail" in text
    assert "4/4" in text
    assert "2.0 KiB" in text


def test_rich_reporter_log_prints_via_logging_without_error(lines):
    console = Console(file=io.StringIO(), force_terminal=True)
    with RichReporter(console) as reporter:
        reporter.log("hello")

    assert lines() == ["hello"]


def test_choose_reporter_auto_depends_on_terminal():
    tty = Console(file=io.StringIO(), force_terminal=True)
    plain = Console(file=io.StringIO(), force_terminal=False)

    assert isinstance(choose_reporter(ProgressMode.auto, tty), RichReporter)
    assert isinstance(choose_reporter(ProgressMode.auto, plain), LogReporter)
    assert isinstance(choose_reporter(ProgressMode.rich, plain), RichReporter)
    assert isinstance(choose_reporter(ProgressMode.log, tty), LogReporter)
    none = choose_reporter(ProgressMode.none, tty)
    assert not isinstance(none, RichReporter | LogReporter)
