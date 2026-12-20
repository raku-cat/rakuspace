import base64
import ipaddress
import json
import logging
import socket
import ssl
import sqlite3
import secrets
import string
import threading
import time
import urllib.request
from datetime import datetime, timezone
from functools import wraps
from flask import Flask, request, g, render_template, redirect, url_for, jsonify, abort, Response, send_from_directory
from flask_wtf import CSRFProtect
from urllib.parse import quote, urlparse

app = Flask(__name__)
app.config.from_pyfile('rakuspace.cfg')
app.secret_key = app.config['SECRET_KEY']

csrf = CSRFProtect(app)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger(__name__)

# --- Initialize config values ---
DB_PATH = app.config['DB_PATH']
OME_PROVIDER_HOST = app.config['OME_PROVIDER_HOST']
OME_PUBLISHER_HOST = app.config['OME_PUBLISHER_HOST']
OME_PUBLISHER_PORT = app.config['OME_PUBLISHER_PORT']
OME_APP_NAME = app.config['OME_APP_NAME']
# Optional separate LL-HLS endpoint for the /lite player; falls back to the
# WebRTC publisher host/port when unset (OME serves LL-HLS on the same TLS
# port by default).
OME_LLHLS_HOST = app.config.get('OME_LLHLS_HOST') or OME_PUBLISHER_HOST
OME_LLHLS_PORT = app.config.get('OME_LLHLS_PORT') or OME_PUBLISHER_PORT
# Optional SRT playback for external media players. The player page's copy
# button only shows when OME_SRT_PORT is set. SRT has no URL path, so OME
# picks the stream from a streamid of '<vhost>/<app>/<stream>[/<playlist>]';
# the vhost and playlist names live in OME's Server.xml, hence the template.
OME_SRT_HOST = app.config.get('OME_SRT_HOST') or OME_PUBLISHER_HOST
OME_SRT_PORT = app.config.get('OME_SRT_PORT', '')
OME_SRT_STREAMID = app.config.get('OME_SRT_STREAMID') or 'default/{app}/{stream}'
# Base WHIP (WebRTC-HTTP Ingestion Protocol) URL for browser-based publishing
# via /go_live, e.g. 'https://park.raku.party:3334/rakuspace'. The route
# appends '/<userid>_<streamkey>'. Its host is authorized through the same
# /auth/ome webhook as RTMP (see WEBHOOK_TRUSTED_HOSTS below), independently
# of RTMP_ALT_HOSTS. Leave blank to hide the Go Live page's publish controls.
OME_WHIP_URL = app.config.get('OME_WHIP_URL', '')
OME_RTMP_PROVIDER_PORT = app.config['OME_RTMP_PROVIDER_PORT']
RTMP_HOST = f"rtmp://{OME_PROVIDER_HOST}:{OME_RTMP_PROVIDER_PORT}/{OME_APP_NAME}"
RTMP_ALT_HOSTS = app.config['RTMP_ALT_HOSTS']
RTMP_URLS = [RTMP_HOST] + [
    f"rtmp://{host}:{OME_RTMP_PROVIDER_PORT}/{OME_APP_NAME}"
    for host in sorted(RTMP_ALT_HOSTS)
    if host != OME_PROVIDER_HOST
]

# Hostnames the /auth/ome webhook accepts on incoming publish attempts: every
# host actually used to ingest a stream (RTMP provider + alts, plus WHIP if
# configured), not just RTMP_ALT_HOSTS. Keeps RTMP_ALT_HOSTS meaning what its
# name says -- alternate *RTMP* hosts shown to users as publish options --
# instead of overloading it as a catch-all trust list for unrelated protocols.
WEBHOOK_TRUSTED_HOSTS = {OME_PROVIDER_HOST, *RTMP_ALT_HOSTS}
if OME_WHIP_URL:
    whip_host = urlparse(OME_WHIP_URL).hostname
    if whip_host:
        WEBHOOK_TRUSTED_HOSTS.add(whip_host)

# --- Go-live notification config ---
NOTIFY_VALIDATE_URLS = str(app.config.get('NOTIFY_VALIDATE_URLS', 'True')).lower() == 'true'
NOTIFY_URL_WHITELIST_ENABLED = str(app.config.get('NOTIFY_URL_WHITELIST_ENABLED', 'False')).lower() == 'true'
NOTIFY_URL_WHITELIST = app.config.get('NOTIFY_URL_WHITELIST', [])
NOTIFY_SETTLE_SECONDS = int(app.config.get('NOTIFY_SETTLE_SECONDS', 15))
NOTIFY_OFFLINE_GRACE_SECONDS = int(app.config.get('NOTIFY_OFFLINE_GRACE_SECONDS', 120))
NOTIFY_TICK_SECONDS = int(app.config.get('NOTIFY_TICK_SECONDS', 5))
NOTIFY_TIMEOUT_SECONDS = int(app.config.get('NOTIFY_TIMEOUT_SECONDS', 3))
SITE_PUBLIC_URL = app.config.get('SITE_PUBLIC_URL', '')

# --- DB helpers ---
def get_db():
    db = getattr(g, "_db", None)
    if db is None:
        db = g._db = sqlite3.connect(DB_PATH)
        db.row_factory = sqlite3.Row
    return db


@app.teardown_appcontext
def close_db(exc):
    if "_db" in g:
        g._db.close()


def ensure_schema():
    """Idempotently add notification columns to an existing users.db so older
    deployments don't need to manually migrate. setup_db.py already creates
    these columns for fresh databases."""
    notify_columns = {
        "notify_url": "TEXT",
        "notify_builtin": "INTEGER NOT NULL DEFAULT 0",
        "notify_on_live": "INTEGER NOT NULL DEFAULT 1",
        "notify_on_offline": "INTEGER NOT NULL DEFAULT 0",
        "notify_config": "TEXT",
        "offline_image_url": "TEXT",
    }
    db = sqlite3.connect(DB_PATH)
    try:
        existing = {row[1] for row in db.execute("PRAGMA table_info(users)")}
        for column, ddl_type in notify_columns.items():
            if column not in existing:
                db.execute(f"ALTER TABLE users ADD COLUMN {column} {ddl_type}")
        db.commit()
        lowercase_usernames(db)
    finally:
        db.close()


