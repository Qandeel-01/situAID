import logging
from apscheduler.schedulers.background import BackgroundScheduler

log = logging.getLogger(__name__)

_scheduler = BackgroundScheduler()


def ingest_pipeline() -> None:
    """
    Full scheduled pipeline:
    FIRMS ingest → fire clustering → RAG embed → Telegram alert dispatch.
    """
    # 1. Ingest
    new_ids: list[int] = []
    try:
        from ingest import ingest
        new_ids = ingest()
        log.info("Ingest complete: %d new events", len(new_ids))
    except Exception:
        log.exception("Ingest step failed")

    # 2. Group fire pixels into incidents. Runs every cycle (it is a no-op when
    #    nothing is unassigned) so a failed run is repaired by the next one.
    try:
        from clustering import assign_incidents
        assign_incidents()
    except Exception:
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


def start():
    log.info("Running initial ingest pipeline…")
    ingest_pipeline()

    _scheduler.add_job(ingest_pipeline, "interval", minutes=30, id="ingest_pipeline")
    _scheduler.start()
    log.info("Scheduler started (30-min interval)")


def stop():
    _scheduler.shutdown(wait=False)
