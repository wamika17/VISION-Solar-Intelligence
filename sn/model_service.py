"""Server-side OpenAI-compatible conversational model adapter.

The adapter uses only the Python standard library. Credentials and model endpoint
configuration remain on the backend. Provider output is treated as untrusted data.
"""
import json
import os
import urllib.error
import urllib.request


def configured():
    provider = os.getenv("VISION_AI_PROVIDER", "offline").strip().lower()
    return (provider in ("openai_compatible", "openai") and bool(os.getenv("VISION_AI_API_KEY"))
            and bool(os.getenv("VISION_AI_MODEL")))


def _request(url, payload, headers, timeout):
    request = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                     headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise RuntimeError("AI provider HTTP %d: %s" % (exc.code, detail)) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError("AI provider request timed out or could not connect") from exc


def respond(message, language, context, history):
    """Return model-produced conversation text and a constrained frontend action."""
    if not configured():
        raise RuntimeError("Cloud conversational AI is not configured")
    base = os.getenv("VISION_AI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    timeout = max(3, min(int(os.getenv("VISION_AI_TIMEOUT_SECONDS", "20")), 60))
    system = (
        "You are VISION Community Assist, a concise and professional solar asset support assistant. "
        "Use only the supplied VISION_CONTEXT for asset diagnosis, evidence, provenance, impact estimates, "
        "and use backend_latest_diagnostic as the sole authority for fault class and measured Isc, Voc, and Pmax. "
        "If it is null, say no backend diagnostic is available and ask the user to run a sweep or choose a simulation. "
        "Never infer or fill in a missing engine diagnosis from the user's wording or browser context. "
        "priority and registered contacts. Never invent a reading, contact, diagnosis, accuracy, carbon saving, "
        "or predictive claim. SIMULATED data is not a physical measurement; preserve its source label. "
        "Model confidence is not field-validated accuracy. Give safe visual checks only; never instruct opening "
        "connectors or touching electrical equipment, and recommend a qualified technician for electrical work. "
        "You may request UI actions from this allow-list: find_contact, prepare_draft, translate_draft, "
        "read_draft, show_history, stop_speaking. Such an action only asks the UI to present a workflow; "
        "never claim a message was sent and never request automatic sending. Return only JSON with keys "
        "answer (string), intent (string), workflow (object or null), suggestions (array of strings). "
        "Reply naturally in the user's language. Auto mode can be English, Hindi or Hinglish."
    )
    user_payload = {"message": message, "language_mode": language, "VISION_CONTEXT": context,
                    "conversation_history": history[-12:]}
    payload = {"model": os.environ["VISION_AI_MODEL"],
               "messages": [{"role": "system", "content": system},
                            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)}],
               "response_format": {"type": "json_object"}, "temperature": 0.2}
    data = _request(base + "/chat/completions", payload,
                    {"Authorization": "Bearer " + os.environ["VISION_AI_API_KEY"],
                     "Content-Type": "application/json"}, timeout)
    try:
        content = data["choices"][0]["message"]["content"]
        result = json.loads(content)
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise RuntimeError("AI provider returned an invalid assistant response") from exc
    if not isinstance(result, dict) or not isinstance(result.get("answer"), str) or not result["answer"].strip():
        raise RuntimeError("AI provider returned an empty assistant response")
    workflow = result.get("workflow")
    allowed_actions = {"find_contact", "prepare_draft", "translate_draft", "read_draft", "show_history", "stop_speaking"}
    if not isinstance(workflow, dict) or workflow.get("action") not in allowed_actions:
        workflow = None
    else:
        action = workflow["action"]
        safe_workflow = {"action": action}
        if action in ("find_contact", "prepare_draft"):
            if workflow.get("category") in {"technician", "cleaning", "manufacturer", "site_manager", "authority"}:
                safe_workflow["category"] = workflow["category"]
        if action == "prepare_draft":
            if workflow.get("channel") in ("whatsapp", "email"):
                safe_workflow["channel"] = workflow["channel"]
            safe_workflow["language"] = workflow.get("language") if workflow.get("language") in ("en", "hi") else ("hi" if language == "hinglish" else language)
            safe_workflow["message_type"] = "maintenance"
        if action == "translate_draft":
            safe_workflow["language"] = workflow.get("language") if workflow.get("language") in ("en", "hi") else "hi"
        workflow = safe_workflow
    return {"answer": result["answer"].strip(), "intent": str(result.get("intent") or "conversation")[:50],
            "workflow": workflow, "suggestions": [str(x)[:120] for x in result.get("suggestions", [])[:4]
                                                     if isinstance(x, (str, int, float))]}
