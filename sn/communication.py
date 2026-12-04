"""Maintenance communication drafts and contact matching."""
import re

from . import faultkb, i18n


def recommend(contacts, category, area="", kind=""):
    area = (area or "").lower()
    tokens = {x for x in re.split(r"[^a-z0-9]+", kind.lower()) if x}

    def rank(c):
        service = (c.get("area") or "").lower()
        area_rank = 0 if service and area and (service in area or area in service) else 1 if not service else 2
        caps = set(re.split(r"[^a-z0-9]+", (c.get("capabilities") or "").lower()))
        cap_rank = 0 if tokens & caps else 1
        return area_rank, cap_rank, c.get("name", "").lower()

    return sorted((c for c in contacts if c.get("active") and c.get("category") == category), key=rank)


def build_message(item, lang="en", message_type="maintenance"):
    """Create a short factual handover from the active issue and its KB/action card."""
    lang = lang if lang in ("en", "hi") else "en"
    kb = faultkb.entry(faultkb.id_for_kind(item["kind"]))
    t = lambda key, params=None: i18n.t(lang, key, params)
    raw_source = str(item.get("source", "UNKNOWN")).upper()
    source = "SIMULATED" if raw_source == "SIMULATED" else "PHYSICAL" if raw_source in ("REAL", "PHYSICAL") else raw_source
    label = t(kb["name"])
    observed = t(item["card"]["what"]["key"], item["card"]["what"]["p"])
    evidence = [t(x["key"], x.get("p")) for x in item["card"].get("evidence", [])]
    for x in item.get("diagnostic_evidence", []):
        if isinstance(x, dict) and x.get("key"):
            evidence.append(t(x["key"], x.get("p")))
        elif x:
            evidence.append(str(x))
    recommendation = t(kb["steps"][0]) if kb.get("steps") else ("Request a safe professional inspection." if lang == "en" else "सुरक्षित पेशेवर जाँच का अनुरोध करें।")
    source_note = (" (simulated data; not physical telemetry)" if lang == "en" else " (सिम्युलेटेड डेटा; भौतिक टेलीमेट्री नहीं)") if source == "SIMULATED" else ""
    if message_type == "checklist":
        lines = [t(x) for x in kb["steps"]]
        return (f"VISION inspection checklist for {item['node']} ({source}{source_note})\n" + "\n".join(f"{n+1}. {s}" for n, s in enumerate(lines)) +
                ("\nElectrical work must be handled by a qualified technician." if lang == "en" else "\nबिजली का काम योग्य तकनीशियन से करवाएँ।"))
    if lang == "hi":
        return (f"VISION रखरखाव अनुरोध\nसंपत्ति: {item['node']}\nस्रोत: {source}{source_note}\nसंभावित समस्या: {label}\n"
                f"अवलोकन: {observed}\nसाक्ष्य: {'; '.join(evidence) if evidence else 'उपलब्ध नहीं'}\n"
                f"अनिश्चितता स्तर: {t('lvl.' + kb['evidence_level'])}\n"
                f"रखरखाव प्राथमिकता स्कोर: {item.get('score', 'उपलब्ध नहीं')} (भविष्यवाणी नहीं)\n"
                f"अनुमानित प्रभाव: {item.get('loss_pct', 'उपलब्ध नहीं')}% हानि; ₹{item.get('inr_day', '—')}/दिन; मान्यताएँ डैशबोर्ड में देखें।\n"
                f"सुझाई गई जाँच: {recommendation}\nअनुरोध: कृपया योग्य तकनीशियन से सहायता लें। यह प्रारंभिक संकेत है, पुष्ट खराबी नहीं।")
    return (f"VISION maintenance request\nAsset: {item['node']}\nSource: {source}{source_note}\nLikely issue: {label}\n"
            f"Observation: {observed}\nEvidence: {'; '.join(evidence) if evidence else 'not available'}\n"
            f"Evidence level: {kb['evidence_level']}\nMaintenance priority: {item.get('score', 'not available')} (triage, not prediction)\n"
            f"Estimated impact: {item.get('loss_pct', 'not available')}% loss; ₹{item.get('inr_day', '—')}/day; see dashboard assumptions.\n"
            f"Recommended inspection: {recommendation}\nRequest: please have a qualified technician assist. This is a diagnostic lead, not a confirmed fault.")


def can_send(contact, channel):
    if not contact or not contact.get("active"):
        return False, "contact_inactive"
    if contact.get("is_demo"):
        return False, "demo_contact_blocked"
    if contact.get("consent_status") != "granted":
        return False, "consent_required"
    if not (contact.get("consent_note") or "").strip():
        return False, "consent_record_required"
    if channel not in (contact.get("channels") or []):
        return False, "channel_not_enabled"
    if channel == "email":
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", contact.get("email") or ""):
            return False, "invalid_email"
    elif channel == "whatsapp":
        phone = contact.get("phone") or ""
        digits = "".join(ch for ch in phone if ch.isdigit())
        if len(digits) < 7 or len(digits) > 15 or any(ch not in "+0123456789 ()-" for ch in phone):
            return False, "invalid_phone"
    else:
        return False, "unsupported_channel"
    return True, "ok"
