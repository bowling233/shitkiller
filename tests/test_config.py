from pathlib import Path

import pytest

from shitkiller.config import load_config


def test_load_full_config(tmp_path: Path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
qq:
  app_id: "102938"
  app_secret: "secret-abc"
gemini:
  api_key: "AIzaXYZ"
  model: "gemini-2.5-pro"
  thinking_level: "medium"
admin_openid: "admin-123"
data_dir: "/tmp/custom-data"
msg_ttl_hours: 72
verify_cache_ttl_seconds: 120
alert_cooldown_seconds: 60
log_level: "debug"
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.qq_app_id == "102938"
    assert cfg.qq_app_secret == "secret-abc"
    assert cfg.gemini_api_key == "AIzaXYZ"
    assert cfg.gemini_model == "gemini-2.5-pro"
    assert cfg.gemini_thinking_level == "MEDIUM"
    assert cfg.admin_openid == "admin-123"
    assert cfg.data_dir == Path("/tmp/custom-data")
    assert cfg.msg_ttl_hours == 72
    assert cfg.verify_cache_ttl_seconds == 120
    assert cfg.alert_cooldown_seconds == 60
    assert cfg.log_level == "DEBUG"


def test_load_minimal_config_defaults_and_ignores_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("QQ_APP_ID", "env-id")
    monkeypatch.setenv("QQ_APP_SECRET", "env-secret")
    monkeypatch.setenv("GEMINI_API_KEY", "env-gemini-key")
    monkeypatch.setenv("ADMIN_OPENID", "env-admin")

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
qq:
  app_id: "yaml-id"
  app_secret: "yaml-secret"
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.qq_app_id == "yaml-id"
    assert cfg.qq_app_secret == "yaml-secret"
    assert cfg.gemini_api_key is None
    assert cfg.gemini_model == "gemini-3.5-flash-lite"
    assert cfg.gemini_thinking_level == "HIGH"
    assert cfg.admin_openid is None
    assert cfg.data_dir == Path("data")
    assert cfg.msg_ttl_hours == 168
    assert cfg.verify_cache_ttl_seconds == 86400
    assert cfg.alert_cooldown_seconds == 1800
    assert cfg.log_level == "INFO"


def test_thinking_level_disabled_when_empty(tmp_path: Path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
qq:
  app_id: "yaml-id"
  app_secret: "yaml-secret"
gemini:
  thinking_level: ""
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.gemini_thinking_level is None


def test_load_missing_file_raises(tmp_path: Path):
    with pytest.raises(RuntimeError, match="not found"):
        load_config(tmp_path / "missing.yaml")


def test_load_missing_qq_credentials_raises(tmp_path: Path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("qq:\n  app_id: ''\n  app_secret: ''\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="qq.app_id"):
        load_config(cfg_file)
