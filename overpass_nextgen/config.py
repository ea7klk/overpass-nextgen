"""Configuration loading and validation.

Validation is strict and complete: one error listing every problem, raised
before anything is written. A typo that surfaced 20 minutes into a bootstrap
would be far more expensive than a startup failure.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REQUIRED = (
    "tag_key_prefix",
    "database_url",
    "state_dir",
    "minute_base_url",
    "osm_api_base",
    "osm_api_user_agent",
    "osm_api_referer",
)

DEFAULTS: dict[str, Any] = {
    "osm_api_max_connections": 2,
    "osm_api_batch_size": 500,
    "max_resolve_depth": 4,
    "retry_initial_seconds": 15,
    "retry_max_seconds": 900,
    "max_resolve_attempts": 20,
    "http_timeout_seconds": 30,
    "shim_max_bbox_area_km2": 50_000_000,
    "shim_max_elements": 4000,
    "planet_path": "/var/lib/overpass-next/planet/planet.osm.pbf",
    "request_interval_min_seconds": 60.0,
    "request_interval_max_seconds": 240.0,
}

# Request spacing is a random draw from [min, max]. The owner asked for at
# least one minute and at most four between requests, with no fixed cadence.
MIN_INTERVAL_SECONDS = 60.0
MAX_INTERVAL_SECONDS = 240.0
MAX_CONNECTIONS = 2


class ConfigError(ValueError):
    """Configuration is missing or invalid."""


@dataclass(frozen=True)
class Config:
    tag_key_prefix: str
    database_url: str
    state_dir: Path
    minute_base_url: str
    osm_api_base: str
    osm_api_user_agent: str
    osm_api_referer: str
    request_interval_min_seconds: float = 60.0
    request_interval_max_seconds: float = 240.0
    osm_api_max_connections: int = 2
    osm_api_batch_size: int = 500
    max_resolve_depth: int = 4
    retry_initial_seconds: int = 15
    retry_max_seconds: int = 900
    max_resolve_attempts: int = 20
    http_timeout_seconds: int = 30
    shim_max_bbox_area_km2: int = 50_000_000
    shim_max_elements: int = 4000
    planet_path: Path = Path("/var/lib/overpass-next/planet/planet.osm.pbf")
    extra: dict[str, Any] = field(default_factory=dict)


def _validate(raw: dict[str, Any]) -> list[str]:
    errors: list[str] = []

    missing = [k for k in REQUIRED if k not in raw]
    if missing:
        errors.append("missing required keys: " + ", ".join(sorted(missing)))

    for key in ("tag_key_prefix", "database_url", "minute_base_url", "osm_api_base",
                "osm_api_user_agent", "osm_api_referer", "state_dir"):
        if key in raw and not isinstance(raw[key], str):
            errors.append(f"{key} must be a string, got {type(raw[key]).__name__}")
        elif key in raw and isinstance(raw[key], str) and not raw[key].strip():
            errors.append(f"{key} must not be empty")

    conns = raw.get("osm_api_max_connections", DEFAULTS["osm_api_max_connections"])
    if not isinstance(conns, int) or conns < 1 or conns > MAX_CONNECTIONS:
        errors.append(
            f"osm_api_max_connections must be 1..{MAX_CONNECTIONS} "
            f"(OSM policy caps download threads at 2), got {conns!r}"
        )

    low = raw.get("request_interval_min_seconds",
                  DEFAULTS["request_interval_min_seconds"])
    high = raw.get("request_interval_max_seconds",
                   DEFAULTS["request_interval_max_seconds"])
    low_ok = isinstance(low, (int, float)) and not isinstance(low, bool)
    high_ok = isinstance(high, (int, float)) and not isinstance(high, bool)
    if not low_ok:
        errors.append("request_interval_min_seconds must be a number")
    if not high_ok:
        errors.append("request_interval_max_seconds must be a number")
    if low_ok and high_ok:
        if low < MIN_INTERVAL_SECONDS:
            errors.append(
                f"request_interval_min_seconds must be >= {MIN_INTERVAL_SECONDS:g}; "
                f"one minute is the owner's lower bound, got {low!r}"
            )
        if high > MAX_INTERVAL_SECONDS:
            errors.append(
                f"request_interval_max_seconds must be <= {MAX_INTERVAL_SECONDS:g}; "
                f"four minutes is the owner's upper bound, got {high!r}"
            )
        if high < low:
            errors.append(
                f"request_interval_max_seconds ({high!r}) must be >= "
                f"request_interval_min_seconds ({low!r})"
            )

    batch = raw.get("osm_api_batch_size", DEFAULTS["osm_api_batch_size"])
    if not isinstance(batch, int) or not 1 <= batch <= 700:
        errors.append(
            f"osm_api_batch_size must be 1..700 (measured URI ceiling ~725), got {batch!r}"
        )

    return errors


def load_config(path: Path | str) -> Config:
    path = Path(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"config file is not valid JSON: {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"config must be a JSON object: {path}")

    errors = _validate(raw)
    if errors:
        raise ConfigError("; ".join(errors))

    # A credential must not live in a ConfigMap. `env:NAME` pulls it from the
    # process environment, which is populated from a SealedSecret.
    url = raw.get("database_url")
    if isinstance(url, str) and url.startswith("env:"):
        name = url[4:]
        resolved = os.environ.get(name)
        if not resolved:
            raise ConfigError(f"database_url refers to unset environment variable {name}")
        raw = {**raw, "database_url": resolved}

    values = {**DEFAULTS, **{k: v for k, v in raw.items() if k in Config.__dataclass_fields__}}
    values["state_dir"] = Path(values["state_dir"])
    values["planet_path"] = Path(values["planet_path"])
    values["request_interval_min_seconds"] = float(values["request_interval_min_seconds"])
    values["request_interval_max_seconds"] = float(values["request_interval_max_seconds"])
    extra = {k: v for k, v in raw.items() if k not in Config.__dataclass_fields__}
    return Config(**values, extra=extra)
