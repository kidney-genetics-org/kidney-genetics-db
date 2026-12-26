"""
Data source configuration settings

This module loads configuration from YAML files with environment variable overrides.
REFACTORED: Using pydantic-settings with YAML sources for external configuration

Maintains 100% backward compatibility with all existing APIs.
"""

import json
import math
from collections.abc import Iterable, Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any, cast

from pydantic_settings import BaseSettings, InitSettingsSource, SettingsConfigDict

from app.core.config import settings
from app.core.logging import get_logger
from app.core.yaml_config_source import MultiYamlConfigSource

logger = get_logger(__name__)


def _finite_float(text: str) -> float:
    """Reject the NaN and Infinity that json accepts, and overflow like 1e999."""
    number = float(text)
    if not math.isfinite(number):
        raise ValueError(f"{text} is not a finite number")
    return number


def _parse_override(name: str, raw: str, current: Any) -> Any:
    """Parse an override as the type of the YAML value it replaces."""
    if isinstance(current, str):
        return raw
    try:
        value = json.loads(raw, parse_float=_finite_float, parse_constant=_finite_float)
    except ValueError:
        value = raw
    if type(current) is int and isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(current, bool) or isinstance(value, bool):
        valid = isinstance(current, bool) and isinstance(value, bool)
    elif isinstance(current, float):
        valid = isinstance(value, (int, float))
    else:
        valid = current is None or isinstance(value, type(current))
    if not valid:
        raise ValueError(f"{name} must be a JSON value of type {type(current).__name__}")
    return value


def _env_overrides(env: Mapping[str, str | None], yaml_data: dict[str, Any]) -> dict[str, Any]:
    """
    Map KG_* variables onto the YAML keys they override.

    Environment names have no reliable case, YAML keys do (PanelApp), so each part is matched
    case-insensitively. A name that matches no YAML key is ignored with a warning; it must not
    create a new source.
    """
    overrides: dict[str, Any] = {}
    for env_name, raw in env.items():
        name = env_name.upper()
        if not name.startswith("KG_") or "__" not in name or raw is None:
            continue
        parts = name.removeprefix("KG_").lower().split("__")
        if parts[0] not in DataSourceConfig.model_fields:
            parts.insert(0, "datasources")

        current: Any = yaml_data
        keys: list[Any] = []
        for part in parts:
            candidates = current if isinstance(current, dict) else {}
            key = next((k for k in candidates if str(k).lower() == part), None)
            if key is None:
                logger.sync_warning("Ignoring override of an unknown configuration key", name=name)
                break
            keys.append(key)
            current = current[key]
        else:
            target = overrides
            for key in keys[:-1]:
                target = target.setdefault(key, {})
            target[keys[-1]] = _parse_override(name, raw, current)
    return overrides


