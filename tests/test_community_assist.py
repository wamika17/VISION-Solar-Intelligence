import pytest

from sn import assistant, communication, maint, providers, resolve


@pytest.mark.parametrize("fault", ["healthy", "soiling", "partial_shade", "series_resistance", "bypass_short"])
def test_assistant_uses_selected_diagnosis_and_source(fault):
    context = {"asset_id": "SIM-N1", "source": "SIMULATED", "diagnosis": {
        "top": fault, "probs": {fault: 0.81}, "certainty": {"level": "moderate"},
        "features": {"isc_ratio": 0.71, "voc_ratio": 0.93, "step_score": 2.8, "rs_ratio": 1.6}}}
    result = assistant.answer("What is wrong?", "en", context)
    assert "SIMULATED" in result["answer"]
    assert result["intent"] == "explain"
    assert ("healthy class" if fault == "healthy" else "most likely cause") in result["answer"]
    assert "81%" in result["answer"]


def test_language_lock_and_hindi_auto_detection():
    assert assistant.selected_language("क्या समस्या है?", "auto") == "hi"
    assert assistant.selected_language("What is wrong?", "auto") == "en"
    assert assistant.selected_language("क्या समस्या है?", "en") == "en"
    assert assistant.selected_language("What is wrong?", "hi") == "hi"
    with pytest.raises(ValueError):
        assistant.selected_language("hola", "kn")


def test_no_diagnosis_and_simple_current_mode_are_honest():
    no_dx = assistant.answer("What is wrong?", "en", {"asset_id": "X", "source": "PHYSICAL"})
    assert no_dx["intent"] == "insufficient_evidence"
    assert "not guess" in no_dx["answer"]
    simple = assistant.answer("What is wrong?", "hi", {"source": "PHYSICAL", "diagnosis": {"simple": True, "top": "covered"}})
    assert "अंतर नहीं किया जा सकता" in simple["answer"]


def test_maintenance_workflow_intents_only_request_ui_actions():
    cases = [
        ("Find a technician for this issue", "find_contact"),
        ("Prepare a WhatsApp message for this fault", "prepare_draft"),
        ("Draft an email for this fault", "prepare_draft"),
        ("Explain this issue to the technician", "prepare_draft"),
        ("Translate the maintenance message into Hindi", "translate_draft"),
        ("Read the message aloud", "read_draft"),
        ("Show my recent communication history", "show_history"),
        ("बोलना बंद करें", "stop_speaking"),
    ]
    for message, action in cases:
        result = assistant.answer(message, "auto", {"asset_id": "SIM-1", "source": "SIMULATED"})
        assert result["workflow"]["action"] == action
        assert result["source"] == "SIMULATED"
        assert "send" not in result["workflow"]


def test_estimates_checklist_and_handover_keep_source_and_safety():
    ctx = {"asset_id": "SN-SIM-01", "source": "SIMULATED", "timestamp": "2026-12-04T10:00:00Z",
           "diagnosis": {"top": "partial_shade", "probs": {"partial_shade": 0.72}, "features": {"step_score": 3.1},
                         "certainty": {"level": "moderate"}},
           "money": {"loss_pct": 22.5, "kwh_day": 0.26, "inr_day": 1.6, "kwp": 3, "tariff": 6}}
    handover = assistant.answer("Prepare a technician handover", "en", ctx)
    assert handover["intent"] == "handover" and "SIMULATED" in handover["answer"]
    assert "qualified technician" in handover["answer"] and "not a confirmed" in handover["answer"]
    hindi = assistant.answer("तकनीशियन के लिए विवरण बनाएँ", "hi", ctx)
    assert hindi["language"] == "hi" and "संपत्ति" in hindi["answer"]
    checklist = assistant.answer("Prepare a checklist", "en", ctx)
    assert checklist["intent"] == "checklist" and "Do not open connectors" in checklist["answer"]
    impact = assistant.answer("How much energy could be lost?", "en", ctx)
    assert "0.26 kWh/day" in impact["answer"] and "not metered energy" in impact["answer"]
    followup = assistant.answer("Why?", "en", ctx, [{"role": "user", "content": "How much energy could be lost?"}])
    assert followup["intent"] == "impact" and followup["conversation_turns"] == 1


