#!/usr/bin/env python3
"""Wedding eRSVP server. Python 3.8+ standard library only, SQLite storage.

Config (environment variables):
  RSVP_ADMIN_KEY       password for /admin (required)
  RSVP_HOST            bind address            (default 127.0.0.1)
  RSVP_PORT            port                    (default 8081)
  RSVP_DB              SQLite file path        (default ./rsvp.db)
  RSVP_MAX_PARTY       max pax per RSVP and per invitation (default 2)
  RSVP_CAPACITY        venue headcount target  (default 1000)
  RSVP_DEADLINE        last day to RSVP, YYYY-MM-DD (optional; form closes after)
  RSVP_REQUIRE_INVITE  1 = only personal invite links can RSVP (default 1)
  RSVP_PUBLIC_URL      public page URL used in exported links, e.g. https://example.com/rsvp/

Invitations: each family gets a link ?i=CODE with a seat limit. Anyone holding the link
can RSVP (one RSVP per phone number) until the family's seats are used up.

Headcount from the command line (on the server):
  sudo -u rsvp python3 /opt/wedding-rsvp/app.py count
or straight from SQLite:
  sqlite3 rsvp.db "SELECT * FROM headcount"
  sqlite3 rsvp.db "SELECT * FROM invite_status"
"""
import base64
import csv
import hmac
import html
import io
import json
import os
import re
import secrets
import sqlite3
import sys
import time
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("RSVP_DB", os.path.join(HERE, "rsvp.db"))
HOST = os.environ.get("RSVP_HOST", "127.0.0.1")
PORT = int(os.environ.get("RSVP_PORT", "8081"))
ADMIN_KEY = os.environ.get("RSVP_ADMIN_KEY", "")
MAX_PARTY = int(os.environ.get("RSVP_MAX_PARTY", "2"))
CAPACITY = int(os.environ.get("RSVP_CAPACITY", "1000"))
DEADLINE = os.environ.get("RSVP_DEADLINE", "")
REQUIRE_INVITE = os.environ.get("RSVP_REQUIRE_INVITE", "1") not in ("0", "false", "no", "")
PUBLIC_URL = os.environ.get("RSVP_PUBLIC_URL", "")

SIDES = {"groom": "Groom's side", "bride": "Bride's side", "both": "Both"}
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O/1/I, easy to read out loud

# invites: one per family/household, with the number of seats you're giving them
# rsvp:    one row per phone number (pax = people coming on that RSVP, 0 when not attending)
SCHEMA = """
CREATE TABLE IF NOT EXISTS invites (
  code        TEXT PRIMARY KEY,
  label       TEXT NOT NULL,
  side        TEXT CHECK (side IN ('groom', 'bride', 'both')),
  max_pax     INTEGER NOT NULL CHECK (max_pax >= 1),
  created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rsvp (
  id              INTEGER PRIMARY KEY,
  phone           TEXT NOT NULL UNIQUE,
  name            TEXT NOT NULL,
  side            TEXT NOT NULL CHECK (side IN ('groom', 'bride', 'both')),
  attending       INTEGER NOT NULL CHECK (attending IN (0, 1)),
  pax             INTEGER NOT NULL CHECK ((attending = 1 AND pax >= 1) OR (attending = 0 AND pax = 0)),
  message         TEXT NOT NULL DEFAULT '',
  show_message    INTEGER NOT NULL DEFAULT 1,
  message_hidden  INTEGER NOT NULL DEFAULT 0,
  invite_code     TEXT REFERENCES invites(code),
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL
);
"""