def normalize_username(name):
    """Usernames are case insensitive, so every name coming in (auth headers,
    URLs, form input) is lowercased before it touches the DB or in-memory
    state. OME's stream path is the stored username, so it's lowercase too."""
    return name.lower()


def lowercase_usernames(db):
    """Usernames are always lowercase (see normalize_username), so lowercase
    any stored before that was enforced. A row whose lowercase form is
    already taken is left alone and logged for a manual merge; it's
    unreachable until then."""
    rows = db.execute("SELECT userid, username FROM users").fetchall()
    for userid, username in rows:
        lowered = normalize_username(username)
        if lowered == username:
            continue
        try:
            db.execute("UPDATE users SET username=? WHERE userid=?", (lowered, userid))
            db.commit()
            log.info("lowercased username %r to %r", username, lowered)
        except sqlite3.IntegrityError:
            db.rollback()
            log.warning(
                "can't lowercase username %r (userid %s): %r already exists, merge them by hand",
                username, userid, lowered,
            )


ensure_schema()


# --- User / key management ---
def get_or_create_userkey(username, regen=False):
    """Returns (userid, streamkey, row), where row is the full existing users
    row (or None for a newly-created user) -- callers that need the other
    columns can read them off `row` instead of issuing a second SELECT."""
    db = get_db()
    with db:  # automatically commits after insert
        cur = db.cursor()
        cur.execute(
            "SELECT userid, streamkey, stream_title, notify_url, notify_builtin, notify_on_live, "
            "notify_on_offline, offline_image_url FROM users WHERE username=?",
            (username,),
        )
        row = cur.fetchone()

        if row and not regen:
            userid, streamkey = row["userid"], row["streamkey"]
        else:
            streamkey = generate_stream_key()
            if not row:
                cur.execute("INSERT INTO users (username, streamkey) VALUES (?, ?)", (username, streamkey))
                userid = cur.lastrowid
                row = None
            else:
                cur.execute("UPDATE users SET streamkey=? WHERE username=?", (streamkey, username))
                userid = row["userid"]

    return userid, streamkey, row

def generate_stream_key(length=30):
    alphabet = string.ascii_letters + string.digits  # a-zA-Z0-9
    return ''.join(secrets.choice(alphabet) for _ in range(length))



def _resolve_username():
    """Same username resolution require_auth() enforces, but returns None
    instead of aborting when no identity is found -- for call sites (like the
    viewer-tracking SSE connection) where an anonymous caller is a valid case,
    not an error."""
    header_username = (
        request.headers.get("X-Forwarded-User")
        or request.headers.get("Remote-User")
    )
    if header_username:
        return normalize_username(header_username)

    # Deliberately not real auth: the password half is decoded and thrown
    # away, so *any* password authenticates as the given username. This
    # exists purely as a zero-setup way to switch users for local
    # development without standing up a real auth layer (Authelia etc)
    # in front. Never enable this in a deployment reachable by anyone
    # other than the developer running it.
    if str(app.config['BASICAUTH_ENABLED']).lower() == 'true':
        auth = request.headers.get("Authorization")
        if auth and auth.startswith("Basic "):
            try:
                userpass = base64.b64decode(auth.split(" ")[1]).decode()
                basicauth_username, _ = userpass.split(":", 1)
                return normalize_username(basicauth_username)
            except Exception:
                pass
    return None


def require_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        username = _resolve_username()
        if not username:
            abort(401)  # Unauthorized
        # Pass username to the route function as a keyword argument
        return f(username=username, *args, **kwargs)
    return decorated


# --- Go-live notifications ---
# OME's open/close events only update in-memory state here; a background
# reconciler thread is the only thing that actually sends notifications, once
# a user's state has been stable long enough: NOTIFY_SETTLE_SECONDS for going
# live, or the longer NOTIFY_OFFLINE_GRACE_SECONDS for going offline. The
# offline side gets the longer grace period so a brief drop (OME restart,
# a network blip) that recovers within that window never counts as a real
# offline -- the entry flips back to "live" before it's ever notified, so no
# offline notification fires and the reconnect isn't treated as a fresh
# stream start either. This debounces flapping connections (rapid
# reconnect/restart) into a single notification instead of spamming the
# target URL on every OME event.
_notify_lock = threading.Lock()
_notify_state = {}  # userid -> {"state": "live"|"offline", "changed_at": ts, "notified_state": ...}

_PRIVATE_NETWORKS = [
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
]


def _set_notify_state(userid, state):
    with _notify_lock:
        entry = _notify_state.get(userid)
        if entry is None or entry["state"] != state:
            _notify_state[userid] = {
                "state": state,
                "changed_at": time.monotonic(),
                "notified_state": entry["notified_state"] if entry else None,
            }


# --- Live-state push (for player pages) ---
# Same OME opening/closing events that feed _notify_state above also drive
# this, but unlike the notifier there's no settle delay: players should
# reflect OME's actual state as fast as it arrives. In-memory and
# single-process, like _notify_state -- fine as long as this app runs as one
# process, but a multi-worker deployment would need a shared store instead.
# An RLock (not a plain Lock) because _viewer_snapshot() below re-enters this
# same lock from inside a wait_for() predicate that's already holding it.
_live_lock = threading.RLock()
_live_cond = threading.Condition(_live_lock)
_live_state = {}  # username -> "live" | "offline"
# Bumped on every publish start, so SSE listeners still see a fresh "live"
# when a closing and opening land between two of their wakeups (a quick
# encoder reconnect), which a plain state comparison would miss.
_live_epoch = {}  # username -> int


