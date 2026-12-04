import asyncio
import json
import sqlite3
import time

import pytest

from sn import communication, maint, providers, resolve


def test_automation_config_defaults_off_and_demo_contacts_cannot_send():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE tickets (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, site TEXT, label TEXT, sweep_id INTEGER, status TEXT)")
    resolve.init(con)
    settings = resolve.notification_automation(con)
    assert settings["enabled"] is False
    demo = next(c for c in resolve.contacts(con) if c["is_demo"])
    assert communication.can_send(demo, "whatsapp")[0] is False
    assert not demo["phone"] and not demo["email"]


def test_automatic_contact_requires_verified_consent_and_whatsapp_readiness(monkeypatch,tmp_path):
    import api
    monkeypatch.setattr(api, "DB_PATH", str(tmp_path / "auto-consent.db"))
    monkeypatch.delenv("VISION_WA_TOKEN", raising=False)
    monkeypatch.delenv("VISION_WA_PHONE_NUMBER_ID", raising=False)
    monkeypatch.delenv("VISION_WA_GRAPH_VERSION", raising=False)
    monkeypatch.delenv("VISION_WA_TEMPLATE_NAME", raising=False)
    monkeypatch.delenv("VISION_WA_TEMPLATE_APPROVED", raising=False)
    with api._lock:
        con = api.db()
        cid = resolve.contact_add(con, {"name":"Real contact", "category":"technician", "phone":"+919876543210",
            "active":True,"consent_status":"granted","consent_note":"Opted in 2026-11-10",
            "consent_verified":False,"channels":["whatsapp"]})
        contact = next(c for c in resolve.contacts(con) if c["id"] == cid)
        reasons = api._automation_contact_reasons(contact)
        con.close()
    assert "consent_not_verified" in reasons
    assert "whatsapp_provider_not_configured" in reasons
    for key,value in {"VISION_WA_TOKEN":"token","VISION_WA_PHONE_NUMBER_ID":"phone",
        "VISION_WA_GRAPH_VERSION":"v22.0","VISION_WA_TEMPLATE_NAME":"approved_template",
        "VISION_WA_TEMPLATE_APPROVED":"true"}.items(): monkeypatch.setenv(key,value)
    assert providers.whatsapp_automation_ready()


def _api_fixture(monkeypatch, tmp_path):
    import api
    monkeypatch.setattr(api, "DB_PATH", str(tmp_path / "automation.db"))
    with api._lock:
        con=api.db()
        cid=resolve.contact_add(con,{"name":"Registered technician","organization":"Solar Service Co",
            "category":"technician","phone":"+919876543210","active":True,
            "consent_status":"granted","consent_note":"Verified opt-in on 2026-11-10",
            "consent_verified":True,"is_demo":False,"channels":["whatsapp"],"language_pref":"en"})
        resolve.notification_automation_save(con,True,["high"],[cid],3600)
        con.close()
    item={"key":"live:test:soiling","fault_id":resolve.fault_id("live:test:soiling"),"kind":"soiling",
        "node":"SN-REAL-TEST","source":"REAL","severity":0.8,"minutes_ago":5,"inr_day":4.2,
        "evidence_strength":0.8,"loss_pct":28.0,"conf":0.82,"locality":"Test site",
        "occurrences":1,"category":"high","status":"pending"}
    item["card"]=maint.card(item);item["incident_key"]=item["key"]+":1"
    for key,value in {"VISION_WA_TOKEN":"token","VISION_WA_PHONE_NUMBER_ID":"phone",
        "VISION_WA_GRAPH_VERSION":"v22.0","VISION_WA_TEMPLATE_NAME":"approved_template",
        "VISION_WA_TEMPLATE_APPROVED":"true"}.items():monkeypatch.setenv(key,value)
    return api,cid,item


def test_auto_attempt_deduplicates_applies_cooldown_and_records_sent_then_delivery(monkeypatch,tmp_path):
    api,cid,item=_api_fixture(monkeypatch,tmp_path)
    monkeypatch.setattr(api.PROVIDERS,"send_whatsapp",lambda contact,message,language:{"configured":True,"status":"Sent","provider_ref":"wamid.auto-test"})
    claim,reason=api._auto_claim(item,cid,"high",item["incident_key"],3600)
    assert claim and reason is None
    api._finish_auto_send(claim)
    duplicate,reason=api._auto_claim(item,cid,"high",item["incident_key"],3600)
    assert duplicate is None and reason=="cooldown_active"
    with api._lock:
        con=api.db(); row=con.execute("SELECT status,provider_ref FROM notifications WHERE message_type='auto_maintenance'").fetchone()
        con.close()
    assert row==("Sent","wamid.auto-test")
    class Request:
        headers={}
        async def body(self):return raw
    payload={"entry":[{"changes":[{"value":{"statuses":[{"id":"wamid.auto-test","status":"delivered"}]}}]}]}
    raw=json.dumps(payload).encode()
    import hashlib,hmac
    monkeypatch.setenv("VISION_WA_APP_SECRET","app-secret")
    Request.headers={"X-Hub-Signature-256":"sha256="+hmac.new(b"app-secret",raw,hashlib.sha256).hexdigest()}
    asyncio.run(api.whatsapp_webhook(Request()))
    with api._lock:
        con=api.db(); row=con.execute("SELECT status FROM notifications WHERE provider_ref='wamid.auto-test'").fetchone()
        event=con.execute("SELECT outcome FROM notification_automation_events WHERE notification_id=(SELECT id FROM notifications WHERE provider_ref='wamid.auto-test') ORDER BY id DESC LIMIT 1").fetchone()
        con.close()
    assert row==("Delivered",) and event==("Delivered",)


def test_failed_send_and_missing_consent_credentials_are_audited_without_false_success(monkeypatch,tmp_path):
    api,cid,item=_api_fixture(monkeypatch,tmp_path)
    monkeypatch.setattr(api.PROVIDERS,"send_whatsapp",lambda *args:(_ for _ in ()).throw(RuntimeError("provider unavailable")))
    claim,_=api._auto_claim(item,cid,"high",item["incident_key"],3600)
    api._finish_auto_send(claim)
    with api._lock:
        con=api.db(); row=con.execute("SELECT status,error FROM notifications WHERE message_type='auto_maintenance'").fetchone()
        con.execute("UPDATE contacts SET consent_verified=0 WHERE id=?",(cid,));con.commit();con.close()
    assert row[0]=="Failed" and "provider unavailable" in row[1]
    monkeypatch.delenv("VISION_WA_TOKEN",raising=False)
    api._run_notification_automation([item])
    with api._lock:
        con=api.db(); rows=con.execute("SELECT status,error FROM notifications WHERE message_type='auto_maintenance' ORDER BY id").fetchall()
        events=con.execute("SELECT outcome,reason FROM notification_automation_events ORDER BY id").fetchall();con.close()
    assert any(status=="Draft" and ("consent_not_verified" in error or "whatsapp_provider_not_configured" in error) for status,error in rows)
    assert any(outcome=="Preview" for outcome,_ in events)


def test_disabled_automation_never_calls_provider(monkeypatch,tmp_path):
    api,cid,item=_api_fixture(monkeypatch,tmp_path)
    with api._lock:
        con=api.db();resolve.notification_automation_save(con,False,["high"],[cid],3600);con.close()
    calls=[];monkeypatch.setattr(api.PROVIDERS,"send_whatsapp",lambda *args:calls.append(args))
    api._run_notification_automation([item])
    assert calls==[]