# Ready-made counting views: SELECT * FROM headcount;
VIEWS = """
DROP VIEW IF EXISTS headcount;
CREATE VIEW headcount AS SELECT
  COALESCE(SUM(pax), 0)                                   AS total_pax,
  COALESCE(SUM(CASE WHEN side = 'groom' THEN pax END), 0) AS groom_pax,
  COALESCE(SUM(CASE WHEN side = 'bride' THEN pax END), 0) AS bride_pax,
  COALESCE(SUM(CASE WHEN side = 'both'  THEN pax END), 0) AS both_pax,
  COALESCE(SUM(attending = 1), 0)                         AS yes_rsvps,
  COALESCE(SUM(attending = 0), 0)                         AS no_rsvps,
  COUNT(*)                                                AS total_rsvps
FROM rsvp;

DROP VIEW IF EXISTS headcount_by_side;
CREATE VIEW headcount_by_side AS SELECT
  side, SUM(pax) AS pax, SUM(attending = 1) AS yes_rsvps, SUM(attending = 0) AS no_rsvps
FROM rsvp GROUP BY side;

DROP VIEW IF EXISTS invite_status;
CREATE VIEW invite_status AS SELECT
  i.code, i.label, i.side, i.max_pax,
  COALESCE(SUM(r.pax), 0)                 AS used_pax,
  i.max_pax - COALESCE(SUM(r.pax), 0)     AS seats_left,
  COUNT(r.id)                             AS rsvps
FROM invites i LEFT JOIN rsvp r ON r.invite_code = i.code
GROUP BY i.code;

DROP VIEW IF EXISTS attending_guests;
CREATE VIEW attending_guests AS
  SELECT r.side, r.name, r.pax, r.phone, i.label AS invitation
  FROM rsvp r LEFT JOIN invites i ON i.code = r.invite_code
  WHERE r.attending = 1 ORDER BY r.side, i.label, r.name;

DROP VIEW IF EXISTS public_wishes;
CREATE VIEW public_wishes AS
  SELECT name, message, updated_at FROM rsvp
  WHERE message <> '' AND show_message = 1 AND message_hidden = 0
  ORDER BY updated_at DESC;
"""

# Simple per-IP throttles: (max requests, window seconds)
LIMITS = {"rsvp": (15, 600), "invite": (60, 600)}
_hits = {}


class RsvpError(Exception):
    pass


def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        # migrate databases created by earlier versions
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(rsvp)")}
        if "party_size" in cols:
            conn.execute("ALTER TABLE rsvp RENAME COLUMN party_size TO pax")
        if "show_message" not in cols:
            conn.execute("ALTER TABLE rsvp ADD COLUMN show_message INTEGER NOT NULL DEFAULT 1")
        if "message_hidden" not in cols:
            conn.execute("ALTER TABLE rsvp ADD COLUMN message_hidden INTEGER NOT NULL DEFAULT 0")
        if "invite_code" not in cols:
            conn.execute("ALTER TABLE rsvp ADD COLUMN invite_code TEXT REFERENCES invites(code)")
        conn.execute("CREATE INDEX IF NOT EXISTS rsvp_invite ON rsvp(invite_code)")
        conn.executescript(VIEWS)


def now_iso():
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def rsvp_closed():
    return bool(DEADLINE) and date.today().isoformat() > DEADLINE


def rate_limited(ip, bucket):
    limit, window = LIMITS[bucket]
    t = time.time()
    key = (bucket, ip)
    recent = [h for h in _hits.get(key, []) if t - h < window]
    recent.append(t)
    _hits[key] = recent
    return len(recent) > limit


def clean_code(raw):
    code = re.sub(r"[^A-Za-z0-9]", "", str(raw or "")).upper()
    return code if 4 <= len(code) <= 12 else ""


def invite_info(conn, code):
    row = conn.execute("SELECT * FROM invite_status WHERE code = ?", (code,)).fetchone()
    return dict(row) if row else None