def _set_live_state(username, state):
    with _live_cond:
        if state == "live":
            _live_epoch[username] = _live_epoch.get(username, 0) + 1
            _live_state[username] = state
            _live_cond.notify_all()
        elif _live_state.get(username) != state:
            _live_state[username] = state
            _live_cond.notify_all()


def _get_live_state(username):
    with _live_lock:
        return _live_state.get(username, "offline")


# --- Viewer tracking (for player pages) ---
# Piggybacks on the same per-viewer SSE connection live_events() already
# holds open: each connection registers itself here when it opens and removes
# itself in a finally block when it closes, so the count is driven by real
# connection lifecycle instead of OME's own connection counter, which
# double-counts things like LL-HLS reloads and doesn't reliably decrement --
# see https://github.com/AirenSoft/OvenMediaEngine/discussions/1505 and
# https://github.com/AirenSoft/OvenMediaEngine/issues/374. A stale last_seen
# also expires an entry on read even if the finally block never runs (e.g. a
# connection drop the WSGI server never surfaces as generator teardown), so a
# leaked entry self-heals within one TTL window instead of drifting upward
# forever the way OME's count does.
VIEWER_HEARTBEAT_SECONDS = 25
VIEWER_TTL_SECONDS = VIEWER_HEARTBEAT_SECONDS * 3
_viewers = {}  # streamname -> {conn_id: {"username": str|None, "last_seen": float}}


def _register_viewer(streamname, conn_id, username):
    with _live_cond:
        _viewers.setdefault(streamname, {})[conn_id] = {
            "username": username,
            "last_seen": time.monotonic(),
        }
        _live_cond.notify_all()


def _touch_viewer(streamname, conn_id):
    with _live_lock:
        entry = _viewers.get(streamname, {}).get(conn_id)
        if entry:
            entry["last_seen"] = time.monotonic()


def _unregister_viewer(streamname, conn_id):
    with _live_cond:
        conns = _viewers.get(streamname)
        if conns and conns.pop(conn_id, None) is not None:
            if not conns:
                del _viewers[streamname]
            _live_cond.notify_all()


def _viewer_snapshot(streamname):
    """Returns (count, sorted list of distinct logged-in usernames currently
    watching), pruning any connections that have gone stale (no heartbeat
    within VIEWER_TTL_SECONDS) as a side effect. Logged-in viewers dedup by
    username (the same person in two tabs is one viewer); anonymous
    connections can't be deduped this way and each counts on its own -- the
    same tradeoff OME's own connection count makes."""
    now = time.monotonic()
    with _live_lock:
        conns = _viewers.get(streamname, {})
        for cid in [cid for cid, e in conns.items() if now - e["last_seen"] > VIEWER_TTL_SECONDS]:
            del conns[cid]
        if not conns and streamname in _viewers:
            del _viewers[streamname]

        identities = set()
        named = set()
        for cid, e in conns.items():
            if e["username"]:
                identities.add(e["username"])
                named.add(e["username"])
            else:
                identities.add(cid)
        return len(identities), sorted(named)


def _validate_notify_url(url):
    """Returns None if the URL is acceptable, or an error string otherwise.
    Best-effort SSRF guard: hostname allow/deny checks don't stop DNS
    rebinding, but this is a small self-hosted app, not a general-purpose
    URL fetcher, so this is judged sufficient for the scope."""
    if not url:
        return None  # empty is fine, it just means notifications are off

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "URL must be a valid http:// or https:// URL."

    hostname = parsed.hostname

    if NOTIFY_VALIDATE_URLS:
        if hostname == "localhost":
            return "URL may not target localhost."
        try:
            ip = ipaddress.ip_address(hostname)
        except ValueError:
            ip = None
        if ip is not None and any(ip in net for net in _PRIVATE_NETWORKS):
            return "URL may not target a private or loopback address."

    if NOTIFY_URL_WHITELIST_ENABLED and hostname not in NOTIFY_URL_WHITELIST:
        return f"URL host '{hostname}' is not in the configured whitelist."

    return None


def _default_notify_config():
    return {
        "discord": {
            "enabled": False,
            "webhook_url": "",
            "online": {"content": "", "title": "{username} is live!", "description": "{title}", "color": "#57F287"},
            "offline": {"content": "", "title": "{username} is offline", "description": "", "color": "#808080"},
        },
        "irc": {
            "enabled": False,
            "server": "", "port": 6697, "tls": True,
            "server_password": "", "sasl_user": "", "sasl_password": "",
            "nick": "", "channel": "",
            "online": {"body": "{username} is now live: {title} {url}"},
            "offline": {"body": "{username} has gone offline"},
        },
    }


def _load_notify_config(raw):
    """Parses the notify_config JSON column, deep-merged over the defaults so
    missing keys (new fields, older saved configs) always resolve."""
    cfg = _default_notify_config()
    if not raw:
        return cfg
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return cfg
    for channel in ("discord", "irc"):
        channel_cfg = parsed.get(channel)
        if not isinstance(channel_cfg, dict):
            continue
        for key, value in channel_cfg.items():
            if key in ("online", "offline") and isinstance(value, dict):
                cfg[channel][key].update(value)
            else:
                cfg[channel][key] = value
    return cfg


