from rich.console import Console

from jmapvault.restore.common import RestoreResult
from jmapvault.runreport_view import MAX_LISTED_ERRORS


def render_restore_result(result: RestoreResult, console: Console) -> None:
    def say(line: str) -> None:
        console.print(line, markup=False, highlight=False, soft_wrap=True)

    done = result.applied
    target = f"{result.target_account} ({result.target_name})"
    say(f"{'Restored' if done else 'Would restore'} {result.data_type} to account {target}:")
    say(f"  {result.created} created, {result.replaced} replaced, {result.skipped} already there")
    if result.containers_created:
        verb = "created" if done else "would be created"
        say(f"  containers that {'were ' if done else ''}{verb}:")
        for label in result.containers_created:
            say(f"    {label}")
    if result.placements:
        say("  new items by destination:")
        for label, count in sorted(result.placements.items()):
            say(f"    {label}: {count}")
    for note in result.notes:
        say(f"note: {note}")
    if result.problems:
        say(f"{len(result.problems)} problem(s):")
        for problem in result.problems[:MAX_LISTED_ERRORS]:
            say(f"  {problem.item_id}: {problem.message}")
        if (hidden := len(result.problems) - MAX_LISTED_ERRORS) > 0:
            say(f"  ... and {hidden} more")
    if result.fatal is not None:
        say(f"error: restore stopped: {result.fatal}")
    elif not done:
        say("Nothing was written. Run again with --apply to restore.")
