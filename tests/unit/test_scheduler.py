from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from frameflow.scanning import ScanScheduler, SyncAlreadyRunningError, SyncState
from frameflow.services import SkippedFile, SyncResult

pytestmark = pytest.mark.unit


def test_scheduler_runs_scan() -> None:
    scanner = Mock()
    scanner.scan.return_value = SyncResult(processed=42)

    scheduler = ScanScheduler(scanner)

    assert scheduler.run_once() == 42


def test_run_once_updates_sync_state() -> None:
    scanner = Mock()
    scanner.scan.return_value = SyncResult(processed=7)
    state = SyncState()

    scheduler = ScanScheduler(scanner, sync_state=state)
    scheduler.run_once()

    assert state.last_sync_photos_processed == 7
    assert state.last_sync_completed_at is not None
    assert state.sync_running is False


def test_run_once_records_completion_timestamp() -> None:
    before = datetime.now(UTC)
    scanner = Mock()
    scanner.scan.return_value = SyncResult(processed=0)
    state = SyncState()

    ScanScheduler(scanner, sync_state=state).run_once()

    assert state.last_sync_completed_at is not None
    assert state.last_sync_completed_at >= before


def test_sync_running_false_after_completion() -> None:
    scanner = Mock()
    scanner.scan.return_value = SyncResult(processed=0)
    state = SyncState()

    ScanScheduler(scanner, sync_state=state).run_once()

    assert state.sync_running is False


def test_sync_state_starts_empty() -> None:
    state = SyncState()

    assert state.last_sync_completed_at is None
    assert state.last_sync_photos_processed is None
    assert state.last_sync_photos_skipped is None
    assert state.last_sync_skipped_files == []
    assert state.sync_running is False


def test_scheduler_uses_private_state_when_none_provided() -> None:
    scanner = Mock()
    scanner.scan.return_value = SyncResult(processed=3)

    scheduler = ScanScheduler(scanner)
    result = scheduler.run_once()

    assert result == 3


def test_run_once_does_not_record_completion_on_failure() -> None:
    scanner = Mock()
    scanner.scan.side_effect = RuntimeError("scan failed")
    state = SyncState()

    with pytest.raises(RuntimeError, match="scan failed"):
        ScanScheduler(scanner, sync_state=state).run_once()

    assert state.sync_running is False
    assert state.last_sync_completed_at is None
    assert state.last_sync_photos_processed is None


def test_run_once_raises_when_already_running() -> None:
    state = SyncState()
    scheduler_ref: list[ScanScheduler] = []

    def reentrant_scan() -> int:
        return scheduler_ref[0].run_once()

    scanner = Mock()
    scanner.scan.side_effect = reentrant_scan

    scheduler = ScanScheduler(scanner, sync_state=state)
    scheduler_ref.append(scheduler)

    with pytest.raises(SyncAlreadyRunningError):
        scheduler.run_once()

    assert state.sync_running is False
    assert state.last_sync_completed_at is None
    assert state.last_sync_photos_processed is None


def test_lock_released_after_successful_run() -> None:
    scanner = Mock()
    scanner.scan.return_value = SyncResult(processed=1)
    scheduler = ScanScheduler(scanner)

    scheduler.run_once()
    result = scheduler.run_once()

    assert result == 1


def test_lock_released_after_failed_run() -> None:
    scanner = Mock()
    scanner.scan.side_effect = [RuntimeError("fail"), SyncResult(processed=3)]
    state = SyncState()
    scheduler = ScanScheduler(scanner, sync_state=state)

    with pytest.raises(RuntimeError):
        scheduler.run_once()

    result = scheduler.run_once()

    assert result == 3
    assert state.last_sync_completed_at is not None


def test_run_once_records_skipped_files() -> None:
    skipped = [SkippedFile(source_path=Path("/photos/bad.heic"), error="UnidentifiedImageError")]
    scanner = Mock()
    scanner.scan.return_value = SyncResult(processed=4, skipped_count=1, skipped_files=skipped)
    state = SyncState()

    result = ScanScheduler(scanner, sync_state=state).run_once()

    assert result == 4
    assert state.last_sync_photos_skipped == 1
    assert state.last_sync_skipped_files == skipped


def test_run_once_clears_skipped_files_from_previous_run() -> None:
    skipped = [SkippedFile(source_path=Path("/photos/bad.heic"), error="UnidentifiedImageError")]
    scanner = Mock()
    scanner.scan.side_effect = [
        SyncResult(processed=4, skipped_count=1, skipped_files=skipped),
        SyncResult(processed=5),
    ]
    state = SyncState()
    scheduler = ScanScheduler(scanner, sync_state=state)

    scheduler.run_once()
    scheduler.run_once()

    assert state.last_sync_photos_skipped == 0
    assert state.last_sync_skipped_files == []