def _parse_notify_config(form):
    """Builds a notify_config dict from a submitted form. Shared by the save
    route and the test-send route so parsing only lives in one place."""
    def discord_block(prefix):
        return {
            "content": (form.get(f"discord_{prefix}_content") or "").strip(),
            "title": (form.get(f"discord_{prefix}_title") or "").strip(),
            "description": (form.get(f"discord_{prefix}_description") or "").strip(),
            "color": (form.get(f"discord_{prefix}_color") or "").strip(),
        }

    def irc_block(prefix):
        return {"body": (form.get(f"irc_{prefix}_body") or "").strip()}

    try:
        irc_port = int(form.get("irc_port") or 6697)
    except ValueError:
        irc_port = 6697

    return {
        "discord": {
            "enabled": form.get("discord_enabled") == "on",
            "webhook_url": (form.get("discord_webhook_url") or "").strip(),
            "online": discord_block("online"),
            "offline": discord_block("offline"),
        },
        "irc": {
            "enabled": form.get("irc_enabled") == "on",
            "server": (form.get("irc_server") or "").strip(),
            "port": irc_port,
            "tls": form.get("irc_tls") == "on",
            "server_password": form.get("irc_server_password") or "",
            "sasl_user": (form.get("irc_sasl_user") or "").strip(),
            "sasl_password": form.get("irc_sasl_password") or "",
            "nick": (form.get("irc_nick") or "").strip(),
            "channel": (form.get("irc_channel") or "").strip(),
            "online": irc_block("online"),
            "offline": irc_block("offline"),
        },
    }


def _notify_context(username, stream_title):
    stream_link = f"{SITE_PUBLIC_URL}/live/{username}" if SITE_PUBLIC_URL else f"/live/{username}"
    return {"username": username, "title": stream_title or "", "url": stream_link}


def _render_vars(text, ctx):
    if not text:
        return text
    for key, value in ctx.items():
        text = text.replace("{" + key + "}", value or "")
    return text


def _irc_host_blocked(hostname):
    """Same best-effort SSRF guard as _validate_notify_url, applied to the
    IRC server field (which isn't a URL, so it doesn't go through that
    function)."""
    if not hostname:
        return True
    if hostname == "localhost":
        return True
    if NOTIFY_VALIDATE_URLS:
        try:
            ip = ipaddress.ip_address(hostname)
        except ValueError:
            ip = None
        if ip is not None and any(ip in net for net in _PRIVATE_NETWORKS):
            return True
    return False


def _send_discord(discord_cfg, ctx, state):
    webhook_url = discord_cfg.get("webhook_url")
    if not webhook_url:
        return
    error = _validate_notify_url(webhook_url)
    if error:
        log.warning("skipping discord notify for %s: %s", ctx.get("username"), error)
        return

    block = discord_cfg.get("online" if state == "live" else "offline") or {}
    content = _render_vars(block.get("content", ""), ctx)
    title = _render_vars(block.get("title", ""), ctx)
    description = _render_vars(block.get("description", ""), ctx)

    color_hex = (block.get("color") or "").lstrip("#")
    try:
        color = int(color_hex, 16) if color_hex else None
    except ValueError:
        color = None

    embed = {}
    if title:
        embed["title"] = title
    if description:
        embed["description"] = description
    if color is not None:
        embed["color"] = color

    payload = {}
    if content:
        payload["content"] = content
    if embed:
        payload["embeds"] = [embed]
    if not payload:
        return  # nothing configured for this event, silently do nothing

    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        webhook_url, data=data,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "RakuSpace (https://raku.party, 1.0)",
        },
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=NOTIFY_TIMEOUT_SECONDS)
    except Exception as exc:
        log.warning("discord notification to %s failed: %s", webhook_url, exc)


