from enum import IntEnum


class ExitCode(IntEnum):
    OK = 0
    PARTIAL = 1
    FATAL = 2
