"""Five-stage deterministic pipeline modules for autofactory."""


from typing import TYPE_CHECKING, Callable

from autofactory.omp_runner import format_omp_progress

if TYPE_CHECKING:
    from autofactory.db import FactoryDB
    from autofactory.models import StageRun


def stage_run_progress(db: "FactoryDB", run: "StageRun") -> Callable[[str], None]:
    """Render one omp JSONL line and append a ``stage_run.progress`` event."""
    last = ""

    def emit(raw_line: str) -> None:
        nonlocal last
        line = format_omp_progress(raw_line)
        if not line or line == last:
            return
        last = line
        db.append_event(
            "stage_run",
            run.id,
            "stage_run.progress",
            actor=run.stage.value,
            payload={"line": line[:1000], "item_id": run.item_id, "stage": run.stage.value},
        )

    return emit
