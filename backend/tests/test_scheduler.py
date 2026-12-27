"""Startup must not block on the first ingest, and ingest runs must never overlap."""
import os
import threading
import time

os.environ.setdefault("DATABASE_URL", "postgresql://unused/unused")

import pytest  # noqa: E402

import scheduler  # noqa: E402


@pytest.fixture
def slow_pipeline(monkeypatch):
    """Replace the real pipeline with one that blocks until released."""
    release = threading.Event()
    started = threading.Event()
    calls = []

    def fake_steps():
        calls.append(time.monotonic())
        started.set()
        release.wait(10)
        return 3

    monkeypatch.setattr(scheduler, "_pipeline_steps", fake_steps)
    yield started, release, calls
    release.set()


@pytest.fixture(autouse=True)
def no_hazard_feeds(monkeypatch):
    # Starting the app would otherwise schedule real USGS/GDACS requests
    monkeypatch.setenv("HAZARD_FEEDS", "false")


@pytest.fixture
def fresh_scheduler(monkeypatch):
    from apscheduler.schedulers.background import BackgroundScheduler
    monkeypatch.setattr(scheduler, "_scheduler", BackgroundScheduler())
    yield
    if scheduler._scheduler.running:
        scheduler.stop()


def test_start_returns_before_first_ingest_finishes(slow_pipeline, fresh_scheduler):
    started, release, calls = slow_pipeline
    t0 = time.monotonic()
    scheduler.start()
    assert time.monotonic() - t0 < 1.0, "start() must not wait for the ingest"

    assert started.wait(5), "first ingest should begin right away in the background"
    assert scheduler.status()["running"] is True

    release.set()
    for _ in range(50):
        if not scheduler.status()["running"]:
            break
        time.sleep(0.1)
    st = scheduler.status()
    assert st["running"] is False and st["last_inserted"] == 3
    assert st["next_run"] is not None and len(calls) == 1


def test_manual_run_is_refused_while_one_is_in_progress(slow_pipeline):
    started, release, _ = slow_pipeline
    t = threading.Thread(target=scheduler.run_pipeline)
    t.start()
    assert started.wait(5)

    with pytest.raises(scheduler.IngestBusy):
        scheduler.run_pipeline(wait=False)
    scheduler.ingest_pipeline()  # scheduled job: skips quietly instead of raising

    release.set()
    t.join(5)
    assert scheduler.run_pipeline(wait=False) == 3


def test_api_serves_health_during_first_ingest(slow_pipeline, fresh_scheduler, monkeypatch):
    import sys
    import types
    monkeypatch.setitem(sys.modules, "gee", types.SimpleNamespace(init=lambda: None, ready=lambda: False))
    sys.modules.pop("main", None)
    import main
    monkeypatch.setattr(main, "init_db", lambda: None)
    from fastapi.testclient import TestClient

    started, release, _ = slow_pipeline
    with TestClient(main.app) as client:        # runs the lifespan (startup)
        assert started.wait(5)
        r = client.get("/health")
        assert r.status_code == 200 and r.json()["ingest"]["running"] is True
        assert client.post("/ingest").status_code == 409
        release.set()
