"""Offline, evidence-grounded Community Assist response templates."""
import re

from . import i18n

FAULT_NAMES = {
    "healthy": ("healthy", "सामान्य"), "soiling": ("soiling or dust", "धूल या गंदगी"),
    "partial_shade": ("partial shading", "आंशिक छाया"),
    "series_resistance": ("high series resistance", "अधिक श्रृंखला प्रतिरोध"),
    "bypass_short": ("bypass diode short", "बायपास डायोड शॉर्ट"),
    "light_change": ("a change in light", "प्रकाश में बदलाव"),
}
SAFE_STEPS = {
    "en": ["From a safe distance, look for new shade, leaves, dust, or visible damage.",
           "Check whether the light source or weather changed around the reading time.",
           "Do not open connectors or touch wiring. Ask a qualified technician to inspect electrical parts."],
    "hi": ["सुरक्षित दूरी से देखें कि नई छाया, पत्ते, धूल या कोई बाहरी नुकसान तो नहीं है।",
           "रीडिंग के समय मौसम या प्रकाश स्रोत में बदलाव हुआ था या नहीं, यह जाँचें।",
           "कनेक्टर न खोलें और तारों को न छुएँ। बिजली से जुड़े भागों की जाँच योग्य तकनीशियन से करवाएँ।"],
}


def detect_language(message):
    """Detect Hindi script, common Roman Hindi, or English for local fallback and voice selection."""
    text = (message or "").lower()
    if re.search(r"[\u0900-\u097f]", text):
        return "hi"
    hinglish = re.findall(r"\b(?:mujhe|mujhko|samjhao|batao|kaise|kya|kyun|hai|hain|ko|kar|karo|bhejo|ab|iska|iski|mein|hindi|accha|theek|dikhao)\b", text)
    return "hinglish" if len(hinglish) >= 1 else "en"


def selected_language(message, language):
    if language not in ("en", "hi", "hinglish", "auto"):
        raise ValueError("language must be en, hi, hinglish, or auto")
    return detect_language(message) if language == "auto" else language


def is_diagnostic_request(message):
    """Recognize an explicit request for this asset's diagnosis, not a topic tutorial."""
    text = (message or "").lower()
    return bool(re.search(r"\b(diagnostic|diagnostics|diagnose|diagnosis|what(?:'s| is) wrong|fault|problem with my panel)\b", text)
                or re.search(r"निदान|जाँच का परिणाम|खराबी क्या|क्या समस्या", text)
                or re.search(r"\b(batao|dikhao)\b.{0,30}\b(diagnos|fault|problem)\b", text))


def is_repair_request(message, history=None):
    """Detect remedial follow-ups in English, Hindi, and Roman Hindi."""
    text = (message or "").lower()
    direct = bool(re.search(r"\b(fix|repair|corrective action|what should i do|what do i do|how do i|how can i|next step|resolve this)\b", text)
                  or re.search(r"ठीक|क्या करूँ|क्या करूं|क्या करना चाहिए|उपाय|मरम्मत", text)
                  or re.search(r"\b(kaise theek|kaise sudhar|kya karu|kya karoon|kya karna chahiye|ab kya|kya karna)\b", text))
    if direct:
        return True
    # Conversational short follow-ups such as "and now?" use the prior diagnosis.
    turns = [x for x in (history or []) if isinstance(x, dict) and x.get("role") == "user"]
    return bool(turns and len(text.split()) <= 5 and re.search(r"\b(now|then|next)\b|अब|फिर|आगे", text))