def _send_irc(irc_cfg, ctx, state):
    server = irc_cfg.get("server")
    channel = irc_cfg.get("channel")
    if not server or not channel:
        return
    if _irc_host_blocked(server):
        log.warning("skipping irc notify: host '%s' is not allowed", server)
        return

    block = irc_cfg.get("online" if state == "live" else "offline") or {}
    body = _render_vars(block.get("body", ""), ctx)
    if not body:
        log.warning("skipping irc notify for %s: no message body configured for '%s' event", channel, state)
        return

    port = irc_cfg.get("port") or (6697 if irc_cfg.get("tls") else 6667)
    nick = irc_cfg.get("nick") or irc_cfg.get("sasl_user") or "rakuspace"
    sasl_user = irc_cfg.get("sasl_user")
    sasl_password = irc_cfg.get("sasl_password")
    server_password = irc_cfg.get("server_password")
    use_sasl = bool(sasl_user and sasl_password)

    # Numeric replies indicating something went wrong with registration/join/send.
    # https://www.alien.net.au/irc/irc2numerics.html
    _ERROR_NUMERICS = {
        "401", "403", "404", "405", "406", "407", "421", "432", "433", "436",
        "437", "442", "451", "461", "464", "465", "471", "473", "474", "475",
        "476", "477", "478", "482", "902", "904", "905", "906", "907",
    }

    log.info("irc notify: connecting to %s:%s (tls=%s, sasl=%s, channel=%s, state=%s)",
              server, port, irc_cfg.get("tls"), use_sasl, channel, state)

    sock = None
    try:
        sock = socket.create_connection((server, port), timeout=NOTIFY_TIMEOUT_SECONDS)
        if irc_cfg.get("tls"):
            ssl_ctx = ssl.create_default_context()
            sock = ssl_ctx.wrap_socket(sock, server_hostname=server)
        sock.settimeout(NOTIFY_TIMEOUT_SECONDS)
        conn = sock.makefile("rwb", buffering=0)
        log.info("irc notify: connected to %s:%s", server, port)

        def send_line(line):
            if line.startswith("PASS ") or line.startswith("AUTHENTICATE "):
                log.debug("irc notify -> %s <redacted>", line.split(" ", 1)[0])
            else:
                log.debug("irc notify -> %s", line)
            conn.write((line + "\r\n").encode("utf-8", errors="replace"))

        def read_until(predicate, max_lines=200):
            # Reads lines (answering PINGs along the way) until predicate(line)
            # is true, the connection ends, or max_lines is hit -- whichever
            # comes first. Best-effort; never blocks past the socket timeout.
            # Logs any numeric error replies seen along the way so failures
            # (bad nick/password/channel/etc) are visible instead of silent.
            for _ in range(max_lines):
                raw_line = conn.readline()
                if not raw_line:
                    log.warning("irc notify: connection to %s closed by server while waiting for a response", server)
                    return None
                text = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                log.debug("irc notify <- %s", text)
                if text.startswith("PING"):
                    send_line("PONG" + text[4:])
                    continue
                parts = text.split()
                if len(parts) > 1 and parts[1] in _ERROR_NUMERICS:
                    log.warning("irc notify: server %s replied with error: %s", server, text)
                if predicate(text):
                    return text
            log.warning("irc notify: gave up waiting for a response from %s after %d lines", server, max_lines)
            return None

        if server_password:
            send_line(f"PASS {server_password}")
        if use_sasl:
            send_line("CAP REQ :sasl")
        send_line(f"NICK {nick}")
        send_line(f"USER {nick} 0 * :{nick}")

        if use_sasl:
            read_until(lambda l: " CAP " in l and "ACK" in l)
            send_line("AUTHENTICATE PLAIN")
            read_until(lambda l: l.startswith("AUTHENTICATE"))
            token = base64.b64encode(f"\0{sasl_user}\0{sasl_password}".encode("utf-8")).decode("ascii")
            send_line(f"AUTHENTICATE {token}")
            sasl_result = read_until(lambda l: " 903 " in l or " 904 " in l or " 905 " in l)
            if sasl_result and " 903 " not in sasl_result:
                log.warning("irc notify: SASL authentication to %s failed: %s", server, sasl_result)
            send_line("CAP END")

        # Wait for registration (numeric 001, RPL_WELCOME) before doing anything else.
        welcome = read_until(lambda l: " 001 " in l)
        if not welcome:
            log.warning("irc notify: never received RPL_WELCOME (001) from %s; proceeding anyway", server)
        else:
            log.info("irc notify: registered with %s as %s", server, nick)

        # Mark ourselves as a bot. Some servers reject this mode change (unknown
        # mode, not permitted, etc) -- that's fine, we still proceed and connect
        # normally either way.
        send_line(f"MODE {nick} +B")

        send_line(f"JOIN {channel}")
        join_result = read_until(lambda l: "JOIN" in l and channel in l)
        if not join_result:
            log.warning("irc notify: no confirmation that %s joined %s; message may not be delivered", nick, channel)
        else:
            log.info("irc notify: joined %s", channel)

        send_line(f"PRIVMSG {channel} :{body}")
        send_line("QUIT :bye")
        log.info("irc notify: sent message to %s on %s", channel, server)
    except Exception:
        log.exception("irc notification to %s failed", server)
    finally:
        try:
            if sock:
                sock.close()
        except Exception:
            pass


def _send_builtin(username, stream_title, notify_config, state):
    cfg = _load_notify_config(notify_config)
    ctx = _notify_context(username, stream_title)
    if cfg.get("discord", {}).get("enabled"):
        _send_discord(cfg["discord"], ctx, state)
    if cfg.get("irc", {}).get("enabled"):
        _send_irc(cfg["irc"], ctx, state)


def _send_notification(notify_url, username, stream_title, state):
    if _validate_notify_url(notify_url):
        # Re-validate defensively in case config tightened after the URL was saved.
        log.warning("skipping notify for %s: URL failed validation", username)
        return

    stream_link = f"{SITE_PUBLIC_URL}/live/{username}" if SITE_PUBLIC_URL else None
    payload = json.dumps({
        "event": state,
        "username": username,
        "stream_title": stream_title,
        "url": stream_link,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }).encode("utf-8")

    req = urllib.request.Request(
        notify_url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=NOTIFY_TIMEOUT_SECONDS)
    except Exception as exc:
        log.warning("go-live notification to %s failed: %s", notify_url, exc)


def _notify_reconciler():
    while True:
        time.sleep(NOTIFY_TICK_SECONDS)
        now = time.monotonic()
        due = []
        with _notify_lock:
            for userid, entry in _notify_state.items():
                if entry["state"] == entry["notified_state"]:
                    continue
                settle = NOTIFY_OFFLINE_GRACE_SECONDS if entry["state"] == "offline" else NOTIFY_SETTLE_SECONDS
                if now - entry["changed_at"] < settle:
                    continue
                due.append((userid, entry["state"]))
                entry["notified_state"] = entry["state"]

        if not due:
            continue

        db = sqlite3.connect(DB_PATH)
        db.row_factory = sqlite3.Row
        try:
            for userid, state in due:
                cur = db.execute(
                    "SELECT username, stream_title, notify_url, notify_builtin, notify_config, "
                    "notify_on_live, notify_on_offline FROM users WHERE userid=?",
                    (userid,),
                )
                row = cur.fetchone()
                if not row:
                    continue

                wants_event = row["notify_on_live"] if state == "live" else row["notify_on_offline"]
                if not wants_event:
                    continue

                if row["notify_builtin"]:
                    _send_builtin(row["username"], row["stream_title"], row["notify_config"], state)
                elif row["notify_url"]:
                    _send_notification(row["notify_url"], row["username"], row["stream_title"], state)
        finally:
            db.close()


threading.Thread(target=_notify_reconciler, daemon=True).start()


# --- Routes ---
@app.route("/sw.js")
def service_worker():
    # Served from the root, not /static/sw.js, so its default scope covers
    # the whole site (a script's scope defaults to its own directory) and it
    # can actually control /, /go_live, etc.
    return send_from_directory(app.static_folder, "sw.js")

@app.route("/")
def index():
    return render_template("index.html", lite_prefix="")

@app.route("/lite")
@app.route("/lite/")
def index_lite():
    return render_template("index.html", lite_prefix="/lite")

