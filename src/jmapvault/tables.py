from rich.table import Table
from rich.text import Text


def add_plain_row(table: Table, *cells: str) -> None:
    """Add a row shown literally: rich would read ``[work]`` or ``:x:`` in a name as markup."""
    table.add_row(*(Text(cell) for cell in cells))