class DataSourceConfig(BaseSettings):
    """
    Main configuration class using pydantic-settings.

    Loads the YAML files in CONFIG_DIR. Environment variables, or lines in .env, override
    single values that exist there:

    - KG_<SOURCE>__<PARAM> for an evidence source, e.g. KG_PANELAPP__CACHE_TTL=7200
    - KG_<SECTION>__<KEY>__<PARAM> for any other section,
      e.g. KG_ANNOTATIONS__CLINVAR__REQUESTS_PER_SECOND=2

    Case does not matter, further `__` reach nested keys, and anything but a string is JSON.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        validate_default=False,  # Don't validate defaults from YAML
    )

    # These will be populated from YAML files
    datasources: dict[str, Any] = {}
    keywords: dict[str, list[str]] = {}
    annotations: dict[str, Any] = {}
    api_defaults: dict[str, Any] = {}
    network_analysis: dict[str, Any] = {}
    enrichment: dict[str, Any] = {}
    visualization: dict[str, Any] = {}
    api: dict[str, Any] = {}

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type["DataSourceConfig"],
        init_settings: Any,
        env_settings: Any,
        dotenv_settings: Any,
        file_secret_settings: Any,
    ) -> tuple[Any, ...]:
        """
        Define source priority: environment, then .env, then the YAML files.

        pydantic-settings deep-merges the returned sources; earlier ones win.
        """
        config_dir = Path(settings.CONFIG_DIR)

        # Load all YAML files
        yaml_source = MultiYamlConfigSource(
            settings_cls,
            yaml_files=[
                config_dir / "datasources.yaml",
                config_dir / "keywords.yaml",
                config_dir / "annotations.yaml",
                config_dir / "api_defaults.yaml",
                config_dir / "network_analysis.yaml",
            ],
        )

        overrides = _env_overrides(
            {**dotenv_settings.env_vars, **env_settings.env_vars}, yaml_source()
        )
        return (init_settings, InitSettingsSource(settings_cls, overrides), yaml_source)


# Singleton instance with caching to ensure configuration is loaded only once
@lru_cache(maxsize=1)
def get_config() -> DataSourceConfig:
    """
    Get the singleton configuration instance.

    Returns:
        DataSourceConfig instance with loaded configuration
    """
    try:
        config = DataSourceConfig()
        logger.sync_info(
            "Configuration loaded successfully",
            datasources=len(config.datasources),
            keywords=len(config.keywords),
            annotations=len(config.annotations),
            api_defaults=len(config.api_defaults),
            network_analysis=len(config.network_analysis),
            enrichment=len(config.enrichment),
            visualization=len(config.visualization),
            api=len(config.api),
        )
        return config
    except Exception as e:
        logger.sync_error("Failed to load configuration", error=str(e))
        # Return default configuration to maintain backward compatibility
        return DataSourceConfig()


# Apply keyword configuration to data sources
def _apply_keywords_to_sources() -> None:
    """Apply shared keyword configuration to relevant data sources."""
    config = get_config()
    kidney_keywords = config.keywords.get("kidney", [])

    # Apply keywords to sources that need them
    for source_name in ["PanelApp", "GenCC"]:
        if source_name in config.datasources:
            config.datasources[source_name]["kidney_keywords"] = kidney_keywords


def matches_kidney_keyword(text: str, keywords: Iterable[str] | None = None) -> bool:
    """Return True if text contains a kidney keyword (default: keywords.yaml ``kidney``).

    Terms under ``kidney_exclude`` (e.g. "adrenal") are blanked out first, so they never
    match but do not veto a real kidney term elsewhere in the text. Keywords stay substring
    matches on purpose: word-start matching would drop compounds such as
    "oculocerebrorenal" (OCRL) and "branchiootorenal" (EYA1) (#369).
    """
    config = get_config()
    text = text.lower()
    for term in config.keywords.get("kidney_exclude", []):
        text = text.replace(term, " ")
    words = config.keywords.get("kidney", []) if keywords is None else keywords
    return any(keyword in text for keyword in words)


# Initialize configuration and apply keywords
_config = get_config()
_apply_keywords_to_sources()

# =============================================================================
# BACKWARD COMPATIBILITY EXPORTS - MAINTAIN EXACT SAME API
# =============================================================================

# Main configuration dictionaries - same structure as before
DATA_SOURCE_CONFIG: dict[str, dict[str, Any]] = _config.datasources

# Internal process configurations - kept hardcoded as they're internal only
INTERNAL_PROCESS_CONFIG: dict[str, dict[str, Any]] = {
    "annotation_pipeline": {
        "display_name": "Gene Annotation Pipeline",
        "description": (
            "Annotates every gene from 11 sources (HGNC, gnomAD, ClinVar, HPO, MONDO and "
            "others), then refreshes the score views"
        ),
        "category": "internal_process",
        "icon": "mdi-cog",
    },
    "Evidence_Aggregation": {
        "display_name": "Evidence Aggregation",
        "description": "Combines and scores evidence from all data sources",
        "category": "internal_process",
        "icon": "mdi-chart-timeline-variant",
    },
    "HGNC_Normalization": {
        "display_name": "HGNC Normalization",
        "description": "Normalizes gene symbols using HGNC database",
        "category": "internal_process",
        "icon": "mdi-format-align-center",
    },
}

# Annotation source configurations
ANNOTATION_SOURCE_CONFIG: dict[str, dict[str, Any]] = _config.annotations

# Common annotation configuration
ANNOTATION_COMMON_CONFIG = _config.annotations.get("common", {})

# API default configurations
API_DEFAULTS_CONFIG: dict[str, Any] = _config.api_defaults

# List of sources that support automatic updates
AUTO_UPDATE_SOURCES = [
    source for source, config in DATA_SOURCE_CONFIG.items() if config.get("auto_update", False)
]

# List of sources in priority order
PRIORITY_ORDERED_SOURCES = sorted(
    DATA_SOURCE_CONFIG.keys(), key=lambda x: DATA_SOURCE_CONFIG[x].get("priority", 999)
)

# =============================================================================
# HELPER FUNCTIONS - ALL REMAIN UNCHANGED FOR BACKWARD COMPATIBILITY
# =============================================================================


def get_source_config(source_name: str) -> dict[str, Any] | None:
    """Get configuration for a specific data source"""
    return DATA_SOURCE_CONFIG.get(source_name)


def get_all_source_names() -> list[str]:
    """Get list of all configured data source names"""
    return list(DATA_SOURCE_CONFIG.keys())


def get_auto_update_sources() -> list[str]:
    """Get list of sources that support automatic updates"""
    return AUTO_UPDATE_SOURCES.copy()


def is_source_configured(source_name: str) -> bool:
    """Check if a data source is configured"""
    return source_name in DATA_SOURCE_CONFIG


def get_source_parameter(source_name: str, param_name: str, default: Any = None) -> Any:
    """
    Get a specific parameter for a data source.

    Args:
        source_name: Name of the data source
        param_name: Name of the parameter
        default: Default value if parameter not found

    Returns:
        Parameter value or default
    """
    config = get_source_config(source_name)
    if config:
        # Handle nested parameters with dot notation
        if "." in param_name:
            keys = param_name.split(".")
            value = config
            for key in keys:
                if isinstance(value, dict):
                    value = value.get(key, {})
                else:
                    return default
            return value if value != {} else default
        else:
            # Direct parameter access
            return config.get(param_name, default)
    return default


def get_internal_process_config(process_name: str) -> dict[str, Any] | None:
    """Get configuration for a specific internal process"""
    return INTERNAL_PROCESS_CONFIG.get(process_name)


def get_source_cache_ttl(source_name: str) -> int:
    """
    Get cache TTL for a data source.

    Args:
        source_name: Name of the data source

    Returns:
        Cache TTL in seconds, defaults to 3600 (1 hour)
    """
    return cast(int, get_source_parameter(source_name, "cache_ttl", 3600))


def get_source_api_url(source_name: str) -> str | None:
    """
    Get API URL for a data source.

    Args:
        source_name: Name of the data source

    Returns:
        API URL or None
    """
    result = get_source_parameter(source_name, "api_url")
    if result is None:
        return None
    return cast(str, result)


def get_annotation_config(source_name: str) -> dict[str, Any] | None:
    """Get configuration for a specific annotation source"""
    return ANNOTATION_SOURCE_CONFIG.get(source_name)