def _engine_result(label="partial_shade", status="ok"):
    details = {
        "healthy": ("Healthy", "e.ok", "a.healthy", {}),
        "soiling": ("Dust on panels", "e.soil_isc", "a.soiling", {"isc": "91"}),
        "partial_shade": ("Partial shade", "e.shade_step", "a.partial_shade", {"step": "3.2"}),
        "series_resistance": ("High series resistance", "e.rs_slope", "a.series_resistance", {"rs": "1.6"}),
        "bypass_short": ("Bypass diode failed", "e.bypass_shape", "a.bypass_short", {}),
    }
    headline, evidence_key, action_key, evidence_params = details[label]
    action_params = {"where": {"key": "w.one", "p": {}}} if label in ("partial_shade", "bypass_short") else {}
    return {"label": label, "headline": headline, "status": status, "confidence": 0.873,
            "measured": {"isc_ma": 182.4, "voc_v": 10.62, "pmax_mw": 1421.7},
            "expected": {"isc_ma": 200.0, "voc_v": 10.9, "pmax_mw": 1600.0},
            "ev": [{"key": evidence_key, "p": evidence_params}],
            "act": {"key": action_key, "p": action_params}}


def test_tell_diagnostics_uses_backend_engine_result(monkeypatch):
    import api
    from api import AssistReq
    monkeypatch.setattr(api, "_queue_items", lambda: [])
    calls = []
    monkeypatch.setattr(api, "_assistant_latest_diagnostic", lambda asset: calls.append(asset) or {
        "asset_id": asset, "source": "SIMULATED", "result": _engine_result()})
    monkeypatch.setattr(api.MODEL, "configured", lambda: (_ for _ in ()).throw(AssertionError("model must not infer diagnosis")))
    result = api.assistant_chat(AssistReq(message="Tell diagnostics", language="en", context={"asset_id": "SN-SIM-01"}))
    assert calls == ["SN-SIM-01"]
    assert "Detected condition / likely fault: Partial shade" in result["answer"]
    assert "87.3%" in result["answer"] and "SIMULATED" in result["answer"]
    assert "Isc 182.4 mA" in result["answer"] and "Voc 10.62 V" in result["answer"] and "Pmax 1421.7 mW" in result["answer"]
    assert "Recommended corrective action:" in result["answer"] and "Technician required:" in result["answer"]


def test_backend_latest_diagnostic_resolves_selected_asset_and_provenance(monkeypatch):
    import api
    monkeypatch.setattr(api, "latest", lambda asset: {"id": 7, "ts": 1234, "source": "real",
        "result": _engine_result("series_resistance")})
    physical = api._assistant_latest_diagnostic("SN-001")
    assert physical["source"] == "PHYSICAL" and physical["result"]["label"] == "series_resistance"
    monkeypatch.setattr(api, "latest", lambda asset: {})
    monkeypatch.setattr(api, "_fleet", lambda *args: {"SIM-101": ({}, {}, _engine_result("soiling"))})
    simulated = api._assistant_latest_diagnostic("SIM-101")
    assert simulated["source"] == "SIMULATED" and simulated["result"]["label"] == "soiling"


def test_repair_followup_uses_previously_retrieved_fault_specific_action(monkeypatch):
    import api
    from api import AssistReq
    monkeypatch.setattr(api, "_queue_items", lambda: [])
    monkeypatch.setattr(api, "_assistant_latest_diagnostic", lambda asset: {
        "asset_id": asset, "source": "PHYSICAL", "result": _engine_result("series_resistance")})
    result = api.assistant_chat(AssistReq(message="How can I fix this?", language="en",
        context={"asset_id": "SN-001"}, history=[{"role": "user", "content": "Tell diagnostics"},
                                                   {"role": "assistant", "content": "Detected series resistance"}]))
    assert result["intent"] == "repair_guidance"
    assert "series resistance" in result["answer"].lower()
    assert "qualified technician" in result["answer"].lower()
    assert "I–V curve shows" not in result["answer"]


def test_diagnostic_request_without_engine_result_does_not_substitute_curve_tutorial(monkeypatch):
    import api
    from api import AssistReq
    monkeypatch.setattr(api, "_queue_items", lambda: [])
    monkeypatch.setattr(api, "_assistant_latest_diagnostic", lambda asset: None)
    result = api.assistant_chat(AssistReq(message="Tell diagnostics", language="en", context={"asset_id": "unknown"}))
    assert result["intent"] == "diagnostic_unavailable"
    assert "no diagnostic result" in result["answer"].lower()
    assert "run a diagnostic sweep" in result["answer"].lower()
    assert "I–V curve" not in result["answer"]


@pytest.mark.parametrize("source", ["SIMULATED", "PHYSICAL"])
def test_diagnostic_response_labels_simulated_and_physical_sources(source):
    result = assistant.diagnostic_answer({"asset_id": "ASSET-1", "source": source, "result": _engine_result()}, "en")
    assert f"source: {source}" in result["answer"]


@pytest.mark.parametrize("message,language", [("इसे कैसे ठीक करूँ?", "hi"), ("Kaise fix karu?", "hinglish")])
def test_hindi_and_hinglish_repair_followups_use_selected_diagnosis(message, language):
    assert assistant.is_repair_request(message, [{"role": "user", "content": "Tell diagnostics"}])
    result = assistant.diagnostic_answer({"asset_id": "SN-SIM-01", "source": "SIMULATED",
                                          "result": _engine_result("bypass_short")}, language, repair=True)
    assert result["language"] == language and result["intent"] == "repair_guidance"
    assert "सिम्युलेटेड" not in result["answer"] # provenance is consistently labelled with the source token
    assert "SIMULATED" in result["answer"] and "बायपास" in result["answer"]