def diagnostic_answer(diagnostic, language="en", repair=False):
    """Render engine-returned fields without inferring missing classifications or readings."""
    lang = "hi" if language in ("hi", "hinglish") else "en"
    if not diagnostic or not isinstance(diagnostic.get("result"), dict):
        missing = ("इस संपत्ति के लिए अभी कोई डायग्नोस्टिक परिणाम उपलब्ध नहीं है। पहले निदान के लिए एक नया डायग्नोस्टिक स्वीप चलाएँ या सिम्युलेशन चुनें, फिर दोबारा पूछें।"
                   if lang == "hi" else "There is no diagnostic result available for this asset yet. Run a diagnostic sweep or select a simulation, then ask again.")
        return {"language": language, "intent": "diagnostic_unavailable", "source": "UNKNOWN",
                "answer": missing, "workflow": None, "suggestions": []}

    res = diagnostic["result"]
    raw_source = str(diagnostic.get("source", "UNKNOWN")).upper()
    source = "SIMULATED" if raw_source in ("SIM", "SIMULATED") else "PHYSICAL" if raw_source in ("REAL", "PHYSICAL") else "UNKNOWN"
    asset = str(diagnostic.get("asset_id") or "—")
    fault = str(res.get("label") or "unknown")
    fault_key = "f." + fault
    fault_name = i18n.t(lang, fault_key, {}) if fault != "unknown" else ("अज्ञात स्थिति" if lang == "hi" else "unknown condition")
    status = res.get("status", "unknown")
    confidence = res.get("confidence")
    if isinstance(confidence, (int, float)):
        confidence_text = f"{float(confidence) * 100:.1f}%"
    else:
        confidence_text = "उपलब्ध नहीं" if lang == "hi" else "not available"
    measured = res.get("measured") if isinstance(res.get("measured"), dict) else {}
    expected = res.get("expected") if isinstance(res.get("expected"), dict) else {}
    fields = (("isc_ma", "Isc", "mA"), ("voc_v", "Voc", "V"), ("pmax_mw", "Pmax", "mW"))
    reading_parts = []
    for key, label, unit in fields:
        value = measured.get(key)
        if isinstance(value, (int, float)):
            part = f"{label} {value:g} {unit}"
            ref = expected.get(key)
            if isinstance(ref, (int, float)):
                part += f" (expected {ref:g} {unit})"
            reading_parts.append(part)
    readings = "; ".join(reading_parts) if reading_parts else ("उपलब्ध नहीं" if lang == "hi" else "not available")
    evidence = []
    for ev in res.get("ev", []) if isinstance(res.get("ev"), list) else []:
        if isinstance(ev, dict) and ev.get("key"):
            evidence.append(i18n.t(lang, ev["key"], ev.get("p") or {}))
    if not evidence:
        evidence = [str(x) for x in (res.get("evidence") or []) if isinstance(x, str)]
    evidence_text = "; ".join(evidence) if evidence else ("अतिरिक्त साक्ष्य उपलब्ध नहीं" if lang == "hi" else "no additional evidence returned")
    action_info = res.get("act") if isinstance(res.get("act"), dict) else {}
    action = i18n.t(lang, action_info.get("key", "a.unknown"), action_info.get("p") or {})
    if not action:
        action = str(res.get("action") or ("तकनीशियन से जाँच करवाएँ" if lang == "hi" else "Request a qualified technician inspection"))
    technician_required = fault in ("series_resistance", "bypass_short") or status in ("unknown", "uncertain")
    if fault == "healthy" and status == "ok":
        technician_required = False
    if lang == "hi":
        condition_heading, confidence_heading, evidence_heading, action_heading, tech_heading = (
            "पहचानी गई स्थिति / संभावित खराबी", "विश्वास और डेटा स्रोत", "रीडिंग से साक्ष्य",
            "सुझाई गई सुधार कार्रवाई", "क्या तकनीशियन आवश्यक है")
        state = {"ok": "वर्गीकरण उपलब्ध", "uncertain": "अनिश्चित वर्गीकरण", "unknown": "विश्वसनीय वर्गीकरण उपलब्ध नहीं"}.get(status, status)
        accuracy_note = "मॉडल का विश्वास क्षेत्र में प्रमाणित सटीकता नहीं है।"
        tech = "हाँ — योग्य तकनीशियन से जाँच करवाएँ; बिजली के भाग न खोलें और न छुएँ।" if technician_required else "तुरंत आवश्यक नहीं; समस्या बनी रहे तो योग्य तकनीशियन से जाँच करवाएँ।"
        answer = (f"संपत्ति: {asset} · स्रोत: {source}\n{condition_heading}: {fault_name} ({state})\n"
                  f"{confidence_heading}: {confidence_text} · {accuracy_note}\n{evidence_heading}: {readings}. {evidence_text}\n"
                  f"{action_heading}: {action}\n{tech_heading}: {tech}")
        if repair:
            answer = f"इस संभावित खराबी के लिए अगला कदम:\n{answer}"
    else:
        state = {"ok": "classification available", "uncertain": "uncertain classification", "unknown": "no reliable classification"}.get(status, status)
        accuracy_note = "Model confidence is not field-validated accuracy."
        tech = "Yes — arrange inspection by a qualified technician; do not open or touch electrical parts." if technician_required else "Not immediately; if reduced output persists, arrange a qualified technician inspection."
        answer = (f"Asset: {asset} · source: {source}\nDetected condition / likely fault: {fault_name} ({state})\n"
                  f"Confidence and data source: {confidence_text} · {source}. {accuracy_note}\nEvidence from readings: {readings}. {evidence_text}\n"
                  f"Recommended corrective action: {action}\nTechnician required: {tech}")
        if repair:
            answer = f"Recommended next steps for this diagnosis:\n{answer}"
    return {"language": language, "intent": "repair_guidance" if repair else "diagnostic_result",
            "source": source, "answer": answer, "workflow": None,
            "suggestions": ["How can I fix this?", "Prepare a technician handover"] if lang == "en" else ["इसे कैसे ठीक करें?", "तकनीशियन के लिए विवरण बनाएँ"]}


