"""Fault resolution: extends the EXISTING tickets table (no parallel system).

tickets gains: fault_key, stage, contact_id, report_id, notes, updated_ts, verify_json, verified.
New tables: contacts (service directory, starts EMPTY), reports (what was generated), ticket_history.
Stages: detected -> report_generated -> contacted -> inspection -> awaiting_verification -> resolved (+ reopened).
Nothing here sends anything: drafts are text and mailto:/tel: links the person opens themselves.
"""
import hashlib
import json
import time
import urllib.parse

from . import i18n

STAGES = ["detected", "report_generated", "contacted", "inspection", "awaiting_verification", "resolved", "reopened"]
STAGE_TO_MAINT = {"detected": "pending", "report_generated": "pending", "contacted": "pending", "inspection": "inspection",
                  "awaiting_verification": "inspection", "resolved": "resolved", "reopened": "pending"}
CATEGORIES = ["technician", "cleaning", "manufacturer", "site_manager", "authority"]
CONTACT_FIELDS = ["name", "category", "phone", "email", "area", "website", "hours", "notes", "preferred",
                  "active", "consent_status", "consent_note", "consent_verified", "is_demo", "channels",
                  "language_pref", "role", "capabilities", "organization"]
NEW_TICKET_COLS = dict(fault_key="TEXT", stage="TEXT", contact_id="INTEGER", report_id="TEXT", notes="TEXT", updated_ts="REAL",
                       verify_json="TEXT", verified="INTEGER", snapshot="TEXT")


def init(con):
    con.execute("""CREATE TABLE IF NOT EXISTS contacts (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, category TEXT, phone TEXT, email TEXT,
        area TEXT, website TEXT, hours TEXT, notes TEXT, preferred TEXT)""")
    contact_cols = {"active": "INTEGER NOT NULL DEFAULT 1", "consent_status": "TEXT NOT NULL DEFAULT 'not_given'",
                    "consent_note": "TEXT NOT NULL DEFAULT ''", "channels": "TEXT NOT NULL DEFAULT '[]'",
                    "language_pref": "TEXT NOT NULL DEFAULT 'en'", "role": "TEXT NOT NULL DEFAULT ''",
                    "capabilities": "TEXT NOT NULL DEFAULT ''", "consent_verified": "INTEGER NOT NULL DEFAULT 0",
                    "is_demo": "INTEGER NOT NULL DEFAULT 0", "organization": "TEXT NOT NULL DEFAULT ''"}
    have_contacts = {r[1] for r in con.execute("PRAGMA table_info(contacts)")}
    for col, ty in contact_cols.items():
        if col not in have_contacts:
            con.execute(f"ALTER TABLE contacts ADD COLUMN {col} {ty}")
    con.execute("""CREATE TABLE IF NOT EXISTS reports (id TEXT PRIMARY KEY, ts REAL, fault_id TEXT, fault_key TEXT, ticket_id INTEGER, recipient TEXT,
        lang TEXT, snapshot TEXT)""")
    con.execute("""CREATE TABLE IF NOT EXISTS ticket_history (id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id INTEGER, ts REAL, stage TEXT, note TEXT,
        contact_id INTEGER, report_id TEXT)""")
    con.execute("""CREATE TABLE IF NOT EXISTS notifications (id INTEGER PRIMARY KEY AUTOINCREMENT, fault_key TEXT, fault_id TEXT,
        ticket_id INTEGER, contact_id INTEGER, channel TEXT, message_type TEXT, language TEXT, message TEXT, source TEXT,
        ts REAL, status TEXT, provider_ref TEXT, error TEXT, follow_up INTEGER DEFAULT 0)""")
    con.execute("""CREATE TABLE IF NOT EXISTS notification_automation (
        id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL DEFAULT 0,
        severity_levels TEXT NOT NULL DEFAULT '["high","critical"]', contact_ids TEXT NOT NULL DEFAULT '[]',
        cooldown_seconds INTEGER NOT NULL DEFAULT 3600, updated_ts REAL)""")
    con.execute("""INSERT OR IGNORE INTO notification_automation(id,enabled,severity_levels,contact_ids,cooldown_seconds)
        VALUES(1,0,'["high","critical"]','[]',3600)""")
    con.execute("""CREATE TABLE IF NOT EXISTS notification_automation_state (
        incident_key TEXT NOT NULL, contact_id INTEGER NOT NULL, last_attempt_ts REAL NOT NULL,
        attempt_no INTEGER NOT NULL DEFAULT 1, last_notification_id INTEGER, outcome TEXT,
        PRIMARY KEY(incident_key,contact_id))""")
    con.execute("""CREATE TABLE IF NOT EXISTS notification_automation_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, incident_key TEXT NOT NULL, fault_key TEXT,
        fault_id TEXT, contact_id INTEGER, severity TEXT, source TEXT, outcome TEXT NOT NULL,
        reason TEXT, notification_id INTEGER, event_key TEXT UNIQUE)""")
    event_cols = {r[1] for r in con.execute("PRAGMA table_info(notification_automation_events)")}
    if "event_key" not in event_cols:
        con.execute("ALTER TABLE notification_automation_events ADD COLUMN event_key TEXT")
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS notification_auto_event_key ON notification_automation_events(event_key)")
    have = {r[1] for r in con.execute("PRAGMA table_info(tickets)")}
    for col, ty in NEW_TICKET_COLS.items():
        if col not in have:
            con.execute(f"ALTER TABLE tickets ADD COLUMN {col} {ty}")
    _seed_demo_contacts(con)
    con.commit()


