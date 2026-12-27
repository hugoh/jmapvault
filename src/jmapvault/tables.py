from string.templatelib import Interpolation, Template, convert

from rich.markup import escape
from rich.table import Table
from rich.text import Text


def styled(template: Template) -> Text:
    """Rich markup from a t-string: tags in the literal parts are applied, while the
    interpolated values are shown as they are, whatever they contain."""
    return Text.from_markup("".join(_markup(part) for part in template), emoji=False)


def _markup(part: str | Interpolation) -> str:
    if isinstance(part, str):
        return part
    return escape(format(convert(part.value, part.conversion), part.format_spec))


def add_plain_row(table: Table, *cells: str) -> None:
    """Add a row shown literally: rich would read ``[work]`` or ``:x:`` in a name as markup."""
    table.add_row(*(Text(cell) for cell in cells))
