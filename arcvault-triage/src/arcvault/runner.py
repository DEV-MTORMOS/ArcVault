"""The inbox state machine: the filesystem *is* the queue.

A source file moves through exactly one path:

    inbox/ -> processing/ -> backup/          success
    inbox/ -> processing/ -> failed/          plus a .error.txt sidecar

The move into `processing/` is the claim. It is a rename, so two runners racing
for the same file cannot both win, and a file that is no longer in the inbox
will not be picked up again. A crash therefore leaves evidence rather than
ambiguity: whatever sits in `processing/` at startup was interrupted, and
`recover_stale` puts it back.

Nothing here decides anything about a message -- `pipeline.process_file` and
`rules.py` do that. This module only moves files, remembers what it has already
seen, and calls the pipeline in the right order.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .config import Settings
from .models import TriageRecord, utc_now_iso
from .pipeline import emit_records, process_file
from .webhooks import Delivery

Reporter = Callable[[str], None]


def _silent(message: str) -> None:
    """Default reporter: the library says nothing; the CLI does the talking."""


@dataclass
class FileResult:
    """What happened to one source file."""

    source: Path
    status: str  # "processed" | "failed" | "skipped" | "unsettled"
    destination: Path | None = None
    detail: str | None = None
    records: list[TriageRecord] = field(default_factory=list)
    deliveries: list[Delivery] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status in {"processed", "skipped"}


@dataclass
class RunSummary:
    results: list[FileResult] = field(default_factory=list)

    def of(self, status: str) -> list[FileResult]:
        return [result for result in self.results if result.status == status]

    @property
    def records(self) -> list[TriageRecord]:
        return [record for result in self.results for record in result.records]

    @property
    def deliveries(self) -> list[Delivery]:
        return [delivery for result in self.results for delivery in result.deliveries]

    @property
    def failed(self) -> bool:
        return bool(self.of("failed"))


# --------------------------------------------------------------------------
# file identity and settling
# --------------------------------------------------------------------------
def file_digest(path: Path) -> str:
    """sha256 of the raw bytes.

    The processed index is keyed by content, not by name: re-dropping the same
    file is a no-op, but editing it and dropping it again is new work.
    """
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def has_settled(path: Path, settings: Settings) -> bool:
    """True once size and mtime hold still.

    A file that appears in the inbox may still be being written -- a large
    upload, a slow copy over a network share. Reading it early yields a
    truncated file, which would be recorded as a permanent parse failure for a
    message that is in fact fine.
    """
    stable_needed = max(settings.settle_stable_polls, 1)
    last: tuple[int, float] | None = None
    stable = 0

    for _ in range(stable_needed * 10):  # generous ceiling, not a deadline
        try:
            stat = path.stat()
        except FileNotFoundError:
            return False
        current = (stat.st_size, stat.st_mtime)
        stable = stable + 1 if current == last else 0
        if stable >= stable_needed:
            return True
        last = current
        _sleep(settings.settle_poll_seconds)

    return False


def _sleep(seconds: float) -> None:  # seam for tests
    if seconds > 0:
        time.sleep(seconds)


# --------------------------------------------------------------------------
# moves
# --------------------------------------------------------------------------
def _unique_destination(directory: Path, name: str) -> Path:
    """`msg.json`, then `msg-1.json`, `msg-2.json`. Never overwrite history."""
    directory.mkdir(parents=True, exist_ok=True)
    candidate = directory / name
    if not candidate.exists():
        return candidate

    stem, suffix = Path(name).stem, Path(name).suffix
    for index in range(1, 1000):
        candidate = directory / f"{stem}-{index}{suffix}"
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"Could not find a free name for {name} in {directory}.")


def _move(path: Path, directory: Path) -> Path:
    destination = _unique_destination(directory, path.name)
    shutil.move(str(path), str(destination))
    return destination


def claim(path: Path, settings: Settings) -> Path:
    """Take ownership of a file by moving it out of the inbox."""
    return _move(path, settings.processing)


def recover_stale(settings: Settings, *, report: Reporter = _silent) -> list[Path]:
    """Return anything abandoned in `processing/` to the inbox.

    Only reachable if a previous run died mid-file. Returning it to the inbox
    rather than processing it in place keeps one entry point for work, so the
    settle check and the index check both still apply.
    """
    recovered = []
    for path in sorted(settings.processing.glob("*")):
        if path.is_file():
            destination = _move(path, settings.inbox)
            recovered.append(destination)
            report(
                f"Recovered {path.name} from processing/ (a previous run was "
                f"interrupted); returned to the inbox as {destination.name}."
            )
    return recovered


def write_error_sidecar(path: Path, detail: str, *, source_name: str) -> Path:
    """Say why a file failed, next to the file itself."""
    sidecar = path.with_name(f"{path.name}.error.txt")
    sidecar.write_text(
        f"{utc_now_iso()}\nsource: {source_name}\n{detail}\n", encoding="utf-8"
    )
    return sidecar


# --------------------------------------------------------------------------
# the processed index
# --------------------------------------------------------------------------
def load_index(settings: Settings) -> dict[str, dict]:
    if not settings.processed_index.exists():
        return {}
    try:
        data = json.loads(settings.processed_index.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        # A corrupt index means redoing work, not losing it. The records
        # themselves live in the JSONL sinks.
        return {}
    return data if isinstance(data, dict) else {}


def save_index(index: dict[str, dict], settings: Settings) -> None:
    """Write atomically -- a half-written index would silently redo work."""
    settings.processed_index.parent.mkdir(parents=True, exist_ok=True)
    temporary = settings.processed_index.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    os.replace(temporary, settings.processed_index)


def remember(
    index: dict[str, dict],
    digest: str,
    *,
    source_file: str,
    outcome: str,
    records: Iterable[TriageRecord],
) -> None:
    index[digest] = {
        "source_file": source_file,
        "processed_at": utc_now_iso(),
        "outcome": outcome,
        "record_ids": [record.record_id for record in records],
    }


# --------------------------------------------------------------------------
# processing
# --------------------------------------------------------------------------
def process_one(
    path: Path,
    settings: Settings,
    *,
    offline: bool = False,
    force: bool = False,
    index: dict[str, dict] | None = None,
    report: Reporter = _silent,
) -> FileResult:
    """Take one file from the inbox all the way to backup/ or failed/."""
    owned_index = index is None
    index = load_index(settings) if index is None else index

    if not has_settled(path, settings):
        report(f"{path.name}: still being written; leaving it for the next pass.")
        return FileResult(source=path, status="unsettled", detail="file did not settle")

    digest = file_digest(path)
    seen = index.get(digest)
    if seen is not None and not force:
        report(
            f"{path.name}: already processed as {seen['source_file']} on "
            f"{seen['processed_at']}; skipping. Use --force to reprocess."
        )
        return FileResult(
            source=path,
            status="skipped",
            detail=f"already processed on {seen['processed_at']}",
        )

    claimed = claim(path, settings)
    outcome = process_file(claimed, settings, source_label=path.name, offline=offline)
    deliveries = emit_records(outcome.records, settings)

    if outcome.permanent_failure:
        destination = _move(claimed, settings.failed)
        write_error_sidecar(destination, outcome.permanent_failure, source_name=path.name)
        # Only indexed once it has come to rest, so an interrupted file is
        # retried rather than remembered as done.
        remember(
            index,
            digest,
            source_file=path.name,
            outcome="failed",
            records=outcome.records,
        )
        if owned_index:
            save_index(index, settings)
        return FileResult(
            source=path,
            status="failed",
            destination=destination,
            detail=outcome.permanent_failure,
            records=outcome.records,
            deliveries=deliveries,
        )

    destination = _move(claimed, settings.backup)
    remember(
        index, digest, source_file=path.name, outcome="backup", records=outcome.records
    )
    if owned_index:
        save_index(index, settings)
    return FileResult(
        source=path,
        status="processed",
        destination=destination,
        records=outcome.records,
        deliveries=deliveries,
    )


def drain_inbox(
    settings: Settings,
    *,
    offline: bool = False,
    force: bool = False,
    report: Reporter = _silent,
) -> RunSummary:
    """Process everything sitting in the inbox, oldest name first."""
    settings.ensure_dirs()
    recover_stale(settings, report=report)

    index = load_index(settings)
    summary = RunSummary()

    for path in sorted(settings.inbox.glob("*.json")):
        if not path.is_file():
            continue
        summary.results.append(
            process_one(
                path,
                settings,
                offline=offline,
                force=force,
                index=index,
                report=report,
            )
        )

    save_index(index, settings)
    return summary


# --------------------------------------------------------------------------
# watch mode
# --------------------------------------------------------------------------
def watch(
    settings: Settings,
    *,
    offline: bool = False,
    force: bool = False,
    report: Reporter = _silent,
    on_summary: Callable[[RunSummary], None] | None = None,
    stop_after: float | None = None,
) -> None:
    """Drain the inbox now, then again whenever a file lands in it.

    The handler drains rather than processing the one file it was told about:
    events can coalesce or arrive out of order, and a drain is idempotent
    thanks to the index, so "something changed" is all the signal we need.

    `stop_after` bounds the loop for tests; interactively, Ctrl-C ends it.
    """
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer

    settings.ensure_dirs()

    def drain() -> None:
        summary = drain_inbox(settings, offline=offline, force=force, report=report)
        if on_summary is not None and summary.results:
            on_summary(summary)

    class InboxHandler(FileSystemEventHandler):
        def on_created(self, event) -> None:
            if not event.is_directory:
                drain()

        def on_moved(self, event) -> None:
            if not event.is_directory:
                drain()

    drain()  # anything already waiting

    observer = Observer()
    observer.schedule(InboxHandler(), str(settings.inbox), recursive=False)
    observer.start()
    report(f"Watching {settings.inbox} -- press Ctrl-C to stop.")

    started = time.monotonic()
    try:
        while True:
            if stop_after is not None and time.monotonic() - started >= stop_after:
                break
            time.sleep(0.25)
    except KeyboardInterrupt:
        report("Stopping.")
    finally:
        observer.stop()
        observer.join()
