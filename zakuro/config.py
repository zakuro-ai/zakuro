"""Configuration management for Zakuro."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

# Stat-validated cache for parsed YAML config files so repeated Config.load()
# calls on the RPC hot path do not re-parse YAML from disk on every request.
_yaml_cache_lock = threading.Lock()
_yaml_cache: dict[str, tuple[int, int, dict[str, Any]]] = {}


def _load_yaml_cached(path: Path) -> dict[str, Any]:
    """Load a YAML config file, reusing the parsed dict while mtime+size match."""
    try:
        st = path.stat()
    except OSError:
        return {}
    key = str(path)
    with _yaml_cache_lock:
        cached = _yaml_cache.get(key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]
    with open(path) as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        data = {}
    with _yaml_cache_lock:
        _yaml_cache[key] = (st.st_mtime_ns, st.st_size, data)
    return data


@dataclass
class Config:
    """
    Zakuro configuration.

    Loads from (in order of precedence):
    1. Environment variables (ZAKURO_*)
    2. ./zakuro.yaml (project-local)
    3. ~/.zakuro/config.yaml (user-level)
    4. Default values

    Example:
        >>> config = Config.load()
        >>> print(config.default_host)
        'localhost'
    """

    # Broker settings (local broker; there is no public broker -- remote
    # inference goes through the hub, see ``hub_url``)
    default_host: str = "localhost"
    default_port: int = 9000

    # Authentication
    auth_token: str | None = None

    # Storage (MinIO)
    storage_host: str = "localhost:9000"
    storage_access_key: str = ""
    storage_secret_key: str = ""
    storage_secure: bool = False

    # Tailscale (deprecated, ignored: worker discovery is zc-first, ZAK-0015)
    tailscale_enabled: bool = True
    tailscale_auth_key: str | None = None

    # Hub settings
    hub_url: str = "https://hub.zakuro-ai.com"
    cache_dir: str = field(default_factory=lambda: str(Path.home() / ".zakuro"))

    @classmethod
    def load(cls) -> Config:
        """Load configuration from files and environment."""
        config = cls()

        # Load from config files (lowest to highest priority)
        for path in [
            Path.home() / ".zakuro" / "config.yaml",
            Path("./zakuro.yaml"),
        ]:
            if path.exists():
                data = _load_yaml_cached(path)
                if data:
                    config = cls._merge(config, data)

        # Override with environment variables (highest priority)
        config = cls._load_env(config)

        return config

    @classmethod
    def _merge(cls, config: Config, data: dict[str, Any]) -> Config:
        """Merge dictionary into config."""
        # Map YAML keys to config attributes
        key_map = {
            "host": "default_host",
            "port": "default_port",
            "auth": "auth_token",
            "storage": None,  # Nested
            "tailscale": None,  # Nested
            "hub": None,  # Nested
        }

        for key, value in data.items():
            if key == "storage" and isinstance(value, dict):
                for sk, sv in value.items():
                    attr = f"storage_{sk}"
                    if hasattr(config, attr):
                        setattr(config, attr, sv)
            elif key == "tailscale" and isinstance(value, dict):
                for tk, tv in value.items():
                    attr = f"tailscale_{tk}"
                    if hasattr(config, attr):
                        setattr(config, attr, tv)
            elif key == "hub" and isinstance(value, dict):
                if "url" in value:
                    config.hub_url = value["url"]
                if "cache_dir" in value:
                    config.cache_dir = value["cache_dir"]
            elif key in key_map and (mapped := key_map[key]):
                setattr(config, mapped, value)
            elif hasattr(config, key):
                setattr(config, key, value)

        return config

    @classmethod
    def _load_env(cls, config: Config) -> Config:
        """Load from environment variables."""
        env_map: dict[str, str | tuple[str, Callable[[Any], Any]]] = {
            "ZAKURO_HOST": "default_host",
            "ZAKURO_PORT": ("default_port", int),
            "ZAKURO_AUTH": "auth_token",
            "ZAKURO_STORAGE_HOST": "storage_host",
            "ZAKURO_STORAGE_ACCESS_KEY": "storage_access_key",
            "ZAKURO_STORAGE_SECRET_KEY": "storage_secret_key",
            "ZAKURO_STORAGE_SECURE": ("storage_secure", lambda x: x.lower() == "true"),
            "ZAKURO_HUB_URL": "hub_url",
            "ZAKURO_CACHE_DIR": "cache_dir",
            "TAILSCALE_AUTHKEY": "tailscale_auth_key",
            "TAILSCALE_ENABLED": ("tailscale_enabled", lambda x: x.lower() == "true"),
        }

        for env_var, target in env_map.items():
            value = os.environ.get(env_var)
            if value:
                if isinstance(target, tuple):
                    attr, converter = target
                    setattr(config, attr, converter(value))
                else:
                    setattr(config, target, value)

        return config

    def to_dict(self) -> dict[str, Any]:
        """Convert config to dictionary."""
        return {
            "default_host": self.default_host,
            "default_port": self.default_port,
            "auth_token": "***" if self.auth_token else None,
            "storage_host": self.storage_host,
            "tailscale_enabled": self.tailscale_enabled,
            "hub_url": self.hub_url,
            "cache_dir": self.cache_dir,
        }

    def __repr__(self) -> str:
        return f"Config(host='{self.default_host}', port={self.default_port})"


USER_CONFIG_PATH: Path = Path.home() / ".zakuro" / "config.yaml"


def load_user_config(path: Path | None = None) -> Config:
    """Load only ``~/.zakuro/config.yaml`` (no env, no project-local file).

    Returns a default ``Config`` when the file does not exist. Unlike
    ``Config.load()``, this never consults environment variables — the wizard
    needs the on-disk state as the single source of truth.
    """
    target = path if path is not None else USER_CONFIG_PATH
    config = Config()
    if target.exists():
        with open(target, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        config = Config._merge(config, data)
    return config


def write_user_config(config: Config, path: Path | None = None) -> Path:
    """Write ``config`` to ``~/.zakuro/config.yaml`` with mode 0600.

    Creates the parent directory if missing. If the target already exists, it
    is moved to ``<target>.bak`` before the new contents are written. Returns
    the path that was written.
    """
    target = path if path is not None else USER_CONFIG_PATH
    target.parent.mkdir(parents=True, exist_ok=True)

    if target.exists():
        backup = target.with_suffix(target.suffix + ".bak")
        target.replace(backup)

    payload = {
        "default_host": config.default_host,
        "default_port": config.default_port,
        "auth_token": config.auth_token,
        "tailscale_enabled": config.tailscale_enabled,
    }
    # Drop only fields that were never set (None). False is intentionally kept
    # so disabling tailscale persists.
    payload = {k: v for k, v in payload.items() if v is not None}

    with open(target, "w", encoding="utf-8") as f:
        yaml.safe_dump(payload, f, sort_keys=True)
    os.chmod(target, 0o600)
    return target
