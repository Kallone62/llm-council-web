"""Fail-closed validation of a staged user YAML before Windows upgrade."""
from pathlib import Path

import yaml


class UniqueKeyLoader(yaml.SafeLoader):
    """Reject duplicate explicit keys rather than silently use the last one."""

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue  # YAML's explicit merge semantics remain supported.
            key = self.construct_object(key_node, deep=deep)
            if key in seen:
                raise ValueError("Duplicate YAML mapping key")
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def read_upgrade_document(path: Path) -> dict:
    """Reject empty, missing or ambiguous documents before native loading."""
    with Path(path).open(encoding="utf-8-sig") as stream:
        document = yaml.load(stream, Loader=UniqueKeyLoader)
    if not isinstance(document, dict) or not document:
        raise ValueError("Expected a nonempty YAML mapping")
    council = document.get("council")
    if isinstance(council, dict) and (set(document) - {"council"}) & set(council):
        raise ValueError("Conflicting flat and envelope YAML sections")
    return document


def validate_upgrade_config(path: Path) -> None:
    """Use the bundled native engine's strict schema, never its fallback defaults."""
    read_upgrade_document(path)
    from llm_council.unified_config import get_effective_config, load_config

    load_config(path, strict=True)
    # The actual runtime also applies environment overrides; reject invalid ones.
    get_effective_config(path)
