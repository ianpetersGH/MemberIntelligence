"""``run_state`` — resumability and idempotency (Tech §1).

``run_state(run_id, record_id, stage, status, cost, completed_at)`` is what makes a crashed
run restartable: the runner skips any ``(record, stage)`` already complete. Combined with
the research cache, that is the whole of "a resumed run never pays twice" (FR2) — the cache
stops a repeated call, run_state stops a repeated *stage*, and neither alone is enough.

Only ``advanced`` counts as complete. A stage that cut, deferred, held on budget or errored
did not finish its work, so a resumed run re-enters it — which is also why stage functions
must be safe to re-enter after a crash mid-write (Architecture C.3; store transactions make
partial writes invisible).

Two implementations ship. :class:`InMemoryRunStateStore` is what tests use.
:class:`JsonFileRunStateStore` survives ``kill -9``, which is what makes the CLI's
resumability real rather than demonstrated: ``run_state`` is the orchestrator's own table
(Architecture C.2), so it does not have to wait for Postgres to become durable.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, runtime_checkable

from mip_contracts.domain import RunStateRow
from mip_contracts.enums import StageStatus
from mip_contracts.ids import HouseholdId, Money, RunId


def _now() -> datetime:
    return datetime.now(tz=UTC)


@runtime_checkable
class RunStateStore(Protocol):
    """``run_state``'s single writer is the orchestrator (Architecture C.2)."""

    def record(self, row: RunStateRow) -> None: ...

    def rows(self, run_id: RunId | None = None) -> list[RunStateRow]: ...

    def completed(self, run_id: RunId, record: HouseholdId) -> set[str]: ...


class _DurableRunStateStore(Protocol):
    """The narrow store capability used by the durable adapter."""

    def record_run_state(self, row: RunStateRow) -> None: ...

    def run_state_rows(self) -> list[RunStateRow]: ...

    def run_state_for(self, run_id: RunId, record_id: HouseholdId) -> list[RunStateRow]: ...


def _completed_from(rows: list[RunStateRow], run_id: RunId, record: HouseholdId) -> set[str]:
    return {
        row.stage
        for row in rows
        if row.run_id == run_id
        and row.record_id == record
        and row.status is StageStatus.advanced
        and row.completed_at is not None
    }


def completion_row(
    run_id: RunId,
    record: HouseholdId,
    stage: str,
    status: StageStatus,
    cost: Money,
    *,
    at: datetime | None = None,
) -> RunStateRow:
    """Build one concluded stage-attempt row.

    ``completed_at`` dates the outcome for durable accounting, including paid work that
    cut or deferred. It is not by itself an idempotency marker: :func:`_completed_from`
    deliberately requires both ``advanced`` status and a timestamp before a resumed run
    may skip the stage.
    """
    return RunStateRow(
        run_id=run_id,
        record_id=record,
        stage=stage,
        status=status,
        cost=Money(cost),
        completed_at=at or _now(),
    )


class InMemoryRunStateStore:
    """Rows in a list. Resumable within a process, which is what most tests need."""

    def __init__(self, rows: list[RunStateRow] | None = None) -> None:
        self._rows: list[RunStateRow] = list(rows or [])

    def record(self, row: RunStateRow) -> None:
        self._rows.append(row)

    def rows(self, run_id: RunId | None = None) -> list[RunStateRow]:
        if run_id is None:
            return list(self._rows)
        return [row for row in self._rows if row.run_id == run_id]

    def completed(self, run_id: RunId, record: HouseholdId) -> set[str]:
        return _completed_from(self._rows, run_id, record)

    def records_in(self, run_id: RunId) -> list[HouseholdId]:
        seen: list[HouseholdId] = []
        for row in self._rows:
            if row.run_id == run_id and row.record_id not in seen:
                seen.append(row.record_id)
        return seen