def _render_multistream(lite_prefix):
    # ?advanced=1 keeps the old free form split layout around.
    template = "multistream_advanced.html" if request.args.get("advanced") == "1" else "multistream.html"
    return render_template(template, lite_prefix=lite_prefix)

@app.route("/multistream")
def multistream():
    return _render_multistream("")

@app.route("/lite/multistream")
def multistream_lite():
    return _render_multistream("/lite")

@app.route("/go_live")
@require_auth
def go_live(username):
    userid, streamkey, _ = get_or_create_userkey(username)
    # OME only recognizes a publish URL as WHIP ingest (as opposed to its
    # self-defined WebRTC signalling protocol) when ?direction=whip is
    # present -- see https://docs.ovenmediaengine.com/live-source/webrtc.
    # Without it OME 404s the request entirely (never reaching the
    # AdmissionWebhook), which also means it never sets CORS headers on the
    # response (a known OME limitation), so the browser reports it as a
    # blocked CORS request rather than a 404.
    whip_url = f"{OME_WHIP_URL.rstrip('/')}/{userid}_{streamkey}?direction=whip" if OME_WHIP_URL else None
    return render_template(
        "golive.html",
        username=username,
        whip_url=whip_url,
    )

@app.route("/api/check/<streamname>")
def check_stream(streamname):
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT stream_title FROM users WHERE username=?", (normalize_username(streamname),))
    row = cur.fetchone()
    title = row["stream_title"] if row is not None else None
    return jsonify({"known": row is not None, "title": title})


def _viewers_event(count, named, viewer_username):
    # The named list is only ever included for connections whose own viewer
    # is logged in -- an anonymous caller gets the count but never learns who
    # else is watching, per the visibility the /live page's menu is meant to
    # offer ("any logged-in viewer" can see who else is around, anonymous
    # viewers just see the number).
    payload = {"count": count}
    if viewer_username:
        payload["viewers"] = named
    return f"event: viewers\ndata: {json.dumps(payload)}\n\n"


