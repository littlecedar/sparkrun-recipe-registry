"""Five-stage deterministic pipeline modules for autofactory."""

from typing import TYPE_CHECKING, Callable

from autofactory.omp_runner import format_omp_progress

if TYPE_CHECKING:
    from autofactory.db import FactoryDB
    from autofactory.models import StageRun


# One stage run's rendered progress is capped here; past it one event names the full log.
PROGRESS_BUDGET_CHARS = 512 * 1024


def stage_run_progress(db: "FactoryDB", run: "StageRun") -> Callable[[str], None]:
    """Render one omp stream line and append a ``stage_run.progress`` event per line.

    The whole stage run is bounded: once its rendered text reaches
    ``PROGRESS_BUDGET_CHARS`` one event says so and points at the transcript, which
    keeps every byte the viewer's per-event markers cut.
    """
    last = ""
    used = 0
    stopped = False

    def append(line: str) -> None:
        db.append_event(
            "stage_run",
            run.id,
            "stage_run.progress",
            actor=run.stage.value,
            payload={"line": line, "item_id": run.item_id, "stage": run.stage.value},
        )

    def emit(raw_line: str) -> None:
        nonlocal last, used, stopped
        if stopped:
            return
        rendered = format_omp_progress(raw_line)
        if not rendered:
            return
        for line in rendered.splitlines():
            if not line or line == last:
                continue
            if used + len(line) > PROGRESS_BUDGET_CHARS:
                stopped = True
                append(
                    f"progress capped at {PROGRESS_BUDGET_CHARS} chars; full log: "
                    f"{run.log_path or 'the run transcript'}"
                )
                return
            last = line
            used += len(line)
            append(line)

    return emit
