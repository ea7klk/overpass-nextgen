import json
import pytest
from overpass_nextgen.config import Config, ConfigError, load_config

def write(tmp_path, data):
    p = tmp_path / "c.json"
    p.write_text(json.dumps(data))
    return p

BASE = {
    "tag_key_prefix": "communication:amateur_radio",
    "database_url": "postgresql://x/y",
    "state_dir": "/tmp/state",
    "minute_base_url": "https://planet.openstreetmap.org/replication/minute/",
    "overpass_base_url": "https://overpass.openstreetmap.fr/api/interpreter",
    "overpass_user_agent": "overpass-nextgen/1.5 (+https://example.org; a@example.org)",
    "overpass_referer": "https://example.org",
    "overpass_contact": "a@example.org",
    "request_interval_min_seconds": 60,
    "request_interval_max_seconds": 240,
}

def test_loads_and_exposes_fields(tmp_path):
    cfg = load_config(write(tmp_path, BASE))
    assert cfg.tag_key_prefix == "communication:amateur_radio"
    assert cfg.overpass_base_url == "https://overpass.openstreetmap.fr/api/interpreter"
    assert cfg.request_interval_min_seconds == 60
    assert cfg.request_interval_max_seconds == 240

def test_reports_all_missing_keys_at_once(tmp_path):
    data = dict(BASE)
    del data["database_url"]
    del data["overpass_base_url"]
    with pytest.raises(ConfigError) as e:
        load_config(write(tmp_path, data))
    msg = str(e.value)
    assert "database_url" in msg and "overpass_base_url" in msg

def test_rejects_an_overpass_url_that_is_not_http(tmp_path):
    data = dict(BASE, overpass_base_url="overpass.example/api")
    with pytest.raises(ConfigError, match="overpass_base_url"):
        load_config(write(tmp_path, data))

def test_defaults(tmp_path):
    cfg = load_config(write(tmp_path, BASE))
    assert cfg.retry_initial_seconds == 15
    assert cfg.retry_max_seconds == 900
    assert cfg.retry_jitter_seconds == 10
    assert cfg.max_resolve_depth == 4

def test_rejects_interval_below_one_minute(tmp_path):
    data = dict(BASE, request_interval_min_seconds=59)
    with pytest.raises(ConfigError, match="request_interval_min_seconds"):
        load_config(write(tmp_path, data))

def test_rejects_interval_above_four_minutes(tmp_path):
    data = dict(BASE, request_interval_max_seconds=241)
    with pytest.raises(ConfigError, match="request_interval_max_seconds"):
        load_config(write(tmp_path, data))

def test_rejects_a_max_below_the_min(tmp_path):
    data = dict(BASE, request_interval_min_seconds=120, request_interval_max_seconds=90)
    with pytest.raises(ConfigError, match="must be >="):
        load_config(write(tmp_path, data))

def test_randomised_interval_defaults(tmp_path):
    data = dict(BASE)
    del data["request_interval_min_seconds"]
    del data["request_interval_max_seconds"]
    cfg = load_config(write(tmp_path, data))
    assert (cfg.request_interval_min_seconds, cfg.request_interval_max_seconds) == (60.0, 240.0)

def test_rejects_bad_retry_values(tmp_path):
    with pytest.raises(ConfigError, match="retry_initial_seconds"):
        load_config(write(tmp_path, dict(BASE, retry_initial_seconds=0)))
    with pytest.raises(ConfigError, match="retry_jitter_seconds"):
        load_config(write(tmp_path, dict(BASE, retry_jitter_seconds=-1)))

def test_rejects_bad_prefix_type(tmp_path):
    data = dict(BASE, tag_key_prefix=7)
    with pytest.raises(ConfigError, match="tag_key_prefix"):
        load_config(write(tmp_path, data))


def test_env_reference_is_resolved(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_DB_URL", "postgresql://from/env")
    data = dict(BASE, database_url="env:MY_DB_URL")
    assert load_config(write(tmp_path, data)).database_url == "postgresql://from/env"

def test_env_reference_missing_is_an_error(tmp_path, monkeypatch):
    monkeypatch.delenv("NOPE_DB_URL", raising=False)
    with pytest.raises(ConfigError, match="NOPE_DB_URL"):
        load_config(write(tmp_path, dict(BASE, database_url="env:NOPE_DB_URL")))