def _fmt(value, digits=1):
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return None


def _context(context):
    context = context if isinstance(context, dict) else {}
    dx = context.get("diagnosis") if isinstance(context.get("diagnosis"), dict) else None
    money = context.get("money") if isinstance(context.get("money"), dict) else {}
    return context, dx, money


def _evidence(dx, lang, source="UNKNOWN"):
    if not dx:
        return []
    if dx.get("simple"):
        return ["The live view uses a current threshold and cannot identify a specific fault." if lang == "en"
                else "लाइव दृश्य करंट की सीमा पर आधारित है और किसी खास खराबी की पहचान नहीं कर सकता।"]
    features = dx.get("features") or {}
    probs = dx.get("probs") or {}
    top = dx.get("top")
    out = []
    if top == "partial_shade" and _fmt(features.get("step_score")):
        out.append((f"The {'simulated ' if source == 'SIMULATED' else ''}curve has a step-like feature (step score {_fmt(features.get('step_score'))})." if lang == "en"
                    else f"वक्र में सीढ़ी जैसा बदलाव है (स्टेप स्कोर {_fmt(features.get('step_score'))})।"))
    if top == "series_resistance" and _fmt(features.get("rs_ratio")):
        out.append((f"The modeled series-resistance feature is {_fmt(features.get('rs_ratio'))}× its expected value." if lang == "en"
                    else f"मॉडल में श्रृंखला प्रतिरोध का संकेत अपेक्षित मान से {_fmt(features.get('rs_ratio'))} गुना है।"))
    if top == "soiling" and _fmt(features.get("isc_ratio")):
        out.append(((f"Simulated Isc-to-expected ratio is {_fmt(features.get('isc_ratio'))}." if source == "SIMULATED" else f"Measured-to-expected Isc ratio is {_fmt(features.get('isc_ratio'))}.") if lang == "en"
                    else (f"सिम्युलेटेड Isc और अपेक्षित Isc का अनुपात {_fmt(features.get('isc_ratio'))} है।" if source == "SIMULATED" else f"मापा गया और अपेक्षित Isc अनुपात {_fmt(features.get('isc_ratio'))} है।")))
    if top == "bypass_short" and _fmt(features.get("voc_ratio")):
        out.append(((f"Simulated Voc-to-expected ratio is {_fmt(features.get('voc_ratio'))}." if source == "SIMULATED" else f"Measured-to-expected Voc ratio is {_fmt(features.get('voc_ratio'))}.") if lang == "en"
                    else (f"सिम्युलेटेड Voc और अपेक्षित Voc का अनुपात {_fmt(features.get('voc_ratio'))} है।" if source == "SIMULATED" else f"मापा गया और अपेक्षित Voc अनुपात {_fmt(features.get('voc_ratio'))} है।")))
    if not out:
        out.extend((dx.get("evidence") or {}).get(top, [])[:2])
        out = [str(x.get("key", "Evidence recorded by the diagnostic engine.") if isinstance(x, dict) else x) for x in out]
    p = probs.get(top)
    if p is not None:
        out.append((f"Model confidence for this class is {float(p) * 100:.0f}%; it is not field-validated accuracy." if lang == "en"
                    else f"इस श्रेणी के लिए मॉडल का विश्वास {float(p) * 100:.0f}% है; यह वास्तविक क्षेत्र में प्रमाणित सटीकता नहीं है।"))
    return out