def validate(data):
    """Return (clean_dict, None) or (None, error_message). Pax limits are checked in save()."""
    name = str(data.get("name", "")).strip()
    phone = re.sub(r"\D", "", str(data.get("phone", "")))
    if phone.startswith("60") and len(phone) >= 11:  # +60 12-345 6789 -> 0123456789
        phone = "0" + phone[2:]
    side = str(data.get("side", ""))
    attending = str(data.get("attending", ""))
    message = str(data.get("message", "")).strip()
    show = data.get("show_message", True) not in (False, "0", "false", "off", 0)

    if not 1 <= len(name) <= 100:
        return None, "Please enter your name."
    if not 7 <= len(phone) <= 15:
        return None, "Please enter a valid phone number."
    if attending not in ("yes", "no"):
        return None, "Please tell us if you're coming."
    if len(message) > 500:
        return None, "Message is too long (500 characters max)."
    pax = 0
    if attending == "yes":
        try:
            pax = int(data.get("pax", data.get("party_size", 0)))
        except (TypeError, ValueError):
            pax = 0
        if pax < 1:
            return None, "Please tell us how many pax are coming."

    return {
        "name": name, "phone": phone, "side": side, "attending": 1 if attending == "yes" else 0,
        "pax": pax, "message": message, "show_message": 1 if show else 0,
        "invite_code": clean_code(data.get("invite")),
    }, None


def save(r):
    """Insert or update by phone number, enforcing the invitation's seat limit.
    Returns True if it was an update. Raises RsvpError with a guest-facing message."""
    ts = now_iso()
    conn = db()
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")          # serialise seat checks so two relatives can't both grab the last seat
        existing = conn.execute("SELECT * FROM rsvp WHERE phone = ?", (r["phone"],)).fetchone()
        # a guest who already RSVP'd on their family's link stays on it, whichever link they edit from
        if r["pax"] > MAX_PARTY:
            raise RsvpError(f"No. of pax must be between 1 and {MAX_PARTY}.")
        code = r["invite_code"] or (existing["invite_code"] if existing else "") or ""
        if code:
            inv = conn.execute("SELECT * FROM invites WHERE code = ?", (code,)).fetchone()
            if not inv:
                raise RsvpError("This invitation link isn't valid. Please check the link you received.")
            if inv["side"]:
                r["side"] = inv["side"]
            if r["pax"] > inv["max_pax"]:
                raise RsvpError(f"This invitation is for up to {inv['max_pax']} pax.")
            used_by_others = conn.execute(
                "SELECT COALESCE(SUM(pax), 0) FROM rsvp WHERE invite_code = ? AND phone <> ?", (code, r["phone"])).fetchone()[0]
            left = inv["max_pax"] - used_by_others
            if r["attending"] and r["pax"] > left:
                if left <= 0:
                    raise RsvpError(f"This invitation is full ({inv['max_pax']} of {inv['max_pax']} pax already RSVP'd). "
                                    "If a family member RSVP'd for you, you're already counted.")
                raise RsvpError(f"Only {left} pax left on this invitation. Please reduce your number of pax.")
        else:
            if REQUIRE_INVITE and not existing:
                raise RsvpError("Please use the personal RSVP link from your invitation.")
        if r["side"] not in SIDES:
            raise RsvpError("Please pick whose side you're on.")

        conn.execute(
            """INSERT INTO rsvp (phone, name, side, attending, pax, message, show_message, invite_code, created_at, updated_at)
               VALUES (:phone, :name, :side, :attending, :pax, :message, :show_message, :invite_code, :ts, :ts)
               ON CONFLICT(phone) DO UPDATE SET
                 name = excluded.name, side = excluded.side, attending = excluded.attending, pax = excluded.pax,
                 message = excluded.message, show_message = excluded.show_message,
                 invite_code = excluded.invite_code, updated_at = excluded.updated_at""",
            {**r, "invite_code": code or None, "ts": ts},
        )
        conn.execute("COMMIT")
        return existing is not None
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def new_code(conn):
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
        if not conn.execute("SELECT 1 FROM invites WHERE code = ?", (code,)).fetchone():
            return code


