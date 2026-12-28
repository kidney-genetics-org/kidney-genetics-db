"""KG_* environment variables override the YAML data source configuration."""

from pathlib import Path

import pytest

from app.core.config import Settings, settings
from app.core.datasource_config import DataSourceConfig

pytestmark = pytest.mark.unit


@pytest.fixture
def load(monkeypatch, tmp_path):
    """Load the configuration with the given variables, away from the developer's own .env."""
    monkeypatch.setattr(settings, "CONFIG_DIR", str(Path(settings.CONFIG_DIR).resolve()))
    monkeypatch.chdir(tmp_path)

    def _load(**env: str) -> DataSourceConfig:
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        return DataSourceConfig()

    return _load


def test_source_parameter_override_reaches_the_mixed_case_yaml_key(load):
    default = load()
    config = load(KG_PANELAPP__CACHE_TTL="7200", KG_PUBTATOR__SMART_UPDATE__MAX_PAGES="5")

    assert default.datasources["PanelApp"]["cache_ttl"] != 7200
    assert config.datasources["PanelApp"]["cache_ttl"] == 7200
    assert config.datasources["PubTator"]["smart_update"]["max_pages"] == 5

    # Nothing else changes, and no second "panelapp" source appears
    assert config.datasources.keys() == default.datasources.keys()
    config.datasources["PanelApp"]["cache_ttl"] = default.datasources["PanelApp"]["cache_ttl"]
    config.datasources["PubTator"]["smart_update"] = default.datasources["PubTator"]["smart_update"]
    assert config == default


def test_annotation_override(load):
    config = load(KG_ANNOTATIONS__CLINVAR__REQUESTS_PER_SECOND="2")
    assert config.annotations["clinvar"]["requests_per_second"] == 2


def test_section_name_may_be_written_out(load):
    # HPO is an evidence source and an annotation source: the short form means the first
    config = load(
        KG_DATASOURCES__PANELAPP__CACHE_TTL="7300",
        KG_HPO__CACHE_TTL="60",
        KG_ANNOTATIONS__HPO__MAX_RETRIES="1",
    )
    assert config.datasources["PanelApp"]["cache_ttl"] == 7300
    assert config.datasources["HPO"]["cache_ttl"] == 60
    assert config.annotations["hpo"]["max_retries"] == 1


def test_values_take_the_type_of_the_yaml_value(load):
    config = load(
        KG_PANELAPP__UK_API_URL="https://example.org/api",
        KG_PANELAPP__AUTO_UPDATE="false",
        KG_PANELAPP__CONFIDENCE_LEVELS='["green"]',
        KG_ANNOTATIONS__MONDO__MONDO_RELEASE="2026",
    )
    panelapp = config.datasources["PanelApp"]
    assert panelapp["uk_api_url"] == "https://example.org/api"
    assert panelapp["auto_update"] is False
    assert panelapp["confidence_levels"] == ["green"]
    assert config.annotations["mondo"]["mondo_release"] == "2026"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("KG_PANELAPP__CACHE_TTL", "soon"),
        ("KG_PANELAPP__CACHE_TTL", "true"),
        ("KG_PANELAPP__AUTO_UPDATE", "1"),
        ("KG_PANELAPP__UK_PANELS", "384"),
        ("KG_PANELAPP__UK_PANELS", "[NaN]"),
        ("KG_PANELAPP__CACHE_TTL", "7200.5"),
        ("KG_PANELAPP__CACHE_TTL", "1e999"),
        ("KG_PUBTATOR__REQUESTS_PER_SECOND", "NaN"),
        ("KG_PUBTATOR__REQUESTS_PER_SECOND", "Infinity"),
        ("KG_PUBTATOR__REQUESTS_PER_SECOND", "1e999"),
    ],
)
def test_value_of_the_wrong_type_is_rejected_by_name(load, name, value):
    with pytest.raises(ValueError, match=name):
        load(**{name: value})


def test_whole_number_for_an_integer_value_stays_an_integer(load):
    cache_ttl = load(KG_PANELAPP__CACHE_TTL="7.2e3").datasources["PanelApp"]["cache_ttl"]
    assert (cache_ttl, type(cache_ttl)) == (7200, int)


def test_unknown_names_are_ignored(load):
    default = load()
    assert load(KG_NOSUCHSOURCE__CACHE_TTL="1", KG_PANELAPP__CACHE_TLL="1", KG_X="1") == default


def test_overrides_in_the_env_file_work_and_the_environment_wins(load, tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("KG_PANELAPP__CACHE_TTL=100\nKG_CLINGEN__CACHE_TTL=200\nDEBUG=true\n")
    config = load(KG_CLINGEN__CACHE_TTL="300")
    assert config.datasources["PanelApp"]["cache_ttl"] == 100
    assert config.datasources["ClinGen"]["cache_ttl"] == 300

    # The application settings read the same file and forbid unknown names
    Settings()
    env_file.write_text("NOT_A_SETTING=1\n")
    with pytest.raises(ValueError, match="(?i)not_a_setting"):
        Settings()
