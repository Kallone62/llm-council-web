from pathlib import Path

import pytest
import yaml

from backend.upgrade_config import read_upgrade_document, validate_upgrade_config


@pytest.mark.parametrize("text", ["", "null\n", "{}\n", "[]\n", "council: [\n", "council:\n  models: []\n  models: [paid]\n", "tiers: {default: high}\ncouncil:\n  tiers: {default: quick}\n"])
def test_rejects_bad_yaml_structure(tmp_path, text):
    path = tmp_path / "llm_council.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises((ValueError, yaml.YAMLError)):
        read_upgrade_document(path)


def test_missing_yaml_is_not_defaulted(tmp_path):
    with pytest.raises(FileNotFoundError):
        read_upgrade_document(tmp_path / "missing.yaml")


@pytest.mark.parametrize("envelope", [False, True])
def test_valid_yaml_structure_is_read_without_rewrite(tmp_path, envelope):
    document = {"tiers": {"default": "balanced"}, "council": {"models": ["custom/model"], "chairman": "custom/model"}}
    if envelope:
        document = {"council": document}
    path = tmp_path / "llm_council.yaml"
    raw = yaml.safe_dump(document).encode()
    path.write_bytes(raw)
    assert read_upgrade_document(path) == document
    assert path.read_bytes() == raw


@pytest.mark.parametrize("text", ["tiers: {default: free}\n", "council: {synthesis_mode: impossible}\n", "unknown_section: true\n"])
def test_native_strict_schema_refuses_fallback(tmp_path, text):
    path = tmp_path / "llm_council.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError):
        validate_upgrade_config(path)


@pytest.mark.parametrize("envelope", [False, True])
def test_native_accepts_compatible_custom_config(tmp_path, envelope):
    document = {"tiers": {"default": "balanced"}, "council": {"models": ["custom/model"], "chairman": "custom/model"}}
    if envelope:
        document = {"council": document}
    path = tmp_path / "llm_council.yaml"
    raw = yaml.safe_dump(document).encode()
    path.write_bytes(raw)
    validate_upgrade_config(path)
    assert path.read_bytes() == raw