def add_invites(text):
    """Bulk add from lines like 'Keluarga Ahmad, groom, 4'. Returns (added, errors)."""
    added, errors = 0, []
    with db() as conn:
        for n, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            parts = [p.strip() for p in line.rsplit(",", 2)]
            try:
                if len(parts) == 3:
                    label, side, seats = parts
                elif len(parts) == 2:
                    label, seats = parts
                    side = ""
                else:
                    raise ValueError
                side = side.lower() or None
                if side not in (None, *SIDES):
                    raise ValueError
                seats = int(seats)
                if not label or not 1 <= seats <= MAX_PARTY or len(label) > 120:
                    raise ValueError
            except ValueError:
                errors.append(f"line {n}: {line}")
                continue
            conn.execute("INSERT INTO invites (code, label, side, max_pax, created_at) VALUES (?, ?, ?, ?, ?)",
                         (new_code(conn), label, side, seats, now_iso()))
            added += 1
    return added, errors


def wishes(limit=300):
    with db() as conn:
        return [{"name": r["name"], "message": r["message"]}
                for r in conn.execute("SELECT name, message FROM public_wishes LIMIT ?", (limit,))]


def csv_safe(v):
    # Stop spreadsheet apps from executing guest-entered text as formulas.
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


ADMIN_CSS = """
body{font-family:system-ui,sans-serif;margin:0;padding:16px;background:#faf7f2;color:#2b2420}
h1{font-size:1.4rem;margin:0 0 16px} h2{font-size:1.15rem;margin:28px 0 10px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:20px}
.tile{background:#fff;border:1px solid #e8e0d4;border-radius:10px;padding:14px}
.tile b{display:block;font-size:1.8rem}
.tile span{font-size:.85rem;color:#7a6e63}
.tile.main{background:#2b2420;color:#f2c14e;border-color:#2b2420}
.tile.main span{color:#e8dcc4}
.tile.warn{border-color:#b3261e;background:#fdecea}
.bar{height:10px;background:#eee4d6;border-radius:5px;overflow:hidden;margin:6px 0 20px}
.bar i{display:block;height:100%;background:#8a5a44}
.over{color:#b3261e;font-weight:600}
.wrap{overflow-x:auto}
table{border-collapse:collapse;width:100%;background:#fff;font-size:.9rem}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid #eee4d6;white-space:nowrap;vertical-align:top}
td.msg{white-space:normal;min-width:220px}
td.num{text-align:right;font-variant-numeric:tabular-nums}
.muted{color:#9a8f84}
.full{color:#b3261e;font-weight:600}
.hiddenmsg{color:#9a8f84;text-decoration:line-through}
a.btn,button.btn{display:inline-block;margin:0 8px 12px 0;padding:8px 14px;background:#8a5a44;color:#fff;border:0;border-radius:8px;text-decoration:none;font:inherit;cursor:pointer}
form.inline{display:inline;margin:0}
form.inline button,.small{font:inherit;font-size:.8rem;padding:3px 9px;border:1px solid #c9b9a6;background:#fff;border-radius:6px;cursor:pointer;color:#2b2420;text-decoration:none}
form.inline input[type=number]{width:60px;font:inherit;font-size:.85rem;padding:2px 4px}
textarea{width:100%;max-width:640px;min-height:120px;font:inherit;padding:8px;border:1px solid #c9b9a6;border-radius:8px}
.note{font-size:.85rem;color:#7a6e63;margin:6px 0 10px}
.flash{padding:10px 14px;border-radius:8px;background:#eaf5ec;border:1px solid #9cc9a6;margin-bottom:14px}
.flash.err{background:#fdecea;border-color:#e6a39d}
code{background:#f1ebe2;padding:1px 5px;border-radius:4px}
"""