def workflow_intent(message, language):
    """Recognize local maintenance UI actions; this never sends a message."""
    text = (message or "").lower()
    lang = selected_language(message, language)
    if any(x in text for x in ("stop speaking", "stop talking", "चुप", "बोलना बंद", "रोकिए")):
        return {"action": "stop_speaking"}
    if any(x in text for x in ("communication history", "recent messages", "message history", "recent communication", "संचार इतिहास", "हाल के संदेश", "पिछले संदेश")):
        return {"action": "show_history"}
    if any(x in text for x in ("read the message", "read this aloud", "read it aloud", "speak the draft", "message aloud", "संदेश पढ़कर सुन", "संदेश सुनाओ", "मसौदा पढ़कर सुन")):
        return {"action": "read_draft"}
    if any(x in text for x in ("translate", "hindi version", "अनुवाद", "अनुवाद करें", "हिंदी में अनुवाद", "हिन्दी में अनुवाद")):
        target = "en" if any(x in text for x in ("into english", "in english", "अंग्रेज़ी में", "अंग्रेजी में")) else "hi"
        return {"action": "translate_draft", "language": target}
    if any(x in text for x in ("draft", "prepare", "whatsapp", "email", "message to", "explain this issue to", "technician ko", "संदेश", "मसौदा", "ईमेल", "व्हाट्सऐप", "तकनीशियन को बत", "तकनीशियन को समझा")):
        channel = "whatsapp" if any(x in text for x in ("whatsapp", "व्हाट्सऐप")) else "email" if any(x in text for x in ("email", "ईमेल")) else None
        target = "hi" if any(x in text for x in ("in hindi", "हिंदी में", "हिन्दी में")) else "en" if any(x in text for x in ("in english", "अंग्रेज़ी में", "अंग्रेजी में")) else lang
        technician = any(x in text for x in ("explain this issue to", "explain issue to", "technician ko", "तकनीशियन को बत", "तकनीशियन को समझा"))
        return {"action": "prepare_draft", "channel": channel, "language": target, "category": "technician" if technician else None,
                "message_type": "maintenance"}
    if any(x in text for x in ("find a technician", "find technician", "recommend a technician", "technician for", "service provider", "technician near", "तकनीशियन खोज", "तकनीशियन ढूंढ", "तकनीशियन ढूँढ", "किस तकनीशियन", "सेवा प्रदाता")):
        return {"action": "find_contact", "category": "technician"}
    return None