def _seed_demo_contacts(con):
    demos = [
        ("DEMO DATA — SunClean PV Services", "cleaning", "Solar PV and panel cleaning", "DEMO AREA — fictional"),
        ("DEMO DATA — VoltCare Solar Systems", "technician", "Electrical systems and inverter maintenance", "DEMO AREA — fictional"),
        ("DEMO DATA — BrightPath Solar Inspection", "technician", "General solar inspection and maintenance", "DEMO AREA — fictional"),
    ]
    for name, category, capabilities, area in demos:
        if con.execute("SELECT 1 FROM contacts WHERE name=? AND is_demo=1", (name,)).fetchone():
            continue
        con.execute("""INSERT INTO contacts(name,category,phone,email,area,website,hours,notes,preferred,active,
            consent_status,consent_note,channels,language_pref,role,capabilities,organization,consent_verified,is_demo)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (name, category, "", "", area, "", "", "Fictional demonstration record. No real contact details.", "either", 1,
             "not_given", "", "[]", "en", "Demo provider", capabilities, "DEMO DATA", 0, 1))


def fault_id(key):
    return "F-" + hashlib.sha1(key.encode()).hexdigest()[:6].upper()


# ---------------------------------------------------------------- service directory
def _clean(d):
    c = {k: (str(d.get(k)).strip() if d.get(k) not in (None, "") else "") for k in CONTACT_FIELDS}
    if c["category"] not in CATEGORIES:
        raise ValueError("category")
    if not c["name"]:
        raise ValueError("name")
    c["preferred"] = c["preferred"] if c["preferred"] in ("phone", "email", "either") else "either"
    c["active"] = int(d.get("active", True) not in (False, 0, "0", "false", "inactive"))
    c["consent_status"] = str(d.get("consent_status") or "not_given")
    if c["consent_status"] not in ("not_given", "granted", "revoked"):
        raise ValueError("consent_status")
    c["consent_note"] = str(d.get("consent_note") or "").strip()[:500]
    c["consent_verified"] = int(d.get("consent_verified", False) not in (False, 0, "0", "false", "False", ""))
    c["is_demo"] = int(d.get("is_demo", False) not in (False, 0, "0", "false", "False", ""))
    if c["consent_verified"] and (c["consent_status"] != "granted" or not c["consent_note"]):
        raise ValueError("consent_verified")
    c["channels"] = d.get("channels") or []
    if isinstance(c["channels"], str):
        try:
            c["channels"] = json.loads(c["channels"])
        except ValueError:
            c["channels"] = []
    if not isinstance(c["channels"], list) or any(x not in ("whatsapp", "email") for x in c["channels"]):
        raise ValueError("channels")
    c["channels"] = json.dumps(sorted(set(c["channels"])))
    c["language_pref"] = str(d.get("language_pref") or "en")
    if c["language_pref"] not in ("en", "hi"):
        raise ValueError("language_pref")
    c["role"] = str(d.get("role") or "").strip()[:100]
    c["capabilities"] = str(d.get("capabilities") or "").strip()[:500]
    c["organization"] = str(d.get("organization") or "").strip()[:160]
    if c["email"] and not __import__("re").fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", c["email"]):
        raise ValueError("email")
    if c["phone"]:
        digits = "".join(x for x in c["phone"] if x.isdigit())
        if len(digits) < 7 or len(digits) > 15 or any(x not in "+0123456789 ()-" for x in c["phone"]):
            raise ValueError("phone")
    return c


def contact_row(r):
    out = dict(zip(["id"] + CONTACT_FIELDS, r))
    out["active"] = bool(out["active"])
    out["consent_verified"] = bool(out["consent_verified"])
    out["is_demo"] = bool(out["is_demo"])
    try:
        out["channels"] = json.loads(out["channels"] or "[]")
    except (TypeError, ValueError):
        out["channels"] = []
    return out


def contacts(con):
    return [contact_row(r) for r in con.execute("SELECT id, " + ",".join(CONTACT_FIELDS) + " FROM contacts ORDER BY category, name")]


def contact_add(con, d):
    c = _clean(d)
    cur = con.execute("INSERT INTO contacts (" + ",".join(CONTACT_FIELDS) + ") VALUES (" + ",".join("?" * len(CONTACT_FIELDS)) + ")", [c[k] for k in CONTACT_FIELDS])
    con.commit()
    return cur.lastrowid


def contact_update(con, cid, d):
    c = _clean(d)
    cur = con.execute("UPDATE contacts SET " + ",".join(f"{k}=?" for k in CONTACT_FIELDS) + " WHERE id=?", [c[k] for k in CONTACT_FIELDS] + [cid])
    con.commit()
    return cur.rowcount > 0


def contact_delete(con, cid):
    con.execute("DELETE FROM contacts WHERE id=?", (cid,))
    con.commit()


def match(con, category, area):
    """Contacts for a service category, ranked by category (exact only) then by service area match."""
    area = (area or "").lower()

    def rank(c):
        a = (c["area"] or "").lower()
        return 0 if a and area and (a in area or area in a) else 1 if not a else 2
    return sorted([c for c in contacts(con) if c["category"] == category and c["active"]], key=lambda c: (rank(c), c["name"].lower()))


def notification_history(con, limit=100):
    rows = con.execute("""SELECT n.id,n.fault_id,n.ticket_id,n.contact_id,c.name,c.phone,c.email,n.channel,n.message_type,
        n.language,n.message,n.source,n.ts,n.status,n.provider_ref,n.error,n.follow_up FROM notifications n
        LEFT JOIN contacts c ON c.id=n.contact_id ORDER BY n.id DESC LIMIT ?""", (max(1, min(int(limit), 250)),)).fetchall()
    cols = ("id", "fault_id", "ticket_id", "contact_id", "recipient", "phone", "email", "channel", "message_type",
            "language", "message", "source", "ts", "status", "provider_ref", "error", "follow_up")
    out = []
    for row in rows:
        item = dict(zip(cols, row))
        item["follow_up"] = bool(item["follow_up"])
        if str(item.get("source", "")).upper() == "REAL":
            item["source"] = "PHYSICAL"
        item["phone"] = _mask(item["phone"])
        item["email"] = _mask_email(item["email"])
        out.append(item)
    return out


def notification_automation(con):
    row = con.execute("SELECT enabled,severity_levels,contact_ids,cooldown_seconds,updated_ts FROM notification_automation WHERE id=1").fetchone()
    if not row:
        return dict(enabled=False, severity_levels=["high", "critical"], contact_ids=[], cooldown_seconds=3600, updated_ts=None)
    try:
        levels, contacts = json.loads(row[1]), json.loads(row[2])
    except (TypeError, ValueError):
        levels, contacts = ["high", "critical"], []
    return dict(enabled=bool(row[0]), severity_levels=levels, contact_ids=contacts,
                cooldown_seconds=row[3], updated_ts=row[4])


def notification_automation_save(con, enabled, severity_levels, contact_ids, cooldown_seconds):
    con.execute("""UPDATE notification_automation SET enabled=?,severity_levels=?,contact_ids=?,
        cooldown_seconds=?,updated_ts=? WHERE id=1""",
        (int(bool(enabled)), json.dumps(sorted(set(severity_levels))), json.dumps(sorted(set(contact_ids))),
         int(cooldown_seconds), time.time()))
    con.commit()


def notification_automation_events(con, limit=100):
    rows = con.execute("""SELECT e.id,e.ts,e.incident_key,e.fault_id,e.contact_id,c.name,e.severity,e.source,
        e.outcome,e.reason,e.notification_id FROM notification_automation_events e
        LEFT JOIN contacts c ON c.id=e.contact_id ORDER BY e.id DESC LIMIT ?""",
        (max(1, min(int(limit), 300)),)).fetchall()
    keys = ("id","ts","incident_key","fault_id","contact_id","contact","severity","source","outcome","reason","notification_id")
    return [dict(zip(keys, row)) for row in rows]


def _mask(value):
    if not value:
        return ""
    return "••••" + value[-4:]


def _mask_email(value):
    if not value or "@" not in value:
        return ""
    name, domain = value.split("@", 1)
    return (name[:1] + "•••@" + domain) if name else "•••@" + domain


# ---------------------------------------------------------------- tickets
def ticket_get(con, key=None, tid=None):
    sql = "SELECT id, ts, site, label, status, fault_key, stage, contact_id, report_id, notes, updated_ts, verify_json, verified FROM tickets WHERE "
    r = con.execute(sql + ("fault_key=? ORDER BY id DESC LIMIT 1" if key else "id=?"), (key if key else tid,)).fetchone()
    if not r:
        return None
    t = dict(zip(["id", "ts", "site", "label", "status", "fault_key", "stage", "contact_id", "report_id", "notes", "updated_ts", "verify", "verified"], r))
    t["verify"] = json.loads(t["verify"]) if t["verify"] else None
    t["code"] = "T-%04d" % t["id"]
    return t


def ticket_create(con, key, site, label):
    t = ticket_get(con, key=key)
    if t and t["stage"] != "resolved":
        return t
    now = time.time()
    cur = con.execute("INSERT INTO tickets (ts, site, label, status, fault_key, stage, updated_ts) VALUES (?,?,?,?,?,?,?)",
                      (now, site, label, "open", key, "detected", now))
    con.execute("INSERT INTO ticket_history (ticket_id, ts, stage, note) VALUES (?,?,?,?)", (cur.lastrowid, now, "detected", "ticket created"))
    con.commit()
    return ticket_get(con, tid=cur.lastrowid)


def set_stage(con, tid, stage, note="", contact_id=None, report_id=None, verified=None, verify=None):
    if stage not in STAGES:
        raise ValueError("stage")
    now = time.time()
    sets, args = ["stage=?", "status=?", "updated_ts=?"], [stage, "closed" if stage == "resolved" else "open", now]
    if note:
        sets.append("notes=?"); args.append(note)
    if contact_id is not None:
        sets.append("contact_id=?"); args.append(contact_id)
    if report_id:
        sets.append("report_id=?"); args.append(report_id)
    if verified is not None:
        sets.append("verified=?"); args.append(int(verified))
    if verify is not None:
        sets.append("verify_json=?"); args.append(json.dumps(verify) if verify else None)
    con.execute("UPDATE tickets SET " + ",".join(sets) + " WHERE id=?", args + [tid])
    con.execute("INSERT INTO ticket_history (ticket_id, ts, stage, note, contact_id, report_id) VALUES (?,?,?,?,?,?)", (tid, now, stage, note, contact_id, report_id))
    con.commit()


def history(con, tid=None, limit=100):
    sql = "SELECT h.id, h.ticket_id, h.ts, h.stage, h.note, h.contact_id, h.report_id, t.site, t.fault_key, t.verified FROM ticket_history h JOIN tickets t ON t.id=h.ticket_id"
    rows = con.execute(sql + (" WHERE h.ticket_id=?" if tid else "") + " ORDER BY h.id DESC LIMIT ?", ((tid, limit) if tid else (limit,))).fetchall()
    return [dict(id=r[0], ticket="T-%04d" % r[1], ticket_id=r[1], ts=r[2], stage=r[3], note=r[4], contact_id=r[5], report_id=r[6], site=r[7], fault_key=r[8],
                 verified=("measurement" if (r[4] or "").startswith("Verified by measurement") else "simulation" if (r[4] or "").startswith("Verified in SIMULATION") else None)) for r in rows]


def reports(con, limit=50):
    return [dict(id=r[0], ts=r[1], fault_id=r[2], fault_key=r[3], ticket_id=r[4], recipient=r[5], lang=r[6])
            for r in con.execute("SELECT id, ts, fault_id, fault_key, ticket_id, recipient, lang FROM reports ORDER BY ts DESC LIMIT ?", (limit,))]


def new_report_id(con):
    n = con.execute("SELECT COUNT(*) FROM reports").fetchone()[0] + 1
    return "R-%s-%04d" % (time.strftime("%y%m%d"), n)


# ---------------------------------------------------------------- drafts (never sent by SuryaNidaan)
def draft(lang, recipient, ctx, contact=None):
    """Subject and body customised to the fault. mailto:/tel: links are opened by the person in their own apps."""
    p = dict(node=ctx["node"], fault=ctx["fault"], when=ctx["when"], obs=ctx["obs"], steps=ctx["steps"], loc=ctx.get("loc", ""), report=ctx.get("report_id") or "-",
             source=ctx.get("source", ""))
    subject = i18n.t(lang, f"letter.{recipient}.subject", p)
    body = i18n.t(lang, f"letter.{recipient}.body", p)
    out = dict(recipient=recipient, subject=subject, body=body, to_name=contact["name"] if contact else "", to_email=contact["email"] if contact else "",
               to_phone=contact["phone"] if contact else "")
    out["mailto"] = ("mailto:%s?subject=%s&body=%s" % (urllib.parse.quote(contact["email"]), urllib.parse.quote(subject), urllib.parse.quote(body))) if contact and contact["email"] else ""
    out["tel"] = ("tel:" + "".join(ch for ch in contact["phone"] if ch.isdigit() or ch == "+")) if contact and contact["phone"] else ""
    return out


# ---------------------------------------------------------------- verification by measurement
def verify_decision(v, now, state, green_since, avg_ma):
    """Live node: 'Verified by measurement' only when the 2 s average current is back in the normal (green) state for green_s seconds.
    Returns (status, info): waiting | verified | not_verified."""
    held = (now - green_since) if (state == "green" and green_since) else 0.0
    info = dict(before_ma=v.get("before_ma"), after_ma=avg_ma, held_s=round(held, 1), green_s=v["green_s"], window_s=v["window_s"], elapsed_s=round(now - v["started"], 1))
    if state == "green" and held >= v["green_s"]:
        return "verified", info
    if now - v["started"] > v["window_s"]:
        return "not_verified", info
    return "waiting", info