def admin_page(flash=""):
    with db() as conn:
        s = dict(conn.execute("SELECT * FROM headcount").fetchone())
        invites = conn.execute("SELECT * FROM invite_status ORDER BY side, label").fetchall()
        rows = conn.execute("""SELECT r.*, i.label AS invite_label FROM rsvp r
                               LEFT JOIN invites i ON i.code = r.invite_code ORDER BY r.updated_at DESC""").fetchall()
    allocated = sum(i["max_pax"] for i in invites)
    pct = min(100, round(s["total_pax"] * 100 / CAPACITY)) if CAPACITY else 0
    left = CAPACITY - s["total_pax"]
    left_txt = f'<span class="over">{-left} pax OVER capacity</span>' if left < 0 else f"{left} seats left"
    e = html.escape

    def wish_cell(r):
        if not r["message"]:
            return "<td class=msg></td><td></td>"
        if not r["show_message"]:
            return f"<td class=msg>{e(r['message'])}</td><td class=muted>private</td>"
        hide = 0 if r["message_hidden"] else 1
        cls = " hiddenmsg" if r["message_hidden"] else ""
        return (f"<td class='msg{cls}'>{e(r['message'])}</td><td><form class=inline method=post action=admin-wish>"
                f"<input type=hidden name=id value={r['id']}><input type=hidden name=hide value={hide}>"
                f"<button>{'Show' if r['message_hidden'] else 'Hide'}</button></form></td>")

    inv_rows = "".join(
        f"<tr data-code='{e(i['code'])}' data-label='{e(i['label'])}' data-pax='{i['max_pax']}'>"
        f"<td>{e(i['label'])}</td><td>{e(SIDES.get(i['side'] or '', '—'))}</td>"
        f"<td class=num>{i['used_pax']} / {i['max_pax']}</td>"
        f"<td class={'full' if i['seats_left'] <= 0 else 'num'}>{'FULL' if i['seats_left'] <= 0 else i['seats_left']}</td>"
        f"<td class=num>{i['rsvps']}</td><td><code>{e(i['code'])}</code></td>"
        f"<td><button class=small data-copy>Copy link</button> <a class=small data-wa target=_blank rel=noopener>WhatsApp</a></td>"
        f"<td><form class=inline method=post action=admin-invite><input type=hidden name=action value=seats>"
        f"<input type=hidden name=code value='{e(i['code'])}'><input type=number name=max_pax min=1 max={MAX_PARTY} value={i['max_pax']}>"
        f"<button>Save</button></form>"
        + (f" <form class=inline method=post action=admin-invite onsubmit=\"return confirm('Delete this invitation?')\">"
           f"<input type=hidden name=action value=delete><input type=hidden name=code value='{e(i['code'])}'><button>Delete</button></form>"
           if i["rsvps"] == 0 else "")
        + "</td></tr>"
        for i in invites
    )
    trs = "".join(
        f"<tr><td>{e(r['name'])}</td><td>{e(r['phone'])}</td><td>{e(r['invite_label'] or '—')}</td><td>{e(SIDES[r['side']])}</td>"
        f"<td>{'Yes' if r['attending'] else 'No'}</td><td class=num>{r['pax']}</td>"
        f"{wish_cell(r)}<td>{e(r['updated_at'])}</td></tr>"
        for r in rows
    )
    flash_html = ""
    if flash:
        ok, _, text = flash.partition(":")
        flash_html = f"<div class='flash{'' if ok == 'ok' else ' err'}'>{e(text)}</div>"
    return f"""<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>RSVP Admin</title>
<style>{ADMIN_CSS}</style></head><body>
<h1>RSVP dashboard</h1>
{flash_html}
<div class=tiles>
  <div class="tile main"><b>{s['total_pax']}</b><span>total pax attending</span></div>
  <div class=tile><b>{s['groom_pax']}</b><span>pax · groom's side</span></div>
  <div class=tile><b>{s['bride_pax']}</b><span>pax · bride's side</span></div>
  <div class=tile><b>{s['both_pax']}</b><span>pax · both sides</span></div>
  <div class="tile{' warn' if allocated > CAPACITY else ''}"><b>{allocated}</b><span>seats handed out in {len(invites)} invitations (capacity {CAPACITY})</span></div>
  <div class=tile><b>{s['yes_rsvps']} / {s['no_rsvps']}</b><span>RSVPs yes / no</span></div>
</div>
<div>{s['total_pax']} / {CAPACITY} pax · {left_txt}</div>
<div class=bar><i style="width:{pct}%"></i></div>

<h2>Invitations</h2>
<form method=post action=admin-invite>
  <input type=hidden name=action value=add>
  <div class=note>One family per line: <code>name, side, seats</code> &nbsp;e.g. <code>Keluarga Ahmad, groom, 2</code>. Side is groom, bride or both (optional).</div>
  <textarea name=lines placeholder="Keluarga Ahmad, groom, 4&#10;Mak Long Ani sekeluarga, bride, 6&#10;Kawan pejabat, both, 10"></textarea><br>
  <button class=btn>Create invitations</button>
  <a class=btn href="admin-invites.csv">Download all links (CSV)</a>
</form>
<div class=wrap><table id=invites>
<tr><th>Family</th><th>Side</th><th>Pax used</th><th>Seats left</th><th>RSVPs</th><th>Code</th><th>Send</th><th>Seats</th></tr>
{inv_rows}
</table></div>

<h2>RSVPs</h2>
<a class=btn href="admin.csv">Download RSVPs (CSV)</a>
<div class=wrap><table>
<tr><th>Name</th><th>Phone</th><th>Invitation</th><th>Side</th><th>Coming</th><th>Pax</th><th>Wish</th><th></th><th>Updated</th></tr>
{trs}
</table></div>
<script>
  const msg = (label, pax, link) =>
    "Assalamualaikum! Dengan segala hormatnya kami menjemput " + label + " ke Walimatulurus Siti Sarah & Rusyaidi, " +
    "Ahad 11 Julai 2027 di Pinewoods, Shah Alam. Jemputan ini untuk " + pax + " pax. Sila RSVP di sini: " + link;
  document.querySelectorAll("#invites tr[data-code]").forEach(tr => {{
    const link = new URL("./?i=" + tr.dataset.code, location.href).href;
    tr.querySelector("[data-wa]").href = "https://wa.me/?text=" + encodeURIComponent(msg(tr.dataset.label, tr.dataset.pax, link));
    tr.querySelector("[data-copy]").onclick = e => navigator.clipboard.writeText(link).then(() => {{ e.target.textContent = "Copied!"; }});
  }});
</script>
</body></html>"""


