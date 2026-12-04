import json

import pytest

from sn import assistant, model_service


def test_auto_detect_identifies_roman_hindi_and_switches_turn_language():
    assert assistant.selected_language("What's wrong with the panel?", "auto") == "en"
    assert assistant.selected_language("Mujhe simple language mein samjhao", "auto") == "hinglish"
    assert assistant.selected_language("क्या समस्या है?", "auto") == "hi"
    assert assistant.selected_language("Mujhe samjhao", "en") == "en"


def test_cloud_adapter_sends_context_and_limits_workflow_to_allowlist(monkeypatch):
    monkeypatch.setenv("VISION_AI_PROVIDER", "openai_compatible")
    monkeypatch.setenv("VISION_AI_API_KEY", "server-secret")
    monkeypatch.setenv("VISION_AI_MODEL", "example-model")
    captured = {}

    def request(url, payload, headers, timeout):
        captured.update(url=url, payload=payload, headers=headers, timeout=timeout)
        return {"choices": [{"message": {"content": json.dumps({
            "answer": "Mujhe panel ki jaanch karni chahiye.", "intent": "explain",
            "workflow": {"action": "prepare_draft", "channel": "whatsapp"}, "suggestions": []})}}]}

    monkeypatch.setattr(model_service, "_request", request)
    out = model_service.respond("Mujhe samjhao", "hinglish", {"source": "SIMULATED"}, [])
    assert out["workflow"]["action"] == "prepare_draft"
    assert "SIMULATED" in captured["payload"]["messages"][1]["content"]
    assert captured["headers"]["Authorization"] == "Bearer server-secret"
    assert "server-secret" not in captured["payload"]["messages"][1]["content"]


def test_cloud_adapter_surfaces_unconfigured_and_malformed_responses(monkeypatch):
    for key in ("VISION_AI_PROVIDER", "VISION_AI_API_KEY", "VISION_AI_MODEL"):
        monkeypatch.delenv(key, raising=False)
    assert not model_service.configured()
    with pytest.raises(RuntimeError, match="not configured"):
        model_service.respond("hello", "en", {}, [])
    monkeypatch.setenv("VISION_AI_PROVIDER", "openai")
    monkeypatch.setenv("VISION_AI_API_KEY", "key")
    monkeypatch.setenv("VISION_AI_MODEL", "model")
    monkeypatch.setattr(model_service, "_request", lambda *args: {"choices": []})
    with pytest.raises(RuntimeError, match="invalid assistant response"):
        model_service.respond("hello", "en", {}, [])
