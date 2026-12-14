"""BYOK runtime model settings for drug_interaction (single-row SQLite)."""

from __future__ import annotations

import base64
import hashlib
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from drug_interaction.domain.model import ModelCallError, ModelConfigError, probe_model
from drug_interaction.domain.store import db_path

ENV_FIELDS = ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY", "LLM_TIMEOUT")


def _secret() -> bytes:
    salt = os.getenv("DRUG_INTERACTION_SETTINGS_SECRET", "drug-interaction-local-settings")
    return hashlib.sha256(salt.encode("utf-8")).digest()


def _xor(data: bytes) -> bytes:
    key = _secret()
    return bytes(byte ^ key[index % len(key)] for index, byte in enumerate(data))


def seal(value: str) -> str:
    nonce = uuid.uuid4().bytes
    return "v1:" + base64.urlsafe_b64encode(nonce + _xor(value.encode("utf-8"))).decode("ascii")


def unseal(token: str) -> str:
    if not token.startswith("v1:"):
        raise ValueError("unsupported sealed key format")
    raw = base64.urlsafe_b64decode(token[3:].encode("ascii"))
    if len(raw) < 17:
        raise ValueError("sealed key is truncated")
    return _xor(raw[16:]).decode("utf-8")


def mask_key(value: str) -> str:
    if not value:
        return ""
    return "••••" + (value[-4:] if len(value) >= 4 else value)


def _env(name: str) -> str:
    return os.getenv(name, "").strip()


class SettingsStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or db_path()
        if self.path.parent != Path("."):
            self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ai_settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    base_url TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    key_sealed TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute("INSERT OR IGNORE INTO ai_settings (id, updated_at) VALUES (1, '')")
            conn.commit()

    def _row(self) -> tuple[str, str, str, str]:
        with sqlite3.connect(self.path) as conn:
            row = conn.execute(
                "SELECT base_url, model, key_sealed, updated_at FROM ai_settings WHERE id = 1"
            ).fetchone()
        return row or ("", "", "", "")

    def _app_key(self) -> str:
        sealed = self._row()[2]
        try:
            return unseal(sealed) if sealed else ""
        except ValueError:
            return ""

    def save(self, base_url: str, model: str, api_key: str | None) -> dict[str, Any]:
        sealed = self._row()[2]
        if api_key is not None and api_key.strip():
            sealed = seal(api_key.strip())
        stamp = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                "UPDATE ai_settings SET base_url = ?, model = ?, key_sealed = ?, updated_at = ? "
                "WHERE id = 1",
                (base_url.strip(), model.strip(), sealed, stamp),
            )
            conn.commit()
        return self.view()

    def clear_key(self) -> dict[str, Any]:
        stamp = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                "UPDATE ai_settings SET key_sealed = '', updated_at = ? WHERE id = 1", (stamp,)
            )
            conn.commit()
        return self.view()

    def view(self) -> dict[str, Any]:
        base_url, model, _sealed, updated = self._row()
        key = self._app_key()
        return {
            "base_url": base_url,
            "model": model,
            "key_masked": mask_key(key),
            "has_key": bool(key),
            "configured": bool(base_url or model or key),
            "updated_at": updated,
        }


def effective_config() -> dict[str, str]:
    """Resolve every model field on every call: non-empty env first, then database."""
    store = SettingsStore()
    app = store.view()
    app_key = store._app_key()
    base_url = _env("LLM_BASE_URL") or app["base_url"]
    model = _env("LLM_MODEL") or app["model"]
    api_key = _env("LLM_API_KEY") or app_key
    timeout = _env("LLM_TIMEOUT") or "60"
    base_source = "env" if _env("LLM_BASE_URL") else ("app" if app["base_url"] else "none")
    model_source = "env" if _env("LLM_MODEL") else ("app" if app["model"] else "none")
    key_source = "env" if _env("LLM_API_KEY") else ("app" if app_key else "none")
    sources = {base_source, model_source, key_source}
    configured_sources = {source for source in sources if source != "none"}
    if configured_sources == {"env"}:
        source = "env"
    elif configured_sources == {"app"}:
        source = "app"
    elif not configured_sources:
        source = "none"
    else:
        source = "mixed"
    env_fields = [name for name in ENV_FIELDS if _env(name)]
    return {
        "base_url": base_url,
        "model": model,
        "api_key": api_key,
        "timeout": timeout,
        "base_url_source": base_source,
        "model_source": model_source,
        "key_source": key_source,
        "source": source,
        "env_fields": env_fields,
    }


def settings_view() -> dict[str, Any]:
    view = SettingsStore().view()
    effective = effective_config()
    view.update(
        {
            "effective_base_url": effective["base_url"],
            "effective_model": effective["model"],
            "effective_key_masked": mask_key(effective["api_key"]),
            "effective_has_key": bool(effective["api_key"]),
            "effective_configured": bool(effective["base_url"] and effective["model"]),
            "effective_timeout": effective["timeout"],
            "base_url_source": effective["base_url_source"],
            "model_source": effective["model_source"],
            "key_source": effective["key_source"],
            "source": effective["source"],
            "env_fields": effective["env_fields"],
        }
    )
    return view


def save_settings(base_url: str, model: str, api_key: str | None = None) -> dict[str, Any]:
    if not base_url.strip() or not model.strip():
        raise ValueError("base_url 与 model 均不能为空")
    SettingsStore().save(base_url, model, api_key)
    return settings_view()


def clear_key() -> dict[str, Any]:
    SettingsStore().clear_key()
    return settings_view()


def probe_saved() -> dict[str, Any]:
    result = probe_model()
    if result.get("status") == "failed":
        raise ModelCallError(str(result.get("detail", "probe failed")))
    if result.get("status") == "absent":
        raise ModelConfigError(str(result.get("detail", "model is not configured")))
    return result


def apply_env() -> dict[str, str]:
    """Compatibility shim: never mutate process environment; return effective values."""
    effective = effective_config()
    return {
        "base_url": effective["base_url"],
        "model": effective["model"],
        "api_key": effective["api_key"],
        "timeout": effective["timeout"],
    }
