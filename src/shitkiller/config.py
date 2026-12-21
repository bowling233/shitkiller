from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class Config:
    qq_app_id: str
    qq_app_secret: str
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_thinking_level: str | None = "HIGH"
    admin_openid: str | None = None
    data_dir: Path = Path("data")
    msg_ttl_hours: int = 168
    verify_cache_ttl_seconds: int = 86400
    alert_cooldown_seconds: int = 1800
    log_level: str = "INFO"


def _str_or_none(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _int_value(data: dict[str, Any], key: str, default: int) -> int:
    raw = data.get(key)
    if raw is None:
        return default
    return int(raw)


def load_config(path: Path | str = Path("config.yaml")) -> Config:
    config_path = Path(path)
    if not config_path.is_file():
        raise RuntimeError(f"Config file not found: {config_path}")

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise RuntimeError(f"Invalid YAML in config file {config_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise RuntimeError(f"Config file {config_path} must contain a YAML mapping")

    qq_section = raw.get("qq")
    if not isinstance(qq_section, dict):
        raise RuntimeError(f"Missing 'qq' section in {config_path}")
    qq_app_id = _str_or_none(qq_section.get("app_id"))
    qq_app_secret = _str_or_none(qq_section.get("app_secret"))
    if not qq_app_id or not qq_app_secret:
        raise RuntimeError(f"'qq.app_id' and 'qq.app_secret' are required in {config_path}")

    gemini_section = raw.get("gemini") or {}
    if not isinstance(gemini_section, dict):
        raise RuntimeError(f"'gemini' section in {config_path} must be a mapping")
    gemini_api_key = _str_or_none(gemini_section.get("api_key"))
    gemini_model = _str_or_none(gemini_section.get("model")) or "gemini-3.5-flash-lite"
    if "thinking_level" not in gemini_section:
        gemini_thinking_level: str | None = "HIGH"
    else:
        raw_level = _str_or_none(gemini_section.get("thinking_level"))
        if raw_level is None or raw_level.lower() in ("none", "off"):
            gemini_thinking_level = None
        else:
            gemini_thinking_level = raw_level.upper()

    admin_openid = _str_or_none(raw.get("admin_openid"))
    data_dir = Path(_str_or_none(raw.get("data_dir")) or "data")
    log_level = (_str_or_none(raw.get("log_level")) or "INFO").upper()

    return Config(
        qq_app_id=qq_app_id,
        qq_app_secret=qq_app_secret,
        gemini_api_key=gemini_api_key,
        gemini_model=gemini_model,
        gemini_thinking_level=gemini_thinking_level,
        admin_openid=admin_openid,
        data_dir=data_dir,
        msg_ttl_hours=_int_value(raw, "msg_ttl_hours", 168),
        verify_cache_ttl_seconds=_int_value(raw, "verify_cache_ttl_seconds", 86400),
        alert_cooldown_seconds=_int_value(raw, "alert_cooldown_seconds", 1800),
        log_level=log_level,
    )