def admin_csv():
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["name", "phone", "invitation", "side", "attending", "pax", "message", "show_message", "message_hidden", "created_at", "updated_at"])
    with db() as conn:
        for r in conn.execute("""SELECT r.*, i.label AS invite_label FROM rsvp r
                                 LEFT JOIN invites i ON i.code = r.invite_code ORDER BY r.side, r.name"""):
            w.writerow([csv_safe(r["name"]), r["phone"], csv_safe(r["invite_label"]), r["side"], "yes" if r["attending"] else "no",
                        r["pax"], csv_safe(r["message"]), r["show_message"], r["message_hidden"], r["created_at"], r["updated_at"]])
    return buf.getvalue()


def invites_csv(base):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["family", "side", "seats", "used_pax", "seats_left", "code", "link"])
    with db() as conn:
        for i in conn.execute("SELECT * FROM invite_status ORDER BY side, label"):
            w.writerow([csv_safe(i["label"]), i["side"] or "", i["max_pax"], i["used_pax"], i["seats_left"], i["code"],
                        (PUBLIC_URL or base) + "?i=" + i["code"]])
    return buf.getvalue()


def print_count():
    # read-only, so running this as another user can't leave files the service can't write
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    s = dict(conn.execute("SELECT * FROM headcount").fetchone())
    inv = conn.execute("SELECT COUNT(*), COALESCE(SUM(max_pax), 0), COALESCE(SUM(seats_left <= 0), 0) FROM invite_status").fetchone()
    conn.close()
    print(f"Total pax attending : {s['total_pax']}  (capacity {CAPACITY}, {CAPACITY - s['total_pax']} left)")
    print(f"  Groom's side      : {s['groom_pax']}")
    print(f"  Bride's side      : {s['bride_pax']}")
    print(f"  Both              : {s['both_pax']}")
    print(f"RSVPs               : {s['yes_rsvps']} yes, {s['no_rsvps']} no, {s['total_rsvps']} total")
    print(f"Invitations         : {inv[0]} links, {inv[1]} seats handed out, {inv[2]} full")