def answer(message, language="auto", context=None, history=None):
    """Return an answer using only supplied application facts and fixed safe guidance."""
    lang = selected_language(message, language)
    context, dx, money = _context(context)
    source = str(context.get("source") or (dx or {}).get("source") or "UNKNOWN").upper()
    if source not in ("SIMULATED", "REAL", "PHYSICAL", "MODELED", "UNKNOWN"):
        source = "UNKNOWN"
    asset = str(context.get("asset_id") or context.get("node_id") or "—")[:80]
    loss = _fmt(money.get("loss_pct", context.get("loss_pct")))
    kwh = _fmt(money.get("kwh_day"), 2)
    rupees = _fmt(money.get("inr_day"), 1)
    top = (dx or {}).get("top")
    label = FAULT_NAMES.get(top, ("not identified", "पहचान नहीं हुई"))[0 if lang == "en" else 1]
    certainty = (dx or {}).get("certainty") or {}
    certainty = certainty.get("level") if isinstance(certainty, dict) else certainty
    msg = (message or "").lower()
    # Carry topic across short follow-ups ("why?", "and then?", "क्यों?") while grounding
    # every answer in the current dashboard context rather than prior assistant claims.
    turns = [x for x in (history or []) if isinstance(x, dict) and x.get("role") == "user" and isinstance(x.get("content"), str)]
    if turns and len(msg) < 100 and re.search(r"\b(it|that|this|why|more|then)\b|यह|उस|इसे|क्यों|और", msg):
        msg += " " + turns[-1]["content"].lower()[:300]
    is_hi = lang in ("hi", "hinglish")
    workflow = workflow_intent(message, language)
    prefix = (f"Asset {asset} · source {source}. " if not is_hi else f"संपत्ति {asset} · स्रोत {source}। ")
    if not dx or not top or (dx.get("status") in ("unknown", "uncertain") and not dx.get("probs")):
        text = ("There is not enough diagnostic information in the current view to identify a fault. Share a sweep or select a simulated case; I will not guess." if not is_hi
                else "वर्तमान दृश्य में खराबी पहचानने के लिए पर्याप्त जानकारी नहीं है। एक स्वीप साझा करें या सिम्युलेटेड स्थिति चुनें; मैं अनुमान नहीं लगाऊँगा।")
        return dict(language=lang, intent="insufficient_evidence", answer=prefix + text, source=source, suggestions=[], workflow=workflow)

    if any(k in msg for k in ("checklist", "inspect", "जांच", "जाँच", "देखूं", "देखूँ", "सूची")):
        title = "Safe visual inspection checklist:" if not is_hi else "सुरक्षित दृश्य जाँच सूची:"
        content = "\n".join(f"{i+1}. {x}" for i, x in enumerate(SAFE_STEPS[lang]))
        intent = "checklist"
    elif any(k in msg for k in ("technician", "handover", "हैंडओवर", "तकनीशियन", "मैकेनिक", "whatsapp", "email", "ईमेल")):
        evidence = _evidence(dx, lang, source)
        title = "Technician handover (draft):" if not is_hi else "तकनीशियन के लिए विवरण (मसौदा):"
        fields = ([f"Asset: {asset}", f"Source: {source}; timestamp: {context.get('timestamp') or 'not available'}",
                   f"Possible issue: {label}", f"Evidence: {' '.join(evidence) if evidence else 'Not available'}",
                   f"Uncertainty: {certainty or 'not available'}", f"Estimated impact: {loss + '%' if loss else 'not available'} loss; {kwh + ' kWh/day' if kwh else 'energy estimate unavailable'}; assumptions {money.get('assumptions', 'shown in dashboard')}",
                   "Request: please have a qualified technician perform an inspection; this is a suspected fault, not a confirmed diagnosis."] if not is_hi else
                  [f"संपत्ति: {asset}", f"स्रोत: {source}; समय: {context.get('timestamp') or 'उपलब्ध नहीं'}",
                   f"संभावित समस्या: {label}", f"साक्ष्य: {' '.join(evidence) if evidence else 'उपलब्ध नहीं'}",
                   f"अनिश्चितता: {certainty or 'उपलब्ध नहीं'}", f"अनुमानित प्रभाव: {loss + '%' if loss else 'उपलब्ध नहीं'} हानि; {kwh + ' kWh/दिन' if kwh else 'ऊर्जा अनुमान उपलब्ध नहीं'}; मान्यताएँ डैशबोर्ड में देखें",
                   "अनुरोध: योग्य तकनीशियन से जाँच करवाएँ; यह संदिग्ध खराबी है, पुष्ट निदान नहीं।"])
        content, intent = "\n".join(fields), "handover"
    elif any(k in msg for k in ("priority", "high priority", "प्राथमिकता", "स्कोर", "score")):
        score = context.get("maintenance_score")
        factors=context.get("maintenance_factors") or {}
        factor_text=", ".join(f"{k} {float(v):.2f}" for k,v in factors.items() if isinstance(v,(int,float)))
        if score is None:
            text = "No matching maintenance priority is available in the current context." if not is_hi else "वर्तमान जानकारी में संबंधित रखरखाव प्राथमिकता उपलब्ध नहीं है।"
        elif not is_hi:
            text = f"Maintenance triage score: {score}. " + (f"Current factors (normalized 0–1): {factor_text}. " if factor_text else "Factor details are not available in this view. ") + "It ranks known issues using severity, duration, recurrence, impact and evidence; it does not predict a future failure."
        else:
            text = f"रखरखाव प्राथमिकता स्कोर: {score}। " + (f"वर्तमान कारक (0–1): {factor_text}। " if factor_text else "इस दृश्य में कारकों का विवरण उपलब्ध नहीं है। ") + "यह गंभीरता, अवधि, दोहराव, प्रभाव और साक्ष्य के आधार पर दर्ज समस्याओं को क्रम देता है; यह भविष्य की खराबी की भविष्यवाणी नहीं है।"
        title, content, intent = "", text, "priority"
    elif any(k in msg for k in ("energy", "kwh", "loss", "power", "ऊर्जा", "हानि", "बिजली", "कितना")):
        if loss is None:
            content = "No loss estimate is available in this view." if not is_hi else "इस दृश्य में हानि का अनुमान उपलब्ध नहीं है।"
        else:
            content = (f"The current estimate is {loss}% power loss" + (f", about {kwh} kWh/day and ₹{rupees}/day." if kwh and rupees else ".") + " These are modeled estimates, not metered energy or verified savings." if not is_hi else
                       f"वर्तमान अनुमान {loss}% बिजली हानि का है" + (f", लगभग {kwh} kWh/दिन और ₹{rupees}/दिन।" if kwh and rupees else "।") + " ये मॉडल-आधारित अनुमान हैं, मीटर से मापी ऊर्जा या प्रमाणित बचत नहीं।")
        title, intent = "", "impact"
    elif any(k in msg for k in ("curve", "i-v", "iv ", "isc", "voc", "pmax", "वक्र")):
        content = (("An I–V curve shows current at each voltage while a panel is swept. Isc is current near zero voltage, Voc is voltage near zero current, and Pmax is the largest voltage × current point. " if not is_hi else "I–V वक्र स्वीप के दौरान हर वोल्टेज पर करंट दिखाता है। Isc लगभग शून्य वोल्टेज पर करंट, Voc लगभग शून्य करंट पर वोल्टेज, और Pmax वोल्टेज × करंट का सबसे बड़ा मान है। ") + ("The current view is simulated." if source == "SIMULATED" else "The displayed source label and badges identify which values are measured or modeled." if not is_hi else "वर्तमान दृश्य सिम्युलेटेड है।" if source == "SIMULATED" else "दृश्य के स्रोत लेबल और बैज बताते हैं कि कौन-से मान मापे गए हैं या मॉडल से आए हैं।"))
        title, intent = "", "curve"
    else:
        evidence = _evidence(dx, lang, source)
        if (dx or {}).get("simple"):
            content = ("The live view sees a current level that may indicate reduced output, but it cannot distinguish shade, dust, changing light, or a sensor issue. " if not is_hi else "लाइव दृश्य में करंट कम दिख सकता है, लेकिन इससे छाया, धूल, प्रकाश में बदलाव या सेंसर की समस्या में अंतर नहीं किया जा सकता। ") + ("Check the light source and visible panel surface; ask a qualified technician about electrical concerns." if not is_hi else "प्रकाश स्रोत और पैनल की दिखाई देने वाली सतह देखें; बिजली से जुड़ी चिंता के लिए योग्य तकनीशियन से संपर्क करें।")
        else:
            if top == "healthy":
                content = ("The analysis indicates the healthy class; no modeled fault stands out in this view." if not is_hi else
                           "विश्लेषण स्वस्थ श्रेणी दिखाता है; इस दृश्य में कोई मॉडल-आधारित खराबी प्रमुख नहीं है।")
            else:
                content = ((f"The analysis indicates {label} as the most likely cause of reduced solar performance." if not is_hi else
                            f"विश्लेषण के अनुसार सौर प्रदर्शन में कमी का सबसे संभावित कारण {label} है।"))
            if evidence:
                content += (" Supporting information: " if not is_hi else " सहायक जानकारी: ") + " ".join(evidence)
            probs=(dx or {}).get("probs") or {}
            alternatives=[(k,v) for k,v in sorted(probs.items(),key=lambda item:item[1],reverse=True) if k!=top and isinstance(v,(int,float)) and v>=0.1][:2]
            if alternatives:
                names=[f"{FAULT_NAMES.get(k,(k,k))[0 if not is_hi else 1]} {float(v)*100:.0f}%" for k,v in alternatives]
                content += (" Other possibilities: " if not is_hi else " अन्य संभावनाएँ: ") + ", ".join(names) + "."
            actions = {
                "soiling": ("Recommended action: visually inspect the panel surface from a safe location; arrange cleaning using the site’s approved procedure if soiling is present.", "सुझाव: सुरक्षित स्थान से पैनल की सतह देखें; धूल/गंदगी दिखे तो साइट की स्वीकृत प्रक्रिया से सफाई करवाएँ।"),
                "partial_shade": ("Recommended action: check for new shade from a safe location and compare readings under similar light conditions.", "सुझाव: सुरक्षित स्थान से नई छाया की जाँच करें और समान प्रकाश स्थितियों में रीडिंग की तुलना करें।"),
                "series_resistance": ("Recommended action: have a qualified technician inspect electrical connections and wiring.", "सुझाव: योग्य तकनीशियन से विद्युत कनेक्शन और वायरिंग की जाँच करवाएँ।"),
                "bypass_short": ("Recommended action: have a qualified technician inspect the bypass-diode circuit and module; do not open or touch electrical parts.", "सुझाव: योग्य तकनीशियन से बायपास डायोड सर्किट और मॉड्यूल की जाँच करवाएँ; बिजली के भाग न खोलें और न छुएँ।"),
                "light_change": ("Recommended action: compare the reading with light and weather conditions at that time; investigate the sensor if the change persists.", "सुझाव: उस समय की रोशनी और मौसम से रीडिंग की तुलना करें; बदलाव बना रहे तो सेंसर की जाँच करवाएँ।"),
                "healthy": ("Recommended action: continue routine monitoring; ask a qualified technician to investigate if reduced output persists.", "सुझाव: नियमित निगरानी जारी रखें; आउटपुट कम बना रहे तो योग्य तकनीशियन से जाँच करवाएँ।"),
            }
            action = actions.get(top, actions["light_change"])
            content += (" " + action[0] if not is_hi else " " + action[1])
            content += (" Treat this as a diagnostic lead for inspection, not a field-confirmed finding." if not is_hi else
                        " इसे जाँच के लिए निदान संकेत मानें, क्षेत्र में पुष्ट निष्कर्ष नहीं।")
        title, intent = "", "explain"
    answer_text = prefix + ((title + "\n") if title else "") + content
    return dict(language=lang, intent=intent, answer=answer_text, source=source, conversation_turns=len(turns), workflow=workflow,
                suggestions=(["Why this diagnosis?", "Prepare a safe inspection checklist", "Prepare a technician handover"] if not is_hi else ["यह निदान क्यों?", "सुरक्षित जाँच सूची बनाएँ", "तकनीशियन के लिए विवरण बनाएँ"]))
