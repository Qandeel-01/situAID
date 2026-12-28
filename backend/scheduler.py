"""
Background ingest scheduler.

start() returns immediately: the first pipeline run is scheduled to begin at once
on the scheduler's worker thread instead of running inside the API's startup, so
the API serves requests (health, map, chat) while the first FIRMS fetch is still
in progress. Runs never overlap: a single lock is shared by the scheduled job and
the manual POST /ingest endpoint.
"""
import logging
import os
import threading
from datetime import datetime, timezone

from apscheduler.schedulers.background import BackgroundScheduler

log = logging.getLogger(__name__)

INTERVAL_MINUTES = 30
HAZARD_INTERVAL_MINUTES = 15

_scheduler = BackgroundScheduler()
_run_lock = threading.Lock()
_status: dict = {
    "running": False,
    "last_started": None,
    "last_finished": None,
    "last_inserted": None,
    "last_error": None,
}


_hazard_lock = threading.Lock()
_hazard_status: dict = {
    "running": False,
    "last_started": None,
    "last_finished": None,
    "last_counts": None,
    "last_error": None,
}


class IngestBusy(RuntimeError):
    """Raised when an ingest is requested while another one is still running."""


def _snapshot(state: dict, job_id: str) -> dict:
    s = dict(state)
    job = _scheduler.get_job(job_id) if _scheduler.running else None
    s["next_run"] = job.next_run_time if job else None
    return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in s.items()}


def status() -> dict:
    """Snapshot of the FIRMS ingest pipeline state, for GET /health."""
    return _snapshot(_status, "ingest_pipeline")


def hazard_status() -> dict:
    """Snapshot of the USGS/GDACS feed state, for GET /health."""
    return _snapshot(_hazard_status, "hazard_feeds")


def run_hazard_feeds() -> None:
    """Fetch USGS + GDACS, then dispatch alerts. Skips if a run is in progress."""
    if not _hazard_lock.acquire(blocking=False):
        log.info("Skipping hazard feeds: a run is already in progress")
        return
    try:
        _hazard_status.update(running=True, last_started=datetime.now(timezone.utc), last_error=None)
        try:
            from hazard_feeds import ingest_hazards
            counts = ingest_hazards()
            counts.pop("new_ids", None)
            _hazard_status["last_counts"] = counts
        except Exception as exc:
            _hazard_status["last_error"] = str(exc)
            log.exception("Hazard feed run failed")
        try:
            from alerts.dispatcher import dispatch
            dispatch()
        except Exception:
            log.exception("Alert dispatch after hazard feeds failed")
        # People in each current disaster's impact zone (population rasters are
        # downloaded per country on first use, so the first run is the slow one)
        if os.environ.get("IMPACT_REFRESH", "true").lower() not in ("0", "false", "no"):
            try:
                import countries
                from db import SessionLocal
                from impact import refresh_current
                with SessionLocal() as db:
                    countries.ensure_loaded(db)
                    _hazard_status["impacts_computed"] = refresh_current(db)
            except Exception:
                log.exception("Impact refresh failed")
    finally:
        _hazard_status.update(running=False, last_finished=datetime.now(timezone.utc))
        _hazard_lock.release()


def _pipeline_steps() -> int:
    """
    FIRMS ingest → fire clustering → RAG embed → Telegram alert dispatch.
    Returns the number of new events. Caller must hold _run_lock.
    """
    # 1. Ingest
    new_ids: list[int] = []
    try:
        from ingest import ingest
        new_ids = ingest()
        log.info("Ingest complete: %d new events", len(new_ids))
    except Exception as exc:
        _status["last_error"] = f"ingest: {exc}"
        log.exception("Ingest step failed")

    # 1b. Drop old raw detections (worldwide that is ~100k rows a day); incidents stay
    try:
        from ingest import purge_old_fires
        purge_old_fires()
    except Exception:
        log.exception("Fire retention purge failed")

    # 2. Group fire pixels into incidents. Runs every cycle (it is a no-op when
    #    nothing is unassigned) so a failed run is repaired by the next one.
    try:
        from clustering import assign_incidents
        assign_incidents()
    except Exception as exc:
        _status["last_error"] = f"clustering: {exc}"
        log.exception("Fire clustering step failed")

    if new_ids:
        # 3. RAG embeddings (non-critical — errors are logged inside embed_new_events)
        try:
            from rag import embed_new_events
            embed_new_events(new_ids)
        except Exception:
            log.exception("RAG embed step failed")

    # 4. Alert dispatch runs every cycle, not only after new fires: floods stored
    #    by the chat agent and sends that failed last cycle also need dispatching.
    try:
        from alerts.dispatcher import dispatch
        dispatch()
    except Exception:
        log.exception("Alert dispatch step failed")

    return len(new_ids)


def run_pipeline(wait: bool = True) -> int:
    """
    Run the full pipeline once, never concurrently with another run.
    With wait=False, raises IngestBusy instead of waiting for a run in progress.
    """
    if not _run_lock.acquire(blocking=wait):
        raise IngestBusy("An ingest run is already in progress")
    try:
        _status.update(running=True, last_started=datetime.now(timezone.utc), last_error=None)
        inserted = _pipeline_steps()
        _status["last_inserted"] = inserted
        return inserted
    finally:
        _status.update(running=False, last_finished=datetime.now(timezone.utc))
        _run_lock.release()


def ingest_pipeline() -> None:
    """Scheduled job entry point. Skips the cycle if a manual run is still going."""
    try:
        run_pipeline(wait=False)
    except IngestBusy:
        log.info("Skipping scheduled ingest: a run is already in progress")


def run_history_backfill() -> None:
    """Load (or resume) the USGS/GDACS archive; later runs refresh the current month."""
    try:
        from history import backfill
        backfill()
    except Exception:
        log.exception("History backfill run failed")


def start() -> None:
    """Start the scheduler; the first run begins immediately in the background."""
    _scheduler.add_job(
        ingest_pipeline,
        "interval",
        minutes=INTERVAL_MINUTES,
        id="ingest_pipeline",
        next_run_time=datetime.now(timezone.utc),
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    if os.environ.get("HAZARD_FEEDS", "true").lower() not in ("0", "false", "no"):
        _scheduler.add_job(
            run_hazard_feeds,
            "interval",
            minutes=HAZARD_INTERVAL_MINUTES,
            id="hazard_feeds",
            next_run_time=datetime.now(timezone.utc),
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
    if os.environ.get("HISTORY_BACKFILL", "true").lower() not in ("0", "false", "no"):
        from datetime import timedelta
        _scheduler.add_job(
            run_history_backfill,
            "interval",
            hours=24,
            id="history_backfill",
            # Let the live feeds go first; the archive load takes a while
            next_run_time=datetime.now(timezone.utc) + timedelta(minutes=1),
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
    _scheduler.start()
    log.info("Scheduler started: first ingest running in background, then every %d min",
             INTERVAL_MINUTES)


def stop() -> None:
    _scheduler.shutdown(wait=False)
