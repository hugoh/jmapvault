from enum import IntEnum


class ExitCode(IntEnum):
    OK = 0
    PARTIAL = 1
    FATAL = 2
    INCOMPLETE = 3


_BY_SEVERITY = (ExitCode.OK, ExitCode.PARTIAL, ExitCode.INCOMPLETE, ExitCode.FATAL)


def worst_exit_code(*codes: int) -> ExitCode:
    return max((ExitCode(code) for code in codes), key=_BY_SEVERITY.index)