@app.route("/api/live/<streamname>/events")
def live_events(streamname):
    """Server-Sent Events stream of a user's live/offline state, fed by the
    same OME opening/closing webhook events _set_live_state() records. Lets
    player pages react the instant OME reports a stream start/stop instead of
    polling or blindly retrying a dead connection on a timer.

    Doubles as the viewer-count tracker: opening this connection registers a
    viewer (see _register_viewer's docstring above for why), and a "viewers"
    event is pushed alongside "state" whenever the count or named list
    changes."""
    streamname = normalize_username(streamname)
    conn_id = secrets.token_hex(8)
    viewer_username = _resolve_username()

    def gen():
        _register_viewer(streamname, conn_id, viewer_username)
        try:
            with _live_lock:
                last_live = _live_state.get(streamname, "offline")
                last_epoch = _live_epoch.get(streamname, 0)
            last_count, last_named = _viewer_snapshot(streamname)
            yield f"event: state\ndata: {last_live}\n\n"
            yield _viewers_event(last_count, last_named, viewer_username)
            while True:
                with _live_cond:
                    _live_cond.wait_for(
                        lambda: (
                            _live_state.get(streamname, "offline") != last_live
                            or _live_epoch.get(streamname, 0) != last_epoch
                            or _viewer_snapshot(streamname) != (last_count, last_named)
                        ),
                        timeout=VIEWER_HEARTBEAT_SECONDS,
                    )
                    current_live = _live_state.get(streamname, "offline")
                    current_epoch = _live_epoch.get(streamname, 0)
                _touch_viewer(streamname, conn_id)
                current_count, current_named = _viewer_snapshot(streamname)

                changed = False
                if current_live != last_live or current_epoch != last_epoch:
                    last_live, last_epoch = current_live, current_epoch
                    yield f"event: state\ndata: {last_live}\n\n"
                    changed = True
                if current_count != last_count or current_named != last_named:
                    last_count, last_named = current_count, current_named
                    yield _viewers_event(last_count, last_named, viewer_username)
                    changed = True
                if not changed:
                    yield ": heartbeat\n\n"  # keep intermediary proxies from timing out the connection
        finally:
            _unregister_viewer(streamname, conn_id)

    return Response(
        gen(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _redirect_to_lowercase(streamname, prefix):
    """Redirects /live/<name> to its lowercase form, so the URL, the player's
    OME stream path and anything saved from the page all use one spelling."""
    lowered = normalize_username(streamname)
    if lowered == streamname:
        return None
    target = f"{prefix}/live/{quote(lowered, safe='')}"
    if request.query_string:
        target += "?" + request.query_string.decode()
    return redirect(target)


def llhls_url(streamname):
    return f"https://{OME_LLHLS_HOST}:{OME_LLHLS_PORT}/{OME_APP_NAME}/{streamname}/llhls.m3u8"


def srt_url(streamname):
    """Direct SRT playback URI, or None when SRT isn't configured."""
    if not OME_SRT_PORT:
        return None
    streamid = OME_SRT_STREAMID.format(app=OME_APP_NAME, stream=streamname)
    return f"srt://{OME_SRT_HOST}:{OME_SRT_PORT}?streamid={streamid}"


@app.route("/live/<streamname>.m3u8")
def play_stream_hls(streamname):
    # Short, typeable media player URL; OME's own LL-HLS path is long.
    return redirect(llhls_url(quote(normalize_username(streamname), safe='')))


@app.route("/live/<streamname>")
def play_stream(streamname):
    resp = _redirect_to_lowercase(streamname, "")
    if resp:
        return resp
    db = get_db()
    with db:
        cur = db.cursor()
        cur.execute("SELECT stream_title, offline_image_url FROM users WHERE username=?", (streamname,))
        row = cur.fetchone()
        streamtitle = row["stream_title"] if row else None
        offline_image_url = row["offline_image_url"] if row else None

        return render_template(
            "player.html",
            streamname=streamname,
            streamtitle=streamtitle,
            offline_image_url=offline_image_url,
            hls_url=llhls_url(streamname),
            srt_url=srt_url(streamname),
            OME_PUBLISHER_HOST=OME_PUBLISHER_HOST,
            OME_PUBLISHER_PORT=OME_PUBLISHER_PORT,
            OME_APP_NAME=OME_APP_NAME
        )


@app.route("/lite/live/<streamname>")
def play_stream_lite(streamname):
    resp = _redirect_to_lowercase(streamname, "/lite")
    if resp:
        return resp
    db = get_db()
    with db:
        cur = db.cursor()
        cur.execute("SELECT stream_title, offline_image_url FROM users WHERE username=?", (streamname,))
        row = cur.fetchone()
        streamtitle = row["stream_title"] if row else None
        offline_image_url = row["offline_image_url"] if row else None

        return render_template(
            "player_lite.html",
            streamname=streamname,
            streamtitle=streamtitle,
            offline_image_url=offline_image_url,
            OME_LLHLS_HOST=OME_LLHLS_HOST,
            OME_LLHLS_PORT=OME_LLHLS_PORT,
            OME_APP_NAME=OME_APP_NAME
        )


@app.route("/lite/<path:subpath>")
def lite_passthrough(subpath):
    # Anything under /lite/ that isn't explicitly overridden above (settings,
    # go_live, etc.) resolves to the canonical, non-lite page.
    return redirect("/" + subpath)


@app.route("/stream_info", methods=["GET", "POST"])
@app.route("/stream_info/<path:subpath>", methods=["GET", "POST"])
def legacy_stream_info(subpath=""):
    # Old home of the settings pages, kept so bookmarks and history still work.
    # 308 keeps the method, so a stale form posting here still lands.
    target = "/settings" + ("/" + subpath if subpath else "")
    if request.query_string:
        target += "?" + request.query_string.decode()
    return redirect(target, code=308)


@app.route("/settings")
@require_auth
def stream_page(username):
    # In production this comes from Authelia/NGINX via REMOTE_USER header

    userid, streamkey, row = get_or_create_userkey(username)

    streamtitle = row["stream_title"] if row else None
    notify_url = row["notify_url"] if row else None
    notify_builtin = bool(row["notify_builtin"]) if row else False
    notify_on_live = bool(row["notify_on_live"]) if row else True
    notify_on_offline = bool(row["notify_on_offline"]) if row else False
    offline_image_url = row["offline_image_url"] if row else None

    return render_template(
        "stream.html",
        username=username,
        userid=userid,
        streamkey=streamkey,
        streamtitle=streamtitle,
        rtmp_urls=RTMP_URLS,
        notify_url=notify_url,
        notify_builtin=notify_builtin,
        notify_on_live=notify_on_live,
        notify_on_offline=notify_on_offline,
        offline_image_url=offline_image_url,
        notify_error=None,
    )


@app.route("/settings/regen_key", methods=["POST"])
@require_auth
def regen_key(username):
    get_or_create_userkey(username, regen=True)
    return redirect(url_for("stream_page"))


@app.route("/settings/save_settings", methods=["POST"])
@require_auth
def save_settings(username):
    streamtitle = request.form.get("streamtitle")
    offline_image_url = (request.form.get("offline_image_url") or "").strip()
    notify_url = (request.form.get("notify_url") or "").strip()
    notify_builtin = request.form.get("notify_builtin") == "on"
    notify_on_live = request.form.get("notify_on_live") == "on"
    notify_on_offline = request.form.get("notify_on_offline") == "on"

    error = None
    if not notify_builtin:
        error = _validate_notify_url(notify_url)

    if error:
        userid, streamkey, _row = get_or_create_userkey(username)
        return render_template(
            "stream.html",
            username=username,
            userid=userid,
            streamkey=streamkey,
            streamtitle=streamtitle,
            rtmp_urls=RTMP_URLS,
            offline_image_url=offline_image_url,
            notify_url=notify_url,
            notify_builtin=notify_builtin,
            notify_on_live=notify_on_live,
            notify_on_offline=notify_on_offline,
            notify_error=error,
        ), 400

    db = get_db()
    with db:
        db.execute(
            "UPDATE users SET stream_title=?, offline_image_url=?, notify_url=?, notify_builtin=?, "
            "notify_on_live=?, notify_on_offline=? WHERE username=?",
            (
                streamtitle,
                offline_image_url or None,
                notify_url or None,
                int(notify_builtin),
                int(notify_on_live),
                int(notify_on_offline),
                username,
            ),
        )

    return redirect(url_for("stream_page"))


@app.route("/settings/notifications")
@require_auth
def notifications_page(username):
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT notify_config FROM users WHERE username=?", (username,))
    row = cur.fetchone()
    cfg = _load_notify_config(row["notify_config"] if row else None)

    return render_template(
        "notifications.html",
        username=username,
        cfg=cfg,
        notify_error=None,
        test_status=None,
    )


@app.route("/settings/notifications", methods=["POST"])
@require_auth
def set_notifications(username):
    cfg = _parse_notify_config(request.form)

    error = None
    if cfg["discord"]["enabled"]:
        error = _validate_notify_url(cfg["discord"]["webhook_url"])
        if not cfg["discord"]["webhook_url"]:
            error = "Discord webhook URL is required when Discord is enabled."
    if not error and cfg["irc"]["enabled"]:
        if not cfg["irc"]["server"] or not cfg["irc"]["channel"]:
            error = "IRC server and channel are required when IRC is enabled."
        elif _irc_host_blocked(cfg["irc"]["server"]):
            error = "IRC server may not target localhost or a private/loopback address."

    if error:
        return render_template(
            "notifications.html",
            username=username,
            cfg=cfg,
            notify_error=error,
            test_status=None,
        ), 400

    db = get_db()
    with db:
        db.execute(
            "UPDATE users SET notify_config=? WHERE username=?",
            (json.dumps(cfg), username),
        )

    return redirect(url_for("notifications_page"))


@app.route("/settings/notifications/test", methods=["POST"])
@require_auth
def test_notification(username):
    cfg = _parse_notify_config(request.form)
    channel = request.form.get("channel")

    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT stream_title FROM users WHERE username=?", (username,))
    row = cur.fetchone()
    streamtitle = row["stream_title"] if row else None
    ctx = _notify_context(username, streamtitle)

    status = None
    try:
        if channel == "discord":
            if not cfg["discord"]["webhook_url"]:
                status = "Enter a Discord webhook URL before sending a test."
            else:
                _send_discord(cfg["discord"], ctx, "live")
                status = "Discord test notification sent (check the channel)."
        elif channel == "irc":
            if not cfg["irc"]["server"] or not cfg["irc"]["channel"]:
                status = "Enter an IRC server and channel before sending a test."
            elif not cfg["irc"]["online"]["body"]:
                status = "Enter an online message before sending a test (the test uses the 'online' template)."
            else:
                _send_irc(cfg["irc"], ctx, "live")
                status = "IRC test notification sent (check the channel)."
        else:
            status = "Unknown notification channel."
    except Exception as exc:
        log.warning("test notification failed: %s", exc)
        status = "Test notification failed, check server logs."

    return render_template(
        "notifications.html",
        username=username,
        cfg=cfg,
        notify_error=None,
        test_status=status,
    )


@app.route("/auth/ome", methods=["POST"])
@csrf.exempt  # called by OME directly, not a browser -- no CSRF token to check
def verify_webhook():
    deny = jsonify({"allowed": False})
    data = request.json or {} # Fallback to empty dict if no json
    req = data.get("request", {})

    url = req.get("url", "")
    # 1. Strip rogue single and double quotes so urlparse can read the scheme
    url = url.strip("'\"")

    direction = req.get("direction")
    status = req.get("status")

    log.info("verify_webhook: direction=%s status=%s url=%s", direction, status, url)

    # Enabling the webrtc provider in AdmissionWebhooks (needed to authorize
    # WHIP publishes) also routes WebRTC *playback* connections through this
    # same webhook, arriving as direction=="outgoing" against the publisher
    # host rather than the provider host. This webhook only exists to gate
    # who's allowed to publish, not who's allowed to watch, so allow any
    # non-publish (outgoing/playback) admission request unconditionally
    # before the provider-host allowlist below, which only makes sense for
    # incoming publish attempts.
    if direction != "incoming":
        log.info("verify_webhook: allowing non-incoming (playback) request unconditionally")
        return jsonify({"allowed": True})

    parsed_uri = urlparse(url)

    # 2. Safely extract hostname, defaulting to empty string if None
    hostname = parsed_uri.hostname or ""

    if hostname not in WEBHOOK_TRUSTED_HOSTS:
        log.info(
            "verify_webhook: denying, hostname %r not in allowlist (WEBHOOK_TRUSTED_HOSTS=%r)",
            hostname, WEBHOOK_TRUSTED_HOSTS,
        )
        return deny

    # We only care about publish/open
    if direction == "incoming" and status == "opening":
        try: 
            # 4. Safely extract the stream key from paths like /live/1_key
            # Split by '/' first to drop the app name ('live'), then grab the last piece
            key_part = parsed_uri.path.strip('/').split('/')[-1] 

            userid_str, key = key_part.split("_", 1)
            userid = int(userid_str)
        except (ValueError, AttributeError, IndexError):
            return deny

        # Lookup user from key
        db = get_db()
        with db:  
            cur = db.cursor()
            cur.execute("SELECT username, streamkey FROM users WHERE userid=?", (userid,))
            row = cur.fetchone()

        if not row:
            return deny

        username, correct_key = row
        if secrets.compare_digest(correct_key, key):
            _set_notify_state(userid, "live")
            _set_live_state(username, "live")
            new_url = f"{RTMP_HOST}/{username}"
            log.info("verify_webhook: allowing publish for username=%s, rewriting to new_url=%s", username, new_url)
            return jsonify({
                "allowed": True,
                "new_url": new_url,
                "lifetime": 0,
                "reason": "authorized"
            })
        else:
            log.info("verify_webhook: denying publish for userid=%s, streamkey mismatch", userid)
            return deny

    if direction == "incoming" and status == "closing":
        # Best-effort: record the stream as offline for notification purposes.
        # Any malformed path is silently ignored -- this is not an auth decision.
        # Gated on direction == "incoming" to match the "opening" branch above --
        # without it, a viewer's outgoing playback connection closing (e.g. their
        # player reconnecting) was mistaken for the user's publish connection
        # dropping, marking the stream offline while the user was still live.
        try:
            key_part = parsed_uri.path.strip('/').split('/')[-1]
            userid_str, _key = key_part.split("_", 1)
            userid = int(userid_str)
            _set_notify_state(userid, "offline")

            db = get_db()
            cur = db.execute("SELECT username FROM users WHERE userid=?", (userid,))
            row = cur.fetchone()
            if row:
                _set_live_state(row["username"], "offline")
        except (ValueError, AttributeError, IndexError):
            pass
        return jsonify({}) # Flask prefers returning actual Response objects or dicts

    return deny # Catch-all denial for unhandled statuses

# --- Debug Server ---
SITE_HOST = app.config['SITE_HOST']
SITE_PORT = app.config['SITE_PORT']
if __name__ == '__main__':
    app.run(host=SITE_HOST, port=int(SITE_PORT), debug=True, use_reloader=True)