class JsonFileRunStateStore:
    """Append-only attempt rows in a JSON file, flushed on every write.

    Flushing per row rather than per run is the point: a run killed between two stages must
    leave the first one recorded. The write is atomic (temp file + replace) so a kill
    *during* the flush cannot leave a truncated file that loses the whole history.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._rows: list[RunStateRow] = self._read()

    def _read(self) -> list[RunStateRow]:
        if not self.path.exists():
            return []
        try:
            payload = json.loads(self.path.read_text() or "[]")
        except json.JSONDecodeError:
            return []
        return [RunStateRow.model_validate(row) for row in payload]

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps([row.model_dump(mode="json") for row in self._rows], indent=2)
        handle, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        try:
            with os.fdopen(handle, "w") as fh:
                fh.write(payload)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def record(self, row: RunStateRow) -> None:
        self._rows.append(row)
        self._flush()

    def rows(self, run_id: RunId | None = None) -> list[RunStateRow]:
        if run_id is None:
            return list(self._rows)
        return [row for row in self._rows if row.run_id == run_id]

    def completed(self, run_id: RunId, record: HouseholdId) -> set[str]:
        return _completed_from(self._rows, run_id, record)

    def records_in(self, run_id: RunId) -> list[HouseholdId]:
        seen: list[HouseholdId] = []
        for row in self._rows:
            if row.run_id == run_id and row.record_id not in seen:
                seen.append(row.record_id)
        return seen


class StoreRunStateStore:
    """``run_state`` in the real store.

    ``contracts`` froze :class:`~mip_contracts.domain.RunStateRow` and the writer-registry
    entry but no protocol for the write, so this adapter is duck-typed on the two methods
    the Postgres store exposes — ``record_run_state`` and ``run_state_for``. It is the
    named seam between this component and ``store``.

    Phase 5.4's store-owned ``run_state_rows()`` reader is the source for ``rows()`` so a
    fresh process sees every attempt written by an earlier one. ``completed()`` uses the
    store's latest-per-stage projection, keeping current resume state separate from the
    append-only accounting history. The process-local record index is retained only for
    the legacy ``records_in()`` helper.
    """

    def __init__(self, store: _DurableRunStateStore) -> None:
        self.store = store
        self._records: dict[RunId, list[HouseholdId]] = {}

    def record(self, row: RunStateRow) -> None:
        self.store.record_run_state(row)  # type: ignore[attr-defined]
        seen = self._records.setdefault(row.run_id, [])
        if row.record_id not in seen:
            seen.append(row.record_id)

    def rows(self, run_id: RunId | None = None) -> list[RunStateRow]:
        rows = list(self.store.run_state_rows())
        if run_id is None:
            return rows
        return [row for row in rows if row.run_id == run_id]

    def completed(self, run_id: RunId, record: HouseholdId) -> set[str]:
        rows = list(self.store.run_state_for(run_id, record))  # type: ignore[attr-defined]
        self._records.setdefault(run_id, [])
        if rows and record not in self._records[run_id]:
            self._records[run_id].append(record)
        return _completed_from(rows, run_id, record)

    def records_in(self, run_id: RunId) -> list[HouseholdId]:
        return list(self._records.get(run_id, []))


def run_id_for(record: HouseholdId | str, *, attempt: int = 0) -> RunId:
    """One open run per record in the MVP.

    A stable id is what makes ``mip run <household>`` resume rather than restart — the
    operator re-invoking the same command after a crash means "carry on", which is the only
    reading that makes the AC ("killed and resumed completes without re-running completed
    stages") true from the command line. ``--restart`` bumps ``attempt`` for a clean run.
    """
    suffix = "" if attempt == 0 else f"-{attempt}"
    return RunId(f"run-{record}{suffix}")


__all__ = [
    "InMemoryRunStateStore",
    "JsonFileRunStateStore",
    "RunStateStore",
    "StoreRunStateStore",
    "completion_row",
    "run_id_for",
]
