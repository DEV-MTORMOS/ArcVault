"""The command line: `arcvault run --once` and `arcvault run --watch`.

Thin on purpose. Argument parsing and presentation live here; every decision
about what happens to a file is in `runner.py`, so the state machine can be
tested without going through argv.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from rich.console import Console
from rich.table import Table

from .config import PIPELINE_VERSION, Settings
from .runner import RunSummary, drain_inbox, watch

console = Console()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="arcvault",
        description="AI intake and triage for unstructured customer messages.",
    )
    parser.add_argument("--version", action="version", version=PIPELINE_VERSION)
    subcommands = parser.add_subparsers(dest="command", required=True)

    run = subcommands.add_parser(
        "run",
        help="Process the files waiting in data/inbox.",
        description=(
            "Drain data/inbox once, or keep watching it. Records are written to "
            "data/output and POSTed to the webhooks configured in .env."
        ),
    )
    mode = run.add_mutually_exclusive_group()
    mode.add_argument(
        "--once",
        action="store_true",
        help="Process what is in the inbox and exit. The default.",
    )
    mode.add_argument(
        "--watch",
        action="store_true",
        help="Process the inbox, then keep processing whatever lands in it.",
    )
    run.add_argument(
        "--offline",
        action="store_true",
        help=(
            "Replay recorded fixtures instead of calling Groq. Requires "
            "fixtures in fixtures/llm; none are recorded yet."
        ),
    )
    run.add_argument(
        "--force",
        action="store_true",
        help="Reprocess files even if the processed index has seen them.",
    )
    run.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Override the data directory (default: ./data or ARCVAULT_DATA_DIR).",
    )
    return parser


# --------------------------------------------------------------------------
# presentation
# --------------------------------------------------------------------------
def report(message: str) -> None:
    console.print(f"[dim]{message}[/dim]")


def print_settings(settings: Settings, *, offline: bool) -> None:
    source = "recorded fixtures" if offline else f"Groq ({settings.model})"
    receivers = ", ".join(sorted(settings.webhook_urls)) or "none"
    console.print(f"[bold]inbox[/bold]     {settings.inbox}")
    console.print(f"[bold]analysis[/bold]  {source}")
    console.print(
        f"[bold]webhooks[/bold]  {receivers}"
        + (" (+ escalation)" if settings.escalation_webhook else "")
    )
    console.print()


def print_summary(summary: RunSummary) -> None:
    if summary.records:
        table = Table(title="Triage", title_justify="left", header_style="bold")
        table.add_column("file")
        table.add_column("record")
        table.add_column("category")
        table.add_column("priority")
        table.add_column("queue")
        table.add_column("escalated")

        for record in summary.records:
            escalated = (
                "[yellow]"
                + ", ".join(reason.code for reason in record.escalation.reasons)
                + "[/yellow]"
                if record.escalation.escalated
                else "[green]no[/green]"
            )
            table.add_row(
                record.source_file,
                record.record_id,
                record.classification.category,
                record.classification.priority,
                record.routing.intended_queue,
                escalated,
            )
        console.print(table)

    if summary.deliveries:
        table = Table(title="Webhooks", title_justify="left", header_style="bold")
        table.add_column("record")
        table.add_column("target")
        table.add_column("endpoint")
        table.add_column("result")

        for delivery in summary.deliveries:
            result = (
                f"[green]{delivery.status}[/green]"
                if delivery.delivered
                else f"[red]{delivery.detail or delivery.status}[/red]"
            )
            table.add_row(
                delivery.record_id, delivery.target, delivery.endpoint, result
            )
        console.print(table)

    counts = {
        status: len(summary.of(status))
        for status in ("processed", "skipped", "failed", "unsettled")
    }
    console.print(
        f"processed [bold]{counts['processed']}[/bold] · "
        f"skipped [bold]{counts['skipped']}[/bold] · "
        f"failed [bold]{counts['failed']}[/bold]"
        + (f" · unsettled [bold]{counts['unsettled']}[/bold]" if counts["unsettled"] else "")
    )

    for result in summary.of("failed"):
        console.print(f"[red]failed[/red] {result.source.name}: {result.detail}")


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    settings = Settings.load(data_dir=args.data_dir)
    settings.ensure_dirs()
    print_settings(settings, offline=args.offline)

    if args.watch:
        watch(
            settings,
            offline=args.offline,
            force=args.force,
            report=report,
            on_summary=print_summary,
        )
        return 0

    summary = drain_inbox(
        settings, offline=args.offline, force=args.force, report=report
    )
    print_summary(summary)
    # Non-zero when anything landed in failed/, so a scripted run can notice.
    return 1 if summary.failed else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
