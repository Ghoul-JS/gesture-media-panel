"""Persistence adapters (atomic local JSON configuration storage)."""

from __future__ import annotations

from gesture_media_panel.adapters.persistence.json_config_repository import (
    CONFIG_PATH_ENV_VAR,
    SUPPORTED_SCHEMA_VERSION,
    JsonConfigRepository,
    app_config_from_dict,
    app_config_to_dict,
    resolve_app_data_dir,
    resolve_default_config_path,
)

__all__ = [
    "CONFIG_PATH_ENV_VAR",
    "JsonConfigRepository",
    "SUPPORTED_SCHEMA_VERSION",
    "app_config_from_dict",
    "app_config_to_dict",
    "resolve_app_data_dir",
    "resolve_default_config_path",
]