def mem():
    import sqlite3
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE tickets (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, site TEXT, label TEXT, sweep_id INTEGER, status TEXT)")
    resolve.init(con)
    return con


def test_contact_validation_consent_status_and_notification_channels():
    con = mem()
    with pytest.raises(ValueError, match="email"):
        resolve.contact_add(con, {"name": "Bad", "category": "technician", "email": "nope"})
    with pytest.raises(ValueError, match="phone"):
        resolve.contact_add(con, {"name": "Bad", "category": "technician", "phone": "12"})
    cid = resolve.contact_add(con, {"name": "Local", "category": "technician", "phone": "+919876543210",
                                    "email": "tech@example.org", "active": True, "channels": ["whatsapp", "email"]})
    contact = next(c for c in resolve.contacts(con) if c["id"] == cid)
    assert contact["consent_status"] == "not_given"
    assert communication.can_send(contact, "whatsapp") == (False, "consent_required")
    contact["consent_status"] = "granted"
    assert communication.can_send(contact, "whatsapp") == (False, "consent_record_required")
    contact["consent_note"] = "Opted in in person on 2026-12-04"
    assert communication.can_send(contact, "whatsapp") == (True, "ok")
    contact["active"] = False
    assert communication.can_send(contact, "email") == (False, "contact_inactive")


def test_contact_recommendations_filter_inactive_and_rank_area_then_capability():
    contacts = [
        {"name": "Far specialist", "category": "technician", "area": "Other", "capabilities": "partial shade", "active": True},
        {"name": "Local general", "category": "technician", "area": "Bengaluru", "capabilities": "inspection", "active": True},
        {"name": "Local specialist", "category": "technician", "area": "Bengaluru", "capabilities": "partial_shade", "active": True},
        {"name": "Inactive", "category": "technician", "area": "Bengaluru", "capabilities": "partial_shade", "active": False},
    ]
    out = communication.recommend(contacts, "technician", "Jayanagar, Bengaluru", "partial_shade")
    assert [c["name"] for c in out] == ["Local specialist", "Local general", "Far specialist"]


def test_maintenance_message_is_source_labelled_in_english_and_hindi():
    item = {"kind": "partial_shade", "node": "SIM-N7", "source": "SIMULATED", "score": 62.0,
            "loss_pct": 21.5, "inr_day": 1.5, "minutes_ago": 5, "severity": 0.5, "evidence_strength": 0.7}
    item["card"] = maint.card(item)
    en = communication.build_message(item, "en")
    hi = communication.build_message(item, "hi")
    assert "SIMULATED" in en and "not a confirmed fault" in en
    assert "not physical telemetry" in en and "Recommended inspection:" in en
    assert "SIMULATED" in hi and "पुष्ट खराबी नहीं" in hi
    assert "भौतिक टेलीमेट्री नहीं" in hi
    assert "triage, not prediction" in en
    item["source"] = "REAL"
    physical = communication.build_message(item, "en")
    assert "Source: PHYSICAL" in physical and "Source: REAL" not in physical


def test_provider_status_is_demo_without_credentials_and_whatsapp_uses_approved_template(monkeypatch):
    for key in ("VISION_WA_TOKEN", "VISION_WA_PHONE_NUMBER_ID", "VISION_WA_GRAPH_VERSION", "VISION_WA_TEMPLATE_NAME"):
        monkeypatch.delenv(key, raising=False)
    assert providers.configured()["whatsapp"] is False
    assert providers.send_whatsapp({"phone": "+919876543210"}, "draft", "en")["configured"] is False
    monkeypatch.setenv("VISION_WA_TOKEN", "test-token")
    monkeypatch.setenv("VISION_WA_PHONE_NUMBER_ID", "test-phone-id")
    monkeypatch.setenv("VISION_WA_GRAPH_VERSION", "v-test")
    monkeypatch.setenv("VISION_WA_TEMPLATE_NAME", "maintenance_update")
    captured = {}
    def fake_post(url, body, headers, timeout=12):
        captured.update(url=url, body=body, headers=headers)
        return 200, {"messages": [{"id": "wamid.test"}]}
    monkeypatch.setattr(providers, "_post_json", fake_post)
    out = providers.send_whatsapp({"phone": "+919876543210"}, "Approved text", "en")
    assert out == {"configured": True, "status": "Sent", "provider_ref": "wamid.test"}
    assert captured["body"]["type"] == "template"
    assert captured["body"]["template"]["components"][0]["parameters"][0]["text"] == "Approved text"


