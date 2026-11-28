"""Offline harness safety and dynamic-rendering controls."""
import importlib.util
from pathlib import Path
import pytest

from win07_display import assert_rendered_text, deanonymize
from win07_activity import audit
from win07_oracle import MODELS

spec = importlib.util.spec_from_file_location("win07_live", Path(__file__).with_name("test-live-council.py"))
live = importlib.util.module_from_spec(spec)
spec.loader.exec_module(live)


def test_display():
    assert_rendered_text("# Answer\n\n**Blue** light. [Source](https://example.com)", "Answer\nBlue light. Source")
    source = deanonymize('Response A is best.\n\n```json\n{"ranking":["Response A"]}\n```',
                         {"Response A": {"model": MODELS[0]}})
    assert_rendered_text(source, 'gemma-4-31b-it:free is best.\n{"ranking":["**gemma-4-31b-it:free**"]}')


def test_wrong_display():
    with pytest.raises(ValueError, match="rendered text differs"):
        assert_rendered_text("The real answer", "The wrong answer")


def test_env_isolation(monkeypatch, tmp_path):
    for name in ("WIN07_OPENROUTER_KEY", "WIN07_ACTIVITY_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY",
                 "GITHUB_TOKEN", "HTTP_PROXY", "LLM_COUNCIL_CONFIG"):
        monkeypatch.setenv(name, "never-pass-to-exe")
    env = live.isolated_env(tmp_path)
    assert "never-pass-to-exe" not in env.values()
    assert env["LOCALAPPDATA"] == str(tmp_path)
    assert env["LLM_COUNCIL_NO_BROWSER"] == env["LLM_COUNCIL_NO_TRAY"] == "1"


def test_evidence_leak(tmp_path):
    path = tmp_path / "evidence.json"
    with pytest.raises(ValueError, match="credential detected"):
        live.save_evidence(path, {"secret": "synthetic-secret"}, "synthetic-secret")
    assert not path.exists()
    with pytest.raises(ValueError, match="credential detected"):
        live.save_evidence(path, {"unexpected": "sk-or-v1-example"}, "synthetic-secret")
    assert not path.exists()
    live.save_evidence(path, {"status": "pending"}, "synthetic-secret")
    assert path.is_file()


@pytest.mark.parametrize("evidence,key,management,expected", [
    ({}, "same", "same", "separate credentials required"),
    ({}, "inference", "management", "wrong run evidence identity"),
    ({"status": "ROUND_PASS_ACTIVITY_PENDING", "package_sha256": "abc", "key_sha256": "wrong"},
     "inference", "management", "inference key differs from live run"),
])
def test_audit_preconditions(evidence, key, management, expected):
    with pytest.raises(ValueError, match=expected):
        audit(evidence, "abc", key, management)