class Handler(BaseHTTPRequestHandler):
    server_version = "rsvp"
    sys_version = ""

    def client_ip(self):
        # Trust X-Real-IP only when the request came through the local reverse proxy.
        if self.client_address[0] in ("127.0.0.1", "::1"):
            return self.headers.get("X-Real-IP", self.client_address[0])
        return self.client_address[0]

    def send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def json(self, code, obj, extra=None):
        self.send(code, json.dumps(obj), "application/json", {"Cache-Control": "no-store", **(extra or {})})

    def is_admin(self):
        if not ADMIN_KEY:
            return False
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Basic "):
            return False
        try:
            _, _, password = base64.b64decode(auth[6:]).decode().partition(":")
        except Exception:
            return False
        return hmac.compare_digest(password.encode(), ADMIN_KEY.encode())

    def require_admin(self):
        if self.is_admin():
            return True
        self.send(401, "Login required", "text/plain",
                  {"WWW-Authenticate": 'Basic realm="RSVP admin"', "Cache-Control": "no-store"})
        return False

    def same_origin(self):
        # Browsers resend Basic-auth credentials automatically, so admin POSTs must come from our own page.
        site = self.headers.get("Sec-Fetch-Site")
        if site is not None:
            return site == "same-origin"
        origin = self.headers.get("Origin")
        return origin is None or urlparse(origin).netloc == self.headers.get("Host", "")

    def read_body(self, limit=10_000):
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= limit:
            return None
        return self.rfile.read(length)

    def redirect_admin(self, flash=""):
        loc = "admin" + ("?m=" + quote(flash) if flash else "")
        self.send(303, "", extra={"Location": loc, "Cache-Control": "no-store"})

    def do_GET(self):
        url = urlparse(self.path)
        path, q = url.path, parse_qs(url.query)
        if path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                self.send(200, f.read(), extra={"Cache-Control": "no-cache"})
        elif path == "/Seruling_Bagaikan_Sakti_arranged_v3.mp3":
            audio_path = os.path.join(HERE, "Seruling_Bagaikan_Sakti_arranged_v3.mp3")
            if not os.path.isfile(audio_path):
                return self.send(404, "Audio not found", "text/plain")
            with open(audio_path, "rb") as f:
                self.send(200, f.read(), "audio/mpeg", {"Cache-Control": "public, max-age=86400"})
        elif path == "/api/config":
            self.json(200, {"max_party": MAX_PARTY, "deadline": DEADLINE, "closed": rsvp_closed(), "require_invite": REQUIRE_INVITE})
        elif path == "/api/invite":
            if rate_limited(self.client_ip(), "invite"):
                return self.json(429, {"ok": False, "error": "Too many attempts. Please try again later."})
            code = clean_code(q.get("code", [""])[0])
            with db() as conn:
                inv = invite_info(conn, code) if code else None
            if not inv:
                return self.json(404, {"ok": False, "error": "This invitation link isn't valid. Please check the link you received."})
            self.json(200, {"ok": True, "label": inv["label"], "side": inv["side"], "max_pax": inv["max_pax"],
                            "seats_left": max(0, inv["seats_left"])})
        elif path == "/api/wishes":
            self.json(200, {"wishes": wishes()})
        elif path == "/admin":
            if self.require_admin():
                self.send(200, admin_page(q.get("m", [""])[0]), extra={"Cache-Control": "no-store"})
        elif path == "/admin.csv":
            if self.require_admin():
                self.send(200, admin_csv(), "text/csv; charset=utf-8",
                          {"Content-Disposition": 'attachment; filename="rsvps.csv"', "Cache-Control": "no-store"})
        elif path == "/admin-invites.csv":
            if self.require_admin():
                base = f"https://{self.headers.get('Host', '')}/rsvp/"
                self.send(200, invites_csv(base), "text/csv; charset=utf-8",
                          {"Content-Disposition": 'attachment; filename="invitations.csv"', "Cache-Control": "no-store"})
        else:
            self.send(404, "Not found", "text/plain")

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/admin-wish":
            return self.admin_wish()
        if path == "/admin-invite":
            return self.admin_invite()
        if path != "/api/rsvp":
            return self.send(404, "Not found", "text/plain")
        if rsvp_closed():
            return self.json(403, {"ok": False, "error": "RSVPs are closed. Please contact the couple directly."})
        if rate_limited(self.client_ip(), "rsvp"):
            return self.json(429, {"ok": False, "error": "Too many attempts. Please try again later."})
        body = self.read_body()
        if body is None:
            return self.json(400, {"ok": False, "error": "Bad request."})
        try:
            data = json.loads(body)
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            return self.json(400, {"ok": False, "error": "Bad request."})
        if data.get("website"):  # honeypot field, only bots fill it
            return self.json(200, {"ok": True, "updated": False})
        clean, err = validate(data)
        if err:
            return self.json(400, {"ok": False, "error": err})
        try:
            updated = save(clean)
        except RsvpError as e:
            return self.json(409, {"ok": False, "error": str(e)})
        self.json(200, {"ok": True, "updated": updated})

    def admin_post_form(self, limit):
        if not self.require_admin():
            return None
        if not self.same_origin():
            self.send(403, "Forbidden", "text/plain")
            return None
        body = self.read_body(limit)
        return {k: v[0] for k, v in parse_qs(body.decode() if body else "").items()}

    def admin_wish(self):
        q = self.admin_post_form(1000)
        if q is None:
            return
        try:
            rid, hide = int(q["id"]), 1 if q["hide"] == "1" else 0
        except (KeyError, ValueError):
            return self.send(400, "Bad request", "text/plain")
        with db() as conn:
            conn.execute("UPDATE rsvp SET message_hidden = ? WHERE id = ?", (hide, rid))
        self.redirect_admin()

    def admin_invite(self):
        q = self.admin_post_form(200_000)
        if q is None:
            return
        action = q.get("action")
        if action == "add":
            added, errors = add_invites(q.get("lines", ""))
            flash = f"ok:Created {added} invitation(s)."
            if errors:
                flash = f"err:Created {added}. Couldn't read {len(errors)} line(s): " + "; ".join(errors[:5])
            return self.redirect_admin(flash)
        code = clean_code(q.get("code"))
        with db() as conn:
            inv = invite_info(conn, code) if code else None
            if not inv:
                return self.redirect_admin("err:Invitation not found.")
            if action == "seats":
                try:
                    seats = int(q.get("max_pax", ""))
                except ValueError:
                    seats = 0
                if not 1 <= seats <= MAX_PARTY:
                    return self.redirect_admin(f"err:Seats must be between 1 and {MAX_PARTY}.")
                if seats < inv["used_pax"]:
                    return self.redirect_admin(f"err:{inv['label']} already has {inv['used_pax']} pax RSVP'd, so seats can't go below that.")
                conn.execute("UPDATE invites SET max_pax = ? WHERE code = ?", (seats, code))
                return self.redirect_admin(f"ok:{inv['label']} now has {seats} seats.")
            if action == "delete":
                if inv["rsvps"]:
                    return self.redirect_admin("err:Can't delete an invitation that already has RSVPs.")
                conn.execute("DELETE FROM invites WHERE code = ?", (code,))
                return self.redirect_admin(f"ok:Deleted {inv['label']}.")
        self.redirect_admin("err:Unknown action.")

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.client_ip(), fmt % args))


if __name__ == "__main__":
    if sys.argv[1:] == ["count"]:
        print_count()
        sys.exit(0)
    if not ADMIN_KEY:
        print("WARNING: RSVP_ADMIN_KEY not set, so /admin is disabled.", file=sys.stderr)
    init_db()
    print(f"RSVP server on http://{HOST}:{PORT}  db={DB_PATH}  invite-only={REQUIRE_INVITE}", file=sys.stderr)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
