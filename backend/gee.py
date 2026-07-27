"""
Google Earth Engine initialization via service account.

Call gee.init() once at startup; check gee.ready() before calling EE APIs.
"""
import logging
import os

log = logging.getLogger(__name__)

_initialized = False


def init() -> bool:
    global _initialized

    sa = os.environ.get("GEE_SERVICE_ACCOUNT", "").strip()
    key_path = os.environ.get("GEE_KEY_JSON", "").strip()

    if not sa or not key_path:
        log.warning(
            "GEE not configured — flood detection unavailable. "
            "Set GEE_SERVICE_ACCOUNT and GEE_KEY_JSON in .env."
        )
        return False

    if not os.path.exists(key_path):
        log.error("GEE key file not found at '%s'", key_path)
        return False

    try:
        import ee
        credentials = ee.ServiceAccountCredentials(sa, key_path)
        ee.Initialize(credentials)
        _initialized = True
        log.info("Earth Engine initialized (service account: %s)", sa)
        return True
    except Exception as exc:
        log.error("Earth Engine initialization failed: %s", exc)
        return False


def ready() -> bool:
    return _initialized


def require() -> None:
    if not _initialized:
        raise RuntimeError(
            "Google Earth Engine is not initialized. "
            "Set GEE_SERVICE_ACCOUNT and GEE_KEY_JSON in .env, "
            "then mount the key JSON file into the backend container."
        )
