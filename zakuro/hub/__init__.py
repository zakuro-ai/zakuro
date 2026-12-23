"""Resolve the Zakuro hub API base URL.

Order of precedence:
    1. an explicit ``url`` argument,
    2. the ``ZAKURO_API_URL`` environment variable,
    3. ``ZAKURO_ENV`` (``staging``/``stg``/``stage`` -> staging, ``production``/``prod`` -> prod,
       ``lab`` -> configured ``Config.hub_url`` if customized else ``http://localhost:8000``),
    4. the configured ``Config.hub_url`` (``ZAKURO_HUB_URL`` / config file),
       which defaults to production.
"""

from __future__ import annotations

import os

PROD_API_URL = "https://hub.zakuro-ai.com"
STAGING_API_URL = "https://stg.api.zakuro-ai.com"
LAB_API_URL = "http://localhost:8000"

_ENV_URLS = {
    "prod": PROD_API_URL,
    "production": PROD_API_URL,
    "stg": STAGING_API_URL,
    "staging": STAGING_API_URL,
    "stage": STAGING_API_URL,
    "lab": LAB_API_URL,
}


def resolve_hub_url(url: str | None = None) -> str:
    """Return the hub API base URL, without a trailing slash."""
    if url:
        return url.rstrip("/")
    env_url = (os.environ.get("ZAKURO_API_URL") or "").strip()
    if env_url:
        return env_url.rstrip("/")
    env_name = (os.environ.get("ZAKURO_ENV") or "").strip().lower()
    if env_name == "lab":
        from zakuro.config import Config

        configured = (Config.load().hub_url or "").strip().rstrip("/")
        if configured and configured != PROD_API_URL:
            return configured
        return LAB_API_URL
    if env_name in _ENV_URLS:
        return _ENV_URLS[env_name]

    from zakuro.config import Config

    return (Config.load().hub_url or PROD_API_URL).rstrip("/")


# The public package ships legacy torch checkpoint helpers in
# ``zakuro/hub/functional.py`` (``restart_from``, ``restart_from_hub``,
# ``load_ckpt``, ``download_model``) that were re-exported here with
# ``from .functional import *``. They need torch, which the SDK does not
# depend on, so they are resolved lazily: ``import zakuro.hub`` stays cheap and
# the names still resolve wherever that module is installed.
_LEGACY_FUNCTIONAL = frozenset({"restart_from", "restart_from_hub", "load_ckpt", "download_model"})


def __getattr__(name: str) -> object:
    if name in _LEGACY_FUNCTIONAL:
        import importlib

        try:
            functional = importlib.import_module(f"{__name__}.functional")
        except ImportError as exc:
            raise AttributeError(
                f"zakuro.hub.{name} needs the legacy hub helpers (torch, gnutools, requests)"
            ) from exc
        return getattr(functional, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
