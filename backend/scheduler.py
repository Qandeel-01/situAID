import logging
from apscheduler.schedulers.background import BackgroundScheduler

log = logging.getLogger(__name__)

_scheduler = BackgroundScheduler()


def ingest_pipeline() -> None:
    """Full scheduled pipeline: FIRMS ingest → RAG embed → Telegram alert dispatch."""
    # 1. Ingest
    try:
        from ingest import ingest
        new_ids = ingest()
        log.info("Ingest complete: %d new events", len(new_ids))
    except Exception:
        log.exception("Ingest step failed")
        return

    if not new_ids:
        return

    # 2. RAG embeddings (non-critical — errors are logged inside embed_new_events)
    try:
        from rag import embed_new_events
        embed_new_events(new_ids)
    except Exception:
        log.exception("RAG embed step failed")

    # 3. Alert dispatch (non-critical — errors per-event are caught inside dispatch)
    try:
        from alerts.dispatcher import dispatch
        dispatch()
    except Exception:
        log.exception("Alert dispatch step failed")


def start():
    log.info("Running initial ingest pipeline…")
    ingest_pipeline()

    _scheduler.add_job(ingest_pipeline, "interval", minutes=30, id="ingest_pipeline")
    _scheduler.start()
    log.info("Scheduler started (30-min interval)")


def stop():
    _scheduler.shutdown(wait=False)
