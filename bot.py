import os
import sys
import logging
import time
import json
import threading
import queue
import sqlite3
from http.server import HTTPServer, BaseHTTPRequestHandler
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, List
import telebot
from telebot import types
import io
import re
import qrcode
from io import BytesIO

def _load_dotenv():
    """Hosting panel ke 'Environment Variables' page ki .env file padho (agar hai)."""
    for base in {os.path.dirname(os.path.abspath(__file__)), os.getcwd()}:
        try:
            with open(os.path.join(base, ".env"), encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k, v = k.strip(), v.strip().strip('"').strip("'")
                    if k and k not in os.environ:
                        os.environ[k] = v
        except OSError:
            pass


_load_dotenv()


# ==================== PREMIUM EMOJI ENGINE ====================
# Manager aur saare worker bots ek hi emoji map (data/emoji_map.json) padhte hain.
#   {"✅": "5368324170671202286", ...}   (normal emoji -> premium custom_emoji_id)
# * Inline button ka text is emoji se shuru ho to wo button ka premium ICON ban jata hai
#   (Bot API 9.4: icon_custom_emoji_id) - bot ke har button par apne aap lagta hai.
# * HTML message / caption me wo emoji <tg-emoji emoji-id=".."> ban jata hai.
# * Telegram reject kare (bot owner ke paas Premium nahi etc.) to normal emoji ke saath
#   resend ho jata hai, bot kabhi crash/ruk nahi hota.
_PE_BASE = os.path.dirname(os.path.abspath(__file__))
EMOJI_MAP_FILE = os.getenv("EMOJI_MAP_FILE") or os.path.join(_PE_BASE, "data", "emoji_map.json")
_FE0F = "\ufe0f"
_pe_state = {"mtime": None, "checked": 0.0, "map": {}, "keys": [], "rx": None, "block_until": 0.0}
_PE_SPLIT = re.compile(
    r"(<pre[\s>].*?</pre>|<code[\s>].*?</code>|<tg-emoji[^>]*>.*?</tg-emoji>|<[^>]*>)", re.S | re.I)


def pe_norm(ch):
    return (ch or "").replace(_FE0F, "").strip()


def pe_load(force=False):
    st = _pe_state
    now = time.time()
    if not force and now - st["checked"] < 3:
        return st["map"]
    st["checked"] = now
    try:
        mt = os.path.getmtime(EMOJI_MAP_FILE)
    except OSError:
        mt = None
    if not force and mt == st["mtime"]:
        return st["map"]
    data = {}
    if mt is not None:
        try:
            with open(EMOJI_MAP_FILE, encoding="utf-8") as f:
                raw = json.load(f)
            for k, v in (raw or {}).items():
                k = pe_norm(k)
                if k and str(v).isdigit():
                    data[k] = str(v)
        except Exception:
            data = st["map"]  # file half-written / corrupt: purana map chalne do
    st["mtime"] = mt
    st["map"] = data
    st["keys"] = sorted(data, key=len, reverse=True)
    st["rx"] = (re.compile("(" + "|".join(re.escape(k) for k in st["keys"]) + ")" + _FE0F + "?")
                if st["keys"] else None)
    return data


def pe_save(mapping):
    os.makedirs(os.path.dirname(EMOJI_MAP_FILE), exist_ok=True)
    tmp = EMOJI_MAP_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(mapping, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, EMOJI_MAP_FILE)
    pe_load(force=True)


def pe_learn(msg):
    """Admin ne premium emoji wala message bheja -> uska normal emoji map me add (jo pehle se nahi hai).
    Phir wo emoji bot ke har text / button / caption me premium dikhta hai."""
    try:
        text = getattr(msg, "text", None) or getattr(msg, "caption", None) or ""
        ents = getattr(msg, "entities", None) or getattr(msg, "caption_entities", None) or []
        if not text or not ents:
            return 0
        units = text.encode("utf-16-le")
        found = {}
        for e in ents:
            if e.type == "custom_emoji" and getattr(e, "custom_emoji_id", None):
                ch = pe_norm(units[int(e.offset) * 2:(int(e.offset) + int(e.length)) * 2].decode("utf-16-le"))
                if ch and ch not in found:
                    found[ch] = str(e.custom_emoji_id)
        if not found:
            return 0
        mp = dict(pe_load(force=True))
        new = {k: v for k, v in found.items() if k not in mp}
        if not new:
            return 0
        mp.update(new)
        pe_save(mp)
        return len(new)
    except Exception as ex:
        print("pe_learn:", ex)
        return 0


def pe_enabled():
    return time.time() >= _pe_state["block_until"]


def pe_text(text):
    """HTML text me mapped emoji ko <tg-emoji> se badlo (tags / <code> / <pre> ke andar nahi)."""
    if not isinstance(text, str) or not text or not pe_enabled():
        return text
    pe_load()
    rx, mp = _pe_state["rx"], _pe_state["map"]
    if not rx:
        return text
    parts = _PE_SPLIT.split(text)
    for i in range(0, len(parts), 2):  # even index = plain text, odd = protected tag/code
        if parts[i]:
            parts[i] = rx.sub(
                lambda mo: '<tg-emoji emoji-id="%s">%s</tg-emoji>' % (mp[mo.group(1)], mo.group(0)), parts[i])
    return "".join(parts)


def pe_button(text):
    """Button text ke shuru ka mapped emoji hatao -> (naya_text, icon_id). Match na ho to (text, None)."""
    if not isinstance(text, str) or not text or not pe_enabled():
        return text, None
    pe_load()
    mp = _pe_state["map"]
    if not mp:
        return text, None
    t = text.lstrip()
    for k in _pe_state["keys"]:
        if t.startswith(k):
            rest = t[len(k):]
            if rest.startswith(_FE0F):
                rest = rest[1:]
            rest = rest.strip()
            if rest:  # button ka text khali nahi hona chahiye
                return rest, mp[k]
            return text, None
    return text, None


def _pe_char_for(icon_id):
    for k, v in _pe_state["map"].items():
        if v == str(icon_id):
            return k
    return ""


_pe_orig_ikb_init = types.InlineKeyboardButton.__init__
_pe_orig_ikb_to_dict = types.InlineKeyboardButton.to_dict


def _pe_ikb_init(self, text, *args, **kwargs):
    icon = kwargs.pop("icon_custom_emoji_id", None)
    if not icon:
        text, icon = pe_button(text)
    _pe_orig_ikb_init(self, text, *args, **kwargs)
    self._pe_icon = icon


def _pe_ikb_to_dict(self):
    d = _pe_orig_ikb_to_dict(self)
    icon = getattr(self, "_pe_icon", None)
    if icon:
        if pe_enabled():
            d["icon_custom_emoji_id"] = str(icon)
        else:  # premium band hai: normal emoji wapas text me
            ch = _pe_char_for(icon)
            if ch and not str(d.get("text", "")).startswith(ch):
                d["text"] = ch + " " + str(d.get("text", ""))
    return d


types.InlineKeyboardButton.__init__ = _pe_ikb_init
types.InlineKeyboardButton.to_dict = _pe_ikb_to_dict


def _pe_fix_params(exc, a, kw):
    """Telegram ne premium emoji / icon reject kiya? Request ko plain emoji me badal do. True = badla."""
    desc = str(getattr(exc, "description", "") or exc).lower()
    params = kw.get("params")
    if params is None and len(a) >= 2 and isinstance(a[1], dict):
        params = a[1]
    if not isinstance(params, dict):
        return False
    changed = False
    rm = params.get("reply_markup")
    if isinstance(rm, str) and "icon_custom_emoji_id" in rm and any(
            w in desc for w in ("icon", "button", "emoji", "premium")):
        try:
            j = json.loads(rm)
            for row in j.get("inline_keyboard", []):
                for b in row:
                    ic = b.pop("icon_custom_emoji_id", None)
                    ch = _pe_char_for(ic) if ic else ""
                    if ch and not str(b.get("text", "")).startswith(ch):
                        b["text"] = ch + " " + str(b.get("text", ""))
            params["reply_markup"] = json.dumps(j)
            changed = True
        except Exception:
            pass
    for key in ("text", "caption"):
        v = params.get(key)
        if isinstance(v, str) and "<tg-emoji" in v and any(w in desc for w in ("emoji", "entit", "parse")):
            params[key] = re.sub(r"<tg-emoji[^>]*>(.*?)</tg-emoji>", r"\1", v, flags=re.S)
            changed = True
    if changed:
        _pe_state["block_until"] = time.time() + 600  # 10 min premium band, phir dobara try
    return changed


try:
    from telebot import apihelper as _pe_api
    _pe_orig_make_request = _pe_api._make_request

    def _pe_make_request(token, method_name, *a, **kw):
        try:
            return _pe_orig_make_request(token, method_name, *a, **kw)
        except Exception as e:
            if not _pe_fix_params(e, a, kw):
                raise
            return _pe_orig_make_request(token, method_name, *a, **kw)

    _pe_api._make_request = _pe_make_request
except Exception as _pe_err:  # telebot ka internal naam badla ho to bhi bot chalega
    print("premium emoji fallback hook:", _pe_err)

pe_load(force=True)


# ==================== BUTTON COLORS ====================
# Telegram inline button colors (Bot API 9.4 'style'): primary=blue, success=green, danger=red, none=default.
# Har bot ki apni file (env BUTTON_COLORS_FILE); manager se select hoti hai, worker 3 sec me padh leta hai.
BTN_COLORS_FILE = os.getenv("BUTTON_COLORS_FILE") or os.path.join(_PE_BASE, "data", "button_colors.json")
BTN_CATS = [("plans", "Plan buttons"), ("admin", "Admin buttons"), ("pay", "Pay / Proof / Confirm"), ("other", "Baaki buttons")]
BTN_DEFAULTS = {"plans": "primary", "admin": "danger", "pay": "success", "other": "primary"}
BTN_VALUES = ["primary", "success", "danger", "none"]
BTN_ICON = {"primary": "🔵", "success": "🟢", "danger": "🔴", "none": "⚪"}
BTN_NAME = {"primary": "Blue", "success": "Green", "danger": "Red", "none": "Default"}
_bc_state = {"checked": 0.0, "map": dict(BTN_DEFAULTS)}


def bc_read(path):
    out = dict(BTN_DEFAULTS)
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        for k, v in (raw or {}).items():
            if k in BTN_DEFAULTS and v in BTN_VALUES:
                out[k] = v
    except Exception:
        pass
    return out


def bc_write(path, mapping):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(mapping, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _bc_state["checked"] = 0.0


def btn_style(cat):
    """Category ('plans'/'admin'/'pay'/'other') ka chuna hua color -> style string ya None (default)."""
    now = time.time()
    if now - _bc_state["checked"] >= 3:
        _bc_state["checked"] = now
        _bc_state["map"] = bc_read(BTN_COLORS_FILE)
    v = _bc_state["map"].get(cat) or BTN_DEFAULTS.get(cat, "primary")
    return None if v == "none" else v


# ==================== REMINDER (har N min me sab members ko msg) ====================
# Owner Manager panel > ⏰ Reminder se msg edit / ON-OFF / interval set karta hai (data/reminder.json).
# Har bot (main + managed) ka worker ye file padhta hai aur apne saare members ko bhejta hai.
# Msg me premium emoji: (1) owner msg bhejte waqt seedha premium emoji lagaye, ya (2) ✨ Premium Emoji me map kare.
REMINDER_FILE = os.getenv("REMINDER_FILE") or os.path.join(_PE_BASE, "data", "reminder.json")
REMINDER_DEFAULT_TEXT = ("👋 We miss you!\n\n"
                         "🔥 Check out our latest plans — great prices, instant delivery!\n\n"
                         "⬇️ Tap /start to see what's available.")
REMINDER_INTERVALS = [15, 30, 60, 120, 360, 720, 1440]  # minutes (panel button cycle)


def rem_read(path=None):
    out = {"enabled": True, "interval_min": 30, "html": REMINDER_DEFAULT_TEXT}
    try:
        with open(path or REMINDER_FILE, encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            if "enabled" in raw:
                out["enabled"] = bool(raw["enabled"])
            try:
                out["interval_min"] = min(max(int(raw.get("interval_min", 30)), 5), 10080)
            except (TypeError, ValueError):
                pass
            if isinstance(raw.get("html"), str) and raw["html"].strip():
                out["html"] = raw["html"]
    except Exception:
        pass
    return out


def rem_write(mapping, path=None):
    path = path or REMINDER_FILE
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(mapping, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def rem_interval_label(minutes):
    if minutes % 1440 == 0:
        return "%d day" % (minutes // 1440)
    if minutes % 60 == 0:
        return "%d hour" % (minutes // 60)
    return "%d min" % minutes


def rem_msg_to_html(msg):
    """Owner ka message (text + entities) -> Telegram HTML. Premium emoji (custom_emoji) <tg-emoji> ban jata hai."""
    text = getattr(msg, "text", None) or getattr(msg, "caption", None) or ""
    ents = getattr(msg, "entities", None) or getattr(msg, "caption_entities", None) or []

    def esc(v):
        return str(v).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    if not ents:
        return esc(text)
    units = text.encode("utf-16-le")
    n = len(units) // 2
    tag_map = {"bold": "b", "italic": "i", "underline": "u", "strikethrough": "s", "code": "code",
               "spoiler": "tg-spoiler", "blockquote": "blockquote", "expandable_blockquote": "blockquote"}

    def build(es):
        items = []
        for e in es:
            off, ln = int(e.offset), int(e.length)
            if ln <= 0 or off < 0 or off + ln > n:
                continue
            if e.type == "custom_emoji" and getattr(e, "custom_emoji_id", None):
                o, c = '<tg-emoji emoji-id="%s">' % e.custom_emoji_id, "</tg-emoji>"
            elif e.type == "text_link" and getattr(e, "url", None):
                o, c = '<a href="%s">' % esc(e.url).replace('"', "&quot;"), "</a>"
            elif e.type == "pre":
                o, c = "<pre>", "</pre>"
            elif e.type in tag_map:
                o, c = "<%s>" % tag_map[e.type], "</%s>" % tag_map[e.type]
            else:
                continue
            items.append((off, off + ln, o, c))
        items.sort(key=lambda x: (x[0], -x[1]))
        out, stack, idx = [], [], 0
        bounds = sorted({0, n} | {i[0] for i in items} | {i[1] for i in items})
        for pos in bounds:
            while stack and stack[-1][1] == pos:
                out.append(stack.pop()[3])
            if any(st[1] < pos for st in stack):
                return None
            while idx < len(items) and items[idx][0] == pos:
                stack.append(items[idx])
                out.append(items[idx][2])
                idx += 1
            nxt = next((b for b in bounds if b > pos), None)
            if nxt is not None:
                out.append(esc(units[pos * 2:nxt * 2].decode("utf-16-le")))
        return None if stack else "".join(out)

    h = build(ents)
    if h is None:  # overlapping formatting: sirf premium emoji rakho
        h = build([e for e in ents if e.type == "custom_emoji"])
    return h if h is not None else esc(text)


# ==================== MANAGER MODE ====================
# Default: ye file MANAGER bot ban kar chalti hai. Manager se real bot ka token dalo aur ON karo.
# Real bot isi file ko BOT_ROLE=worker ke saath alag process me chalata hai (crash/ban se manager safe rehta hai).
BOT_ROLE = os.getenv("BOT_ROLE", "manager")


def _run_manager():
    import shutil, subprocess, html, hashlib, zipfile

    BASE = os.path.dirname(os.path.abspath(__file__))
    SELF = os.path.abspath(__file__)
    DATA = os.path.join(BASE, "data")
    BACKUPS = os.path.join(DATA, "backups")
    CONFIG = os.path.join(DATA, "config.json")
    DB_PATH = os.path.join(DATA, "bot_database.db")
    LOG_PATH = os.path.join(DATA, "bot.log")
    BACKUP_MINUTES = int(os.getenv("BACKUP_MINUTES", "30"))
    SEND_HOURS = int(os.getenv("SEND_HOURS", "6"))
    KEEP_BACKUPS = int(os.getenv("KEEP_BACKUPS", "20"))
    os.makedirs(BACKUPS, exist_ok=True)
    lock = threading.RLock()

    # ---------- config (har change turant disk par) ----------
    def load_cfg():
        if os.path.exists(CONFIG):
            with open(CONFIG, encoding="utf-8") as f:
                c = json.load(f)
            # env me MANAGER_TOKEN / OWNER_IDS diya ho to wahi chalega (purana config.json token ignore)
            if os.getenv("MANAGER_TOKEN"):
                c["manager_token"] = os.getenv("MANAGER_TOKEN").strip()
            if os.getenv("OWNER_IDS"):
                ids = [int(x) for x in os.getenv("OWNER_IDS").split(",") if x.strip().isdigit()]
                if ids:
                    c["owners"] = ids
            # Optional default worker-bot token from .env / hosting environment.
            # Never hard-code bot tokens in the ZIP or source code.
            if os.getenv("BOT_TOKEN"):
                c["bot_token"] = os.getenv("BOT_TOKEN").strip()
            c.setdefault("managed_bots", [])
            return c
        return {
            "manager_token": os.getenv("MANAGER_TOKEN", "").strip(),
            "owners": [int(x) for x in os.getenv("OWNER_IDS", "").split(",") if x.strip().isdigit()],
            "bot_token": os.getenv("BOT_TOKEN", ""),
            "admin_ids": [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().lstrip("-").isdigit()],
            "desired_running": False,
            "managed_bots": [],
        }

    def save_cfg():
        with lock:
            tmp = CONFIG + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, CONFIG)

    cfg = load_cfg()
    if not cfg.get("manager_token") or not cfg.get("owners"):
        sys.exit("MANAGER_TOKEN aur OWNER_IDS set karo.")
    save_cfg()

    mgr = telebot.TeleBot(cfg["manager_token"], parse_mode="HTML")

    # Premium emoji: manager ke har HTML text me mapped emoji premium ban jata hai (buttons me icon, upar engine me).
    _mgr_send_orig, _mgr_edit_orig = mgr.send_message, mgr.edit_message_text

    def _mgr_send(chat_id, text, *a, **kw):
        if kw.get("entities") is None and kw.get("parse_mode", "HTML") == "HTML":
            text = pe_text(text)
        return _mgr_send_orig(chat_id, text, *a, **kw)

    def _mgr_edit(text, *a, **kw):
        if kw.get("entities") is None and kw.get("parse_mode", "HTML") == "HTML":
            text = pe_text(text)
        return _mgr_edit_orig(text, *a, **kw)

    mgr.send_message, mgr.edit_message_text = _mgr_send, _mgr_edit

    def is_owner(uid):
        return uid in cfg["owners"]

    # ---------- backups ----------
    def snapshot(tag="auto"):
        if not os.path.exists(DB_PATH):
            return None
        name = f"bot_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{tag}.db"
        dst = os.path.join(BACKUPS, name)
        src = sqlite3.connect(DB_PATH)
        out = sqlite3.connect(dst)
        try:
            src.backup(out)
        finally:
            out.close()
            src.close()
        files = sorted(f for f in os.listdir(BACKUPS) if f.endswith(".db"))
        for old in files[:-KEEP_BACKUPS]:
            os.remove(os.path.join(BACKUPS, old))
        return dst

    def list_backups():
        return sorted((f for f in os.listdir(BACKUPS) if f.endswith(".db")), reverse=True)

    def valid_sqlite(path):
        try:
            with open(path, "rb") as f:
                if f.read(16) != b"SQLite format 3\x00":
                    return False
            c = sqlite3.connect(path)
            ok = c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            c.close()
            return ok
        except Exception:
            return False

    # ---------- real bot process ----------
    class Child:
        def __init__(self):
            self.proc = None

        def running(self):
            return self.proc is not None and self.proc.poll() is None

        def start(self):
            with lock:
                if self.running():
                    return True
                if not cfg["bot_token"] or not cfg["admin_ids"]:
                    return False
                env = os.environ.copy()
                env.update({
                    "BOT_ROLE": "worker",
                    "BOT_TOKEN": cfg["bot_token"],
                    "ADMIN_IDS": ",".join(str(i) for i in cfg["admin_ids"]),
                    "DATABASE_PATH": DB_PATH,
                    "PORT": os.getenv("CHILD_PORT", "0"),
                    "ALLOW_CLONING": "0",
                    "SHORT_LINK_BASE": short_base(True),
                    "REMINDER_FILE": REMINDER_FILE,
                })
                log = open(LOG_PATH, "ab")
                self.proc = subprocess.Popen([sys.executable, SELF], env=env, cwd=BASE,
                                             stdout=log, stderr=log, start_new_session=True)
                cfg["desired_running"] = True
                save_cfg()
                return True

        def stop(self, persist=False):
            with lock:
                if self.running():
                    self.proc.terminate()
                    try:
                        self.proc.wait(10)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                self.proc = None
                if persist:
                    cfg["desired_running"] = False
                    save_cfg()

        def restart(self):
            self.stop()
            return self.start()

    child = Child()

    def restore_file(path):
        with lock:
            was = child.running() or cfg["desired_running"]
            child.stop()
            snapshot("pre_restore")
            for ext in ("", "-wal", "-shm"):
                if os.path.exists(DB_PATH + ext):
                    os.remove(DB_PATH + ext)
            shutil.copy2(path, DB_PATH)
            if was:
                child.start()

    def notify(text):
        for o in cfg["owners"]:
            try:
                mgr.send_message(o, text)
            except Exception:
                pass

    # ---------- MEDIA VAULT ----------
    # Telegram file_id sirf usi bot token pe chalta hai jisne file receive ki thi.
    # Isliye media ki asli files data/media/ me save hoti hain (manifest.json: file_id -> file),
    # aur naya token lagane par naye bot se upload karke DB me naye file_id likh diye jate hain.
    MEDIA_DIR = os.path.join(DATA, "media")
    MANIFEST = os.path.join(MEDIA_DIR, "manifest.json")
    MEDIA_SYNC_MINUTES = int(os.getenv("MEDIA_SYNC_MINUTES", "5"))
    ZIP_PART = 18 * 1024 * 1024  # Telegram bot sirf 20MB tak ki file download kar sakta hai (restore ke liye)
    os.makedirs(MEDIA_DIR, exist_ok=True)
    mlock = threading.RLock()

    def load_manifest():
        try:
            with open(MANIFEST, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def save_manifest(mf):
        tmp = MANIFEST + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(mf, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, MANIFEST)

    def _loads(s):
        try:
            v = json.loads(s) if s else []
            return v if isinstance(v, list) else []
        except Exception:
            return []

    def _have_file(e):
        return bool(e and e.get("file") and os.path.exists(os.path.join(MEDIA_DIR, os.path.basename(e["file"]))))

    def collect_media():
        """DB me jitne bhi (file_id -> type) hain sab nikalo."""
        found = {}
        if not os.path.exists(DB_PATH):
            return found
        c = sqlite3.connect(DB_PATH)

        def q(sql, args=()):
            try:
                return c.execute(sql, args).fetchall()
            except sqlite3.Error:
                return []
        try:
            for (mj,) in q("SELECT media_json FROM plans"):
                for m in _loads(mj):
                    if isinstance(m, dict) and m.get("file_id"):
                        found[m["file_id"]] = m.get("type", "photo")
            for (fid,) in q("SELECT file_id FROM welcome_videos"):
                if fid:
                    found[fid] = "video"
            for key, kind in (("welcome_image", "photo"), ("welcome_video", "video")):
                for (v,) in q("SELECT setting_value FROM settings WHERE setting_key=?", (key,)):
                    if v:
                        found[v] = kind
            for (pj,) in q("SELECT setting_value FROM settings WHERE setting_key='proof_media_json'"):
                for m in _loads(pj):
                    if isinstance(m, dict) and m.get("file_id"):
                        found[m["file_id"]] = m.get("type", "photo")
            for (fid,) in q("SELECT screenshot_file_id FROM payments WHERE status='pending'"):
                if fid:
                    found[fid] = "photo"
        finally:
            c.close()
        return found

    def sync_media(token=None):
        """DB ke saare media is token ke bot se download karke local save karo. Returns (new_saved, failed)."""
        token = token or cfg["bot_token"]
        if not token:
            return 0, 0
        bot_id = token.split(":")[0]
        with mlock:
            mf = load_manifest()
            todo = {}
            for fid, kind in collect_media().items():
                e = mf.get(fid)
                if _have_file(e):
                    continue
                if e and e.get("skip") and e.get("bot") == bot_id:
                    continue
                todo[fid] = kind
            if not todo:
                return 0, 0
            b = telebot.TeleBot(token)
            ok = bad = 0
            for fid, kind in todo.items():
                try:
                    info = b.get_file(fid)
                    data = b.download_file(info.file_path)
                    ext = os.path.splitext(info.file_path or "")[1] or (".mp4" if kind == "video" else ".jpg")
                    uid_ = re.sub(r"[^A-Za-z0-9_-]", "", getattr(info, "file_unique_id", "") or "") \
                        or hashlib.sha1(fid.encode()).hexdigest()
                    name = uid_ + ext
                    dst = os.path.join(MEDIA_DIR, name)
                    if not os.path.exists(dst):
                        with open(dst, "wb") as f:
                            f.write(data)
                    sent = any(x.get("sent") for x in mf.values() if x.get("file") == name)
                    mf[fid] = {"file": name, "type": kind, "bot": bot_id, "sent": sent}
                    ok += 1
                except Exception as e:
                    msg = str(e).lower()
                    bad += 1
                    if "unauthorized" in msg or "401" in msg:
                        break  # token dead, baki bhi fail honge
                    if "too big" in msg or "wrong file" in msg or "invalid file" in msg:
                        mf[fid] = {"skip": msg[:80], "bot": bot_id}
            save_manifest(mf)
            return ok, bad

    def _tg_retry(fn, *a, **kw):
        for _ in range(4):
            try:
                return fn(*a, **kw)
            except telebot.apihelper.ApiTelegramException as e:
                if getattr(e, "error_code", 0) == 429:
                    wait = 5
                    try:
                        wait = int(e.result_json.get("parameters", {}).get("retry_after", 5))
                    except Exception:
                        pass
                    time.sleep(wait + 1)
                    continue
                raise
        raise RuntimeError("rate limit")

    def _upload(nb, chat, path, kind):
        """File naye bot se upload karo, naya file_id lo, message delete kar do."""
        with open(path, "rb") as f:
            if kind == "video":
                m = _tg_retry(nb.send_video, chat, f, supports_streaming=True, disable_notification=True, timeout=300)
                fid = m.video.file_id
            else:
                m = _tg_retry(nb.send_photo, chat, f, disable_notification=True, timeout=120)
                fid = m.photo[-1].file_id
        try:
            nb.delete_message(chat, m.message_id)
        except Exception:
            pass
        return fid

    def apply_mapping(mapping):
        """DB me purane file_id ki jagah naye file_id likho."""
        if not mapping:
            return
        c = sqlite3.connect(DB_PATH)
        try:
            for pid, mj in c.execute("SELECT plan_id, media_json FROM plans").fetchall():
                items, changed = _loads(mj), False
                for m in items:
                    if isinstance(m, dict) and m.get("file_id") in mapping:
                        m["file_id"] = mapping[m["file_id"]]
                        changed = True
                if changed:
                    c.execute("UPDATE plans SET media_json=? WHERE plan_id=?", (json.dumps(items), pid))
            row = c.execute("SELECT setting_value FROM settings WHERE setting_key='proof_media_json'").fetchone()
            if row:
                items, changed = _loads(row[0]), False
                for m in items:
                    if isinstance(m, dict) and m.get("file_id") in mapping:
                        m["file_id"] = mapping[m["file_id"]]
                        changed = True
                if changed:
                    c.execute("UPDATE settings SET setting_value=? WHERE setting_key='proof_media_json'", (json.dumps(items),))
            for old, new in mapping.items():
                c.execute("UPDATE welcome_videos SET file_id=? WHERE file_id=?", (new, old))
                c.execute("UPDATE settings SET setting_value=? WHERE setting_key IN ('welcome_image','welcome_video') AND setting_value=?", (new, old))
                c.execute("UPDATE payments SET screenshot_file_id=? WHERE screenshot_file_id=?", (new, old))
            c.commit()
        finally:
            c.close()

    def migrate_media(new_token):
        """Naye token ke bot se saari saved files upload karke DB ke file_id update karo. (Bot band hona chahiye)"""
        res = {"uploaded": 0, "valid": 0, "missing": 0, "failed": 0, "nochat": False}
        bot_id = new_token.split(":")[0]
        nb = telebot.TeleBot(new_token)
        with mlock:
            mf = load_manifest()
            todo = {}
            for fid, kind in collect_media().items():
                e = mf.get(fid)
                if e and e.get("bot") == bot_id and _have_file(e):
                    res["valid"] += 1
                elif _have_file(e):
                    todo[fid] = (e, kind)
                else:
                    res["missing"] += 1
            if not todo:
                return res
            chat = None
            for cid in list(cfg["admin_ids"]) + [o for o in cfg["owners"] if o not in cfg["admin_ids"]]:
                try:
                    nb.send_chat_action(cid, "typing")
                    chat = cid
                    break
                except Exception:
                    continue
            if chat is None:
                res["nochat"] = True
                res["failed"] = len(todo)
                return res
            mapping, by_file = {}, {}
            for fid, (e, kind) in todo.items():
                try:
                    fn = os.path.basename(e["file"])
                    if fn not in by_file:
                        by_file[fn] = _upload(nb, chat, os.path.join(MEDIA_DIR, fn), e.get("type", kind))
                        time.sleep(0.4)
                    mapping[fid] = by_file[fn]
                    res["uploaded"] += 1
                except Exception as ex:
                    res["failed"] += 1
                    print("upload:", fid[:12], ex)
            apply_mapping(mapping)
            for old, new in mapping.items():
                mf[new] = {**mf[old], "bot": bot_id}
            save_manifest(mf)
        return res

    def media_report(res):
        lines = []
        if res["uploaded"]:
            lines.append(f"✅ {res['uploaded']} media naye bot pe upload ho gaye")
        if res["valid"]:
            lines.append(f"👌 {res['valid']} media pehle se is bot ke liye valid")
        if res["missing"]:
            lines.append(f"⚠️ {res['missing']} media ki file saved nahi mili (20MB se badi / purana bot band tha). Inhe admin se dubara add karao.")
        if res["failed"] and not res["nochat"]:
            lines.append(f"❌ {res['failed']} media upload fail hue. 🔁 Media Restore dobara dabao.")
        if res["nochat"]:
            lines.append("⚠️ Naye bot ko admin ne /start nahi kiya, isliye media upload pending hai.\nNaye bot me /start karo, phir yaha 🔁 Media Restore dabao.")
        return "\n".join(lines) or "ℹ️ Is DB me koi media nahi mila."

    def switch_token(new_token, chat_id, username):
        """Token badlo: purane token se media save -> naye bot pe upload -> DB update -> bot ON."""
        try:
            with lock:
                snapshot("pre_token")
                child.stop(persist=True)  # watchdog beech me restart na kare
            old = cfg["bot_token"]
            if old and not cfg.get("bot_username"):
                try:
                    cfg["bot_username"] = telebot.TeleBot(old).get_me().username
                except Exception:
                    pass
            if old:
                try:
                    sync_media(old)
                except Exception as e:
                    print("sync(old):", e)
            res = {"uploaded": 0, "valid": 0, "missing": 0, "failed": 0, "nochat": False}
            try:
                res = migrate_media(new_token)
            except Exception as e:
                print("migrate:", e)
            with lock:
                old_user = cfg.get("bot_username", "")
                cfg["bot_token"] = new_token
                cfg["bot_username"] = username
                ensure_slug()
                save_cfg()
                n_links = rewrite_links(old_user, username)
                child.start()
            extra = f"\n🔁 {n_links} jagah purana bot link/username naye se badla." if n_links else ""
            mgr.send_message(chat_id, f"✅ Token set + bot ON: @{username}\nPurana data same DB se chal raha hai.{extra}\n\n🖼 <b>Media</b>\n" + media_report(res) + "\n\n" + link_text(), disable_web_page_preview=True)
            show_panel(chat_id)
        except Exception as e:
            mgr.send_message(chat_id, f"❌ Token switch me error: <code>{html.escape(str(e))}</code>")

    def media_fix_job(chat_id):
        if not cfg["bot_token"]:
            return mgr.send_message(chat_id, "❌ Pehle token set karo.")
        try:
            username = telebot.TeleBot(cfg["bot_token"]).get_me().username
        except Exception:
            return mgr.send_message(chat_id, "❌ Current token kaam nahi kar raha.")
        mgr.send_message(chat_id, "⏳ Media re-upload ho raha hai...")
        switch_token(cfg["bot_token"], chat_id, username)

    def send_media_zips(chat_ids, force=False):
        """Media ko 18MB ke zip parts me bhejo (har zip me manifest). force=False: sirf wo jo pehle nahi bheje. Returns parts."""
        with mlock:
            mf = load_manifest()
            groups = {}
            for fid, e in mf.items():
                if _have_file(e):
                    groups.setdefault(os.path.basename(e["file"]), []).append(fid)
            names = [fn for fn, fids in groups.items() if force or not any(mf[f].get("sent") for f in fids)]
            parts, cur, size = [], [], 0
            for fn in names:
                s = os.path.getsize(os.path.join(MEDIA_DIR, fn))
                if cur and size + s > ZIP_PART:
                    parts.append(cur)
                    cur, size = [], 0
                cur.append(fn)
                size += s
            if cur:
                parts.append(cur)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            for i, fns in enumerate(parts, 1):
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
                    z.writestr("manifest.json", json.dumps({f: mf[f] for fn in fns for f in groups[fn]}))
                    for fn in fns:
                        z.write(os.path.join(MEDIA_DIR, fn), "media/" + fn)
                for cid in chat_ids:
                    buf.seek(0)
                    buf.name = f"media_{ts}_part{i}of{len(parts)}.zip"
                    mgr.send_document(cid, buf, caption=f"🖼 Media backup {i}/{len(parts)}\n(Restore: ye zip manager ko bhej do)")
                for fn in fns:
                    for f in groups[fn]:
                        mf[f]["sent"] = True
            if parts:
                save_manifest(mf)
            return len(parts)

    def send_manifest(chat_ids):
        """Chhota manifest.json (file_id -> file mapping) har DB backup ke saath."""
        if not os.path.exists(MANIFEST):
            return
        for cid in chat_ids:
            with open(MANIFEST, "rb") as f:
                mgr.send_document(cid, f, visible_file_name="media_manifest.json", caption="🗂 Media manifest (DB ke saath restore karna)")

    def merge_manifest(part, z=None):
        n = 0
        with mlock:
            mf = load_manifest()
            names = set(z.namelist()) if z else set()
            for fid, e in part.items():
                if not isinstance(e, dict):
                    continue
                fn = os.path.basename(e.get("file", "") or "")
                if fn and z and ("media/" + fn) in names:
                    dst = os.path.join(MEDIA_DIR, fn)
                    if not os.path.exists(dst):
                        with open(dst, "wb") as f:
                            f.write(z.read("media/" + fn))
                if fn:
                    mf[fid] = {**e, "file": fn, "sent": True}
                    n += 1
            save_manifest(mf)
        return n

    def restore_media_file(m):
        name = (m.document.file_name or "").lower()
        try:
            raw = mgr.download_file(mgr.get_file(m.document.file_id).file_path)
            if name.endswith(".zip"):
                with zipfile.ZipFile(io.BytesIO(raw)) as z:
                    n = merge_manifest(json.loads(z.read("manifest.json")), z)
            else:
                n = merge_manifest(json.loads(raw.decode("utf-8")))
            mf = load_manifest()
            have = sum(1 for e in mf.values() if _have_file(e))
            mgr.reply_to(m, f"✅ {n} media entries restore hui (total files ready: {have}).\nAb token set karo / 🔁 Media Restore dabao.")
        except Exception as e:
            mgr.reply_to(m, f"❌ Media file invalid ya 20MB se badi: {html.escape(str(e))}")

    def media_backup_job(chat_id):
        try:
            sync_media()
            n = send_media_zips([chat_id], force=True)
            send_manifest([chat_id])
            mgr.send_message(chat_id, f"🖼 Media backup bhej diya ({n} zip part)." if n else "ℹ️ Abhi koi media saved nahi hai.")
        except Exception as e:
            mgr.send_message(chat_id, f"❌ Media backup error: <code>{html.escape(str(e))}</code>")

    def media_loop():
        while True:
            time.sleep(MEDIA_SYNC_MINUTES * 60)
            try:
                if cfg["bot_token"]:
                    sync_media()
            except Exception as e:
                print("media:", e)

    # ---------- SHORT LINK ----------
    # Ek fixed link jo hamesha CURRENT bot pe le jata hai. Token badalte hi username get_me se milta hai
    # aur link apne aap naye bot pe point karne lagta hai (link khud kabhi nahi badalta).
    from urllib.parse import urlparse, parse_qs
    from http.server import ThreadingHTTPServer
    meta = {"mgr": ""}

    DEFAULT_PUBLIC_URL = os.getenv("DEFAULT_PUBLIC_URL", "https://newbiosale.co.in")

    def verify_url(base):
        """Server khud apne link ka /health check kare (best-effort)."""
        try:
            import urllib.request
            return urllib.request.urlopen(base.rstrip("/") + "/health", timeout=6).read().strip() == b"OK"
        except Exception:
            return False

    def public_base(confirmed_only=False):
        b = cfg.get("public_url") or os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL") or ""
        if not b and os.getenv("RAILWAY_PUBLIC_DOMAIN"):
            b = "https://" + os.getenv("RAILWAY_PUBLIC_DOMAIN")
        if not b and (meta.get("verified") or not confirmed_only):
            b = DEFAULT_PUBLIC_URL
        return b.strip().rstrip("/")

    def ensure_slug():
        if not cfg.get("short_slug"):
            cfg["short_slug"] = hashlib.sha1(os.urandom(8)).hexdigest()[:6]
            save_cfg()
        return cfg["short_slug"]

    def short_base(confirmed_only=False):
        b = public_base(confirmed_only)
        return f"{b}/s/{ensure_slug()}" if b else ""

    def link_text():
        user = cfg.get("bot_username")
        lines = ["🔗 <b>SHORT LINK</b>", ""]
        lines.append(f"Current bot: @{user}" if user else "Current bot: <i>token set karo</i>")
        sb = short_base()
        if sb:
            lines.append(f"\n✅ <b>Short link (seedha current bot pe redirect):</b>\n<code>{sb}</code>")
            if meta.get("verified") is False:
                lines.append("⚠️ Server se link check nahi ho paya. Browser me khol ke dekho; na khule to host se port open karwao ya neeche wala backup link use karo.")
        if meta["mgr"]:
            lines.append(f"\n🤖 Backup link (extra tap lagta hai, hamesha chalega):\n<code>https://t.me/{meta['mgr']}?start=go</code>")
        lines.append("\n♻️ Naya token dalte hi ye links apne aap naye bot pe set ho jate hain.")
        return "\n".join(lines)

    class ShortHandler(BaseHTTPRequestHandler):
        def _go(self, head=False):
            u = urlparse(self.path)
            parts = [p for p in u.path.split("/") if p]
            slug = str(cfg.get("short_slug", "")).lower()
            user = cfg.get("bot_username")
            if len(parts) == 2 and parts[0] == "s" and parts[1].lower() != slug:
                mb = next((b for b in cfg.get("managed_bots", [])
                           if b.get("slug") and b["slug"].lower() == parts[1].lower() and not _is_expired(b)), None)
                if mb:  # managed bot ka apna short link
                    slug, user = parts[1].lower(), mb.get("username")
            if not parts or parts == ["health"]:
                self.send_response(200)
                self.end_headers()
                if not head:
                    self.wfile.write(b"OK")
            elif len(parts) == 2 and parts[0] == "s" and slug and parts[1].lower() == slug and user:
                start = (parse_qs(u.query).get("start") or [""])[0]
                if not re.fullmatch(r"[A-Za-z0-9_-]{0,64}", start):
                    start = ""
                self.send_response(302)
                self.send_header("Location", f"https://t.me/{user}" + (f"?start={start}" if start else ""))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()

        def do_GET(self):
            self._go()

        def do_HEAD(self):
            self._go(head=True)

        def log_message(self, *a):
            pass

    def start_short_server():
        if meta.get("server") or not (os.getenv("PORT") or os.getenv("SERVER_PORT") or public_base()):
            return
        port = os.getenv("PORT") or os.getenv("SERVER_PORT")  # SERVER_PORT = Pterodactyl panel
        if not port:
            m_ = re.search(r":(\d{2,5})(?:/|$)", public_base().split("://", 1)[-1])
            port = m_.group(1) if m_ else "8080"
        try:
            srv = ThreadingHTTPServer(("0.0.0.0", int(port)), ShortHandler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            meta["server"] = srv
        except Exception as e:
            print("short server:", e)

    def rewrite_links(old, new):
        """DB ke text me purane bot ka t.me/<old> aur @old naye username se badal do."""
        if not old or not new or old.lower() == new.lower() or not os.path.exists(DB_PATH):
            return 0
        pats = [re.compile(r"(t\.me/)" + re.escape(old) + r"(?![A-Za-z0-9_])", re.I),
                re.compile(r"(@)" + re.escape(old) + r"(?![A-Za-z0-9_])", re.I)]
        n = 0
        c = sqlite3.connect(DB_PATH)
        try:
            for table, key, col in (("settings", "setting_key", "setting_value"), ("plans", "plan_id", "description")):
                try:
                    rows = c.execute(f"SELECT {key}, {col} FROM {table}").fetchall()
                except sqlite3.Error:
                    continue
                for k, v in rows:
                    if not isinstance(v, str):
                        continue
                    nv = v
                    for p in pats:
                        nv = p.sub(lambda m: m.group(1) + new, nv)
                    if nv != v:
                        c.execute(f"UPDATE {table} SET {col}=? WHERE {key}=?", (nv, k))
                        n += 1
            c.commit()
        finally:
            c.close()
        return n

    def watchdog():
        last_note = 0
        while True:
            time.sleep(10)
            try:
                if cfg["desired_running"] and not child.running():
                    if time.time() - last_note > 300:
                        notify("⚠️ Bot band mila, auto-restart kar raha hu...")
                        last_note = time.time()
                    child.start()
            except Exception as e:
                print("watchdog:", e)

    def backup_loop():
        last_sent = time.time()
        while True:
            time.sleep(BACKUP_MINUTES * 60)
            try:
                path = snapshot("auto")
                if path and time.time() - last_sent >= SEND_HOURS * 3600:
                    last_sent = time.time()
                    sync_media()
                    for o in cfg["owners"]:
                        with open(path, "rb") as f:
                            mgr.send_document(o, f, caption="💾 Auto backup (database)")
                        send_media_zips([o])
                        send_manifest([o])
            except Exception as e:
                print("backup:", e)


    # ---------- MULTI-BOT MANAGER ----------
    # OWNER (OWNER_IDS)  : bot create / delete / token / admin IDs / validity - sab kuch.
    # CLIENT (bot ke admin_ids me jo ho): sirf apne bot ka limited panel (Start / Stop / Restart / Logs).
    # Baaki kisi ko manager kuch nahi dikhata. "Create New Bot" option sirf OWNER ko dikhta hai.
    # Har bot ka alag database, admin list, validity aur process hai.
    multi_state = {}
    multi_children = {}
    MAX_VALIDITY_DAYS = 3650
    CLIENT_ACTS = {"list", "open", "start", "stop", "restart", "logs", "colors", "setcolor",
                   "token", "admins", "addadmin", "replaceadmins", "rmadmin",
                   "bk", "bklist", "bkr", "link", "getdb", "refresh"}

    def _bot_dir(bot_id):
        p = os.path.join(DATA, "managed_bots", re.sub(r"[^a-zA-Z0-9_-]", "", bot_id))
        os.makedirs(p, exist_ok=True)
        return p

    def _find_bot(bot_id):
        return next((b for b in cfg.get("managed_bots", []) if b.get("id") == bot_id), None)

    def _child_running(bot_id):
        p = multi_children.get(bot_id)
        return bool(p and p.poll() is None)

    # ----- validity -----
    def _exp(bot):
        v = bot.get("expires_at")
        if not v:
            return None
        try:
            return datetime.fromisoformat(v)
        except (TypeError, ValueError):
            return None

    def _is_expired(bot):
        e = _exp(bot)
        return bool(e and datetime.now() >= e)

    def _left_text(bot):
        e = _exp(bot)
        if not e:
            return "♾ Unlimited"
        d = e - datetime.now()
        if d.total_seconds() <= 0:
            return "⛔ Expired (" + e.strftime("%d %b %Y %H:%M") + ")"
        return f"{d.days}d {d.seconds // 3600}h left (till {e.strftime('%d %b %Y %H:%M')})"

    def _left_short(bot):
        e = _exp(bot)
        if not e:
            return "∞"
        d = e - datetime.now()
        if d.total_seconds() <= 0:
            return "expired"
        return f"{d.days}d" if d.days else f"{d.seconds // 3600}h"

    def _parse_days(raw):
        s = (raw or "").strip().lower()
        if s in ("0", "unlimited", "lifetime", "forever"):
            return 0
        if not s.isdigit():
            raise ValueError("Validity sirf din (number) me bhejo, jaise 30. Unlimited ke liye 0.")
        n = int(s)
        if n > MAX_VALIDITY_DAYS:
            raise ValueError(f"Validity {MAX_VALIDITY_DAYS} din se zyada nahi ho sakti.")
        return n

    def _apply_validity(bot, days, extend=False):
        if days == 0:
            bot["expires_at"] = None
        else:
            base = datetime.now()
            cur = _exp(bot)
            if extend and cur and cur > base:
                base = cur
            bot["expires_at"] = (base + timedelta(days=days)).isoformat(timespec="seconds")
        bot["expired"] = False
        bot["warned"] = False

    def _client_bots(uid):
        return [b for b in cfg.get("managed_bots", []) if uid in b.get("admin_ids", [])]

    def _blabel(bot):
        return bot.get("nickname") or "@" + (bot.get("username") or bot["id"])

    def _bname(bot):
        user = "@" + (bot.get("username") or bot["id"])
        return f"{bot['nickname']} ({user})" if bot.get("nickname") else user

    def _slug_link(bot):
        if not bot.get("slug"):
            bot["slug"] = hashlib.sha1(os.urandom(8)).hexdigest()[:6]
            save_cfg()
        b = public_base()
        return f"{b}/s/{bot['slug']}" if b else ""

    def _parse_nick(raw):
        v = " ".join((raw or "").split())
        if v in ("-", ""):
            return ""
        if len(v) > 40:
            raise ValueError("Nickname 40 characters se chhota rakho.")
        return v

    def _parse_validity_edit(raw):
        s_ = (raw or "").strip().lower().replace(" ", "")
        if s_ in ("0", "unlimited", "lifetime", "forever"):
            return ("unl", 0)
        op = "add"
        if s_[:1] == "+":
            s_ = s_[1:]
        elif s_[:1] == "-":
            op, s_ = "sub", s_[1:]
        elif s_[:1] == "=":
            op, s_ = "set", s_[1:]
        if not s_.isdigit() or int(s_) > MAX_VALIDITY_DAYS:
            raise ValueError("Format: <code>30</code> (30 din badhao), <code>-5</code> (5 din kam), "
                             "<code>=45</code> (aaj se 45 din), <code>0</code> (unlimited).")
        n = int(s_)
        if op == "set" and n == 0:
            return ("unl", 0)
        return (op, n)

    def _edit_validity(bot, op, n):
        now = datetime.now()
        cur = _exp(bot)
        iso = lambda d: d.isoformat(timespec="seconds")
        if op == "unl":
            bot["expires_at"] = None
        elif op == "set":
            bot["expires_at"] = iso(now + timedelta(days=n))
        elif op == "add":
            bot["expires_at"] = iso((cur if cur and cur > now else now) + timedelta(days=n))
        else:  # sub
            if not cur:
                raise ValueError("Unlimited bot se din kam nahi ho sakte. <code>=N</code> bhejke nayi validity set karo.")
            bot["expires_at"] = iso(cur - timedelta(days=n))
        bot["expired"] = False
        bot["warned"] = False

    def _after_validity(bot):
        """Validity badalne ke baad: save, bot resume (agar expiry se band hua tha), admins ko batao."""
        resume = bot.get("resume_on_renew")
        if not _is_expired(bot):
            bot.pop("resume_on_renew", None)
        save_cfg()
        started = bool(resume and not _is_expired(bot) and _start_managed(bot))
        note = "📅 Validity: " + _left_text(bot)
        _notify_admins(bot, f"✅ {html.escape(_bname(bot))} — " + html.escape(note))
        return note, started

    # ----- button colors (per bot) -----
    def _colors_path(bid):
        return os.path.join(_bot_dir(bid), "button_colors.json")

    def _sbtn(text, cb, style=None):
        try:
            if style:
                return types.InlineKeyboardButton(text, callback_data=cb, style=style)
        except TypeError:
            pass
        return types.InlineKeyboardButton(text, callback_data=cb)

    def _colors_menu(chat_id, message_id, bid):
        cur = bc_read(_colors_path(bid))
        kb = types.InlineKeyboardMarkup(row_width=1)
        for cat, label in BTN_CATS:
            v = cur[cat]
            kb.add(_sbtn(f"{BTN_ICON[v]} {label}: {BTN_NAME[v]}", f"x:setcolor:{bid}:{cat}", None if v == "none" else v))
        kb.add(_sbtn("♻️ Reset (default colors)", f"x:setcolor:{bid}:reset"))
        kb.add(_sbtn("🔙 Back", f"x:open:{bid}"))
        body = ("🎨 <b>BUTTON COLORS</b>\n\nHar group par tap karo: Blue → Green → Red → Default. "
                "Neeche ke buttons usi color me dikh rahe hain (preview). Bot ke buttons par kuch second me lag jata hai.\n\n"
                "Telegram 3 colors deta hai: 🔵 Blue, 🟢 Green, 🔴 Red (+ ⚪ default).")
        try:
            mgr.edit_message_text(body, chat_id, message_id, reply_markup=kb)
        except Exception:
            mgr.send_message(chat_id, body, reply_markup=kb)

    def _notify_admins(bot, text):
        sent = 0
        for a in bot.get("admin_ids", []):
            try:
                mgr.send_message(a, text)
                sent += 1
            except Exception:
                pass
        return sent

    # ----- process control -----
    def _start_managed(bot):
        import subprocess
        bid = bot["id"]
        if _child_running(bid):
            return True
        if _is_expired(bot):
            return False
        if not bot.get("token") or not bot.get("admin_ids"):
            return False
        folder = _bot_dir(bid)
        log_path = os.path.join(folder, "bot.log")
        env = os.environ.copy()
        env.update({
            "BOT_ROLE": "worker",
            "BOT_TOKEN": bot["token"],
            "ADMIN_IDS": ",".join(str(x) for x in bot["admin_ids"]),
            "DATABASE_PATH": os.path.join(folder, "bot_database.db"),
            "PORT": "0",
            "ALLOW_CLONING": "0",
            "MANAGED_BOT_ID": bid,
            "MANAGER_USERNAME": meta.get("mgr") or "",
            "BUTTON_COLORS_FILE": _colors_path(bid),
            "REMINDER_FILE": REMINDER_FILE,
        })
        log_file = open(log_path, "ab")
        try:
            proc = subprocess.Popen([sys.executable, SELF], env=env, cwd=BASE,
                                    stdout=log_file, stderr=log_file, start_new_session=True)
            multi_children[bid] = proc
            bot["desired_running"] = True
            save_cfg()
            return True
        except Exception:
            log_file.close()
            raise

    def _stop_managed(bot, persist=True):
        bid = bot["id"]
        proc = multi_children.get(bid)
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(10)
            except Exception:
                proc.kill()
        multi_children.pop(bid, None)
        if persist:
            bot["desired_running"] = False
            save_cfg()

    def _restart_managed(bot):
        _stop_managed(bot, persist=False)
        return _start_managed(bot)

    # ----- per-bot backups (client panel: Backup Now / Restore / Download DB) -----
    def _bot_db(bid):
        return os.path.join(_bot_dir(bid), "bot_database.db")

    def _bk_dir(bid):
        p = os.path.join(_bot_dir(bid), "backups")
        os.makedirs(p, exist_ok=True)
        return p

    def _bk_list(bid):
        return sorted((f for f in os.listdir(_bk_dir(bid)) if f.endswith(".db")), reverse=True)

    def _snap_bot(bid, tag="manual"):
        src_path = _bot_db(bid)
        if not os.path.exists(src_path):
            return None
        dst = os.path.join(_bk_dir(bid), f"bot_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{tag}.db")
        src = sqlite3.connect(src_path)
        out = sqlite3.connect(dst)
        try:
            src.backup(out)
        finally:
            out.close()
            src.close()
        for old in _bk_list(bid)[KEEP_BACKUPS:]:
            try:
                os.remove(os.path.join(_bk_dir(bid), old))
            except OSError:
                pass
        return dst

    def _restore_bot(bot, fname):
        bid = bot["id"]
        path = os.path.join(_bk_dir(bid), os.path.basename(fname))
        if not os.path.exists(path) or not valid_sqlite(path):
            return False
        was = _child_running(bid) or bot.get("desired_running")
        _stop_managed(bot, persist=False)
        _snap_bot(bid, "pre_restore")
        for ext in ("", "-wal", "-shm"):
            if os.path.exists(_bot_db(bid) + ext):
                os.remove(_bot_db(bid) + ext)
        shutil.copy2(path, _bot_db(bid))
        if was:
            _start_managed(bot)
        return True

    def _mask_token(tok):
        return (tok[:10] + "…" + tok[-4:]) if tok else "not set"

    # ----- screens -----
    def _multi_home(chat_id, message_id, uid):
        owner = is_owner(uid)
        bots = cfg.get("managed_bots", []) if owner else _client_bots(uid)
        kb = types.InlineKeyboardMarkup(row_width=1)
        if owner:
            kb.add(types.InlineKeyboardButton("➕ Create New Bot", callback_data="x:create"))
        for b in bots:
            status = "🟢" if _child_running(b["id"]) else "🔴"
            kb.add(types.InlineKeyboardButton(
                f"{status} {_blabel(b)} • {_left_short(b)}", callback_data=f"x:open:{b['id']}"))
        if owner:
            kb.add(types.InlineKeyboardButton("🔙 Main Manager", callback_data="m:status"))
            body = ("🤖 <b>MULTI-BOT MANAGER</b>\n\n"
                    f"Managed bots: <b>{len(bots)}</b>\n"
                    "Har bot ka alag database, admin list, validity aur process hai.")
        else:
            body = ("🤖 <b>MY BOTS</b>\n\n"
                    + ("Apna bot chuno:" if bots else "Aapke naam par abhi koi bot nahi hai."))
        if message_id:
            try:
                mgr.edit_message_text(body, chat_id, message_id, reply_markup=kb)
                return
            except Exception:
                pass
        mgr.send_message(chat_id, body, reply_markup=kb)

    def _bot_view(bot, owner):
        bid = bot["id"]
        running = _child_running(bid)
        admins = ", ".join(str(x) for x in bot.get("admin_ids", [])) or "none"
        B = types.InlineKeyboardButton
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(B("🔑 Set / Change Token", callback_data=f"x:token:{bid}"),
               B("👤 Admin IDs", callback_data=f"x:admins:{bid}"))
        kb.add(B("🟢 BOT ON", callback_data=f"x:start:{bid}"),
               B("🔴 BOT OFF", callback_data=f"x:stop:{bid}"),
               B("🔄 Restart", callback_data=f"x:restart:{bid}"),
               B("📜 Logs", callback_data=f"x:logs:{bid}"))
        kb.add(B("💾 Backup Now", callback_data=f"x:bk:{bid}"),
               B("♻️ Restore", callback_data=f"x:bklist:{bid}"))
        kb.add(B("🎨 Button Colors", callback_data=f"x:colors:{bid}"),
               B("🔗 Short Link", callback_data=f"x:link:{bid}"))
        kb.add(B("📥 Download DB", callback_data=f"x:getdb:{bid}"),
               B("🔃 Refresh", callback_data=f"x:refresh:{bid}"))
        if owner:
            kb.add(B("📅 Validity", callback_data=f"x:val:{bid}"),
                   B("✏️ Nickname", callback_data=f"x:nick:{bid}"))
            kb.add(B("🗑 Delete Bot", callback_data=f"x:delete:{bid}"))
        kb.add(B("🔙 Bot List", callback_data="x:list"))
        link = _slug_link(bot)
        try:
            nbk = len(_bk_list(bid))
        except OSError:
            nbk = 0
        body = (f"🛠 <b>BOT MANAGER</b> — {html.escape(_bname(bot))}\n\n"
                f"Real bot: {'🟢 ON' if running else '🔴 OFF'}\n"
                f"Token: <code>{html.escape(_mask_token(bot.get('token')))}</code>\n"
                f"Admins: <code>{html.escape(admins)}</code>\n"
                f"📅 Validity: {html.escape(_left_text(bot))}\n"
                + (f"Short link: <code>{html.escape(link)}</code>\n" if link else "")
                + f"Backups: {nbk}")
        if owner:
            body += "\n\nIs bot ka apna worker panel hai. Isme Create Bot permission disabled hai."
        return body, kb

    def _validity_menu(chat_id, message_id, bot):
        bid = bot["id"]
        kb = types.InlineKeyboardMarkup(row_width=4)
        kb.add(*[types.InlineKeyboardButton(f"+{n}d", callback_data=f"x:vq:{bid}:+{n}") for n in (7, 30, 90, 365)])
        kb.add(*[types.InlineKeyboardButton(f"-{n}d", callback_data=f"x:vq:{bid}:-{n}") for n in (7, 30)])
        kb.add(types.InlineKeyboardButton("♾ Unlimited", callback_data=f"x:vq:{bid}:0"),
               types.InlineKeyboardButton("✏️ Custom", callback_data=f"x:vcustom:{bid}"), row_width=2)
        kb.add(types.InlineKeyboardButton("🔙 Back", callback_data=f"x:open:{bid}"), row_width=1)
        body = (f"📅 <b>VALIDITY</b> — {html.escape(_bname(bot))}\n\nAbhi: {html.escape(_left_text(bot))}\n\n"
                "Quick buttons se badlo ya ✏️ Custom dabao.")
        try:
            mgr.edit_message_text(body, chat_id, message_id, reply_markup=kb)
        except Exception:
            mgr.send_message(chat_id, body, reply_markup=kb)

    def _bot_menu(chat_id, message_id, bot, owner):
        body, kb = _bot_view(bot, owner)
        try:
            mgr.edit_message_text(body, chat_id, message_id, reply_markup=kb)
        except Exception:
            mgr.send_message(chat_id, body, reply_markup=kb)

    def _welcome_client(bot):
        """Bot ke har admin ko Bot Manager ka limited panel bhejo. Returns (sent_ids, failed_ids)."""
        body, kb = _bot_view(bot, False)
        body = "🎉 <b>Aapka bot ready hai!</b>\n\n" + body + "\n\nYahin se apna bot Start / Stop / Restart kar sakte ho."
        sent, failed = [], []
        for a in bot.get("admin_ids", []):
            try:
                if a <= 0:
                    raise ValueError("group id")
                mgr.send_message(a, body, reply_markup=kb)
                sent.append(a)
            except Exception:
                failed.append(a)
        return sent, failed

    def _parse_admin_ids(raw):
        vals = []
        for item in raw.replace(" ", "").split(","):
            if not item:
                continue
            if not item.lstrip("-").isdigit():
                raise ValueError("Admin IDs sirf numbers hone chahiye; multiple IDs comma se alag karo.")
            val = int(item)
            if val not in vals:
                vals.append(val)
        if not vals:
            raise ValueError("Kam se kam ek Admin ID zaroori hai.")
        return vals

    @mgr.message_handler(commands=["bots"])
    def cmd_bots(m):
        uid = m.from_user.id
        if is_owner(uid) or _client_bots(uid):
            _multi_home(m.chat.id, None, uid)

    @mgr.callback_query_handler(func=lambda c: c.data.startswith("x:"))
    def on_multi_cb(c):
        uid, cid, mid = c.from_user.id, c.message.chat.id, c.message.message_id
        owner = is_owner(uid)
        parts = c.data.split(":")
        act = parts[1] if len(parts) > 1 else ""
        bid = parts[2] if len(parts) > 2 else ""
        if not owner:
            # Client: sirf apne bot par, sirf limited actions. Create/Delete/Token/Admins/Extend = owner only.
            b0 = _find_bot(bid) if bid else None
            if act not in CLIENT_ACTS or (act != "list" and not (b0 and uid in b0.get("admin_ids", []))):
                return mgr.answer_callback_query(c.id, "Not allowed")
        mgr.answer_callback_query(c.id)
        if act == "list":
            _multi_home(cid, mid, uid)
            return
        if act == "create":
            multi_state[uid] = {"mode": "create_token"}
            mgr.send_message(cid, "➕ <b>Naya Bot (1/4)</b>\n\nNaye Telegram Bot ka <b>token</b> bhejo. Token message automatically delete kar diya jayega.")
            return
        bot = _find_bot(bid)
        if not bot:
            mgr.send_message(cid, "❌ Bot record nahi mila.")
            return
        if act == "open":
            _bot_menu(cid, mid, bot, owner)
        elif act == "start":
            if _is_expired(bot):
                mgr.send_message(cid, "⛔ Is bot ki validity khatam ho gayi hai. Renew ke liye owner se contact karo.")
            else:
                ok = _start_managed(bot)
                mgr.send_message(cid, "🟢 Bot start command bhej diya." if ok else "❌ Token/Admin IDs check karo.")
            _bot_menu(cid, mid, bot, owner)
        elif act == "stop":
            _stop_managed(bot)
            _bot_menu(cid, mid, bot, owner)
        elif act == "restart":
            if _is_expired(bot):
                mgr.send_message(cid, "⛔ Is bot ki validity khatam ho gayi hai. Renew ke liye owner se contact karo.")
            else:
                ok = _restart_managed(bot)
                mgr.send_message(cid, "🔄 Restart command bhej diya." if ok else "❌ Bot restart nahi hua.")
            _bot_menu(cid, mid, bot, owner)
        elif act == "logs":
            path = os.path.join(_bot_dir(bid), "bot.log")
            lines = []
            if os.path.exists(path):
                with open(path, "rb") as f:
                    lines = f.read()[-3000:].decode("utf-8", "ignore").splitlines()[-25:]
            mgr.send_message(cid, "<pre>" + html.escape("\n".join(lines) or "No logs") + "</pre>")
        elif act == "admins":
            ids = bot.get("admin_ids", [])
            kb = types.InlineKeyboardMarkup(row_width=1)
            for admin_id in ids:
                kb.add(types.InlineKeyboardButton(f"❌ Remove {admin_id}", callback_data=f"x:rmadmin:{bid}:{admin_id}"))
            kb.add(types.InlineKeyboardButton("➕ Add Admin ID", callback_data=f"x:addadmin:{bid}"),
                   types.InlineKeyboardButton("✏️ Replace Admin IDs", callback_data=f"x:replaceadmins:{bid}"),
                   types.InlineKeyboardButton("🔙 Back", callback_data=f"x:open:{bid}"))
            mgr.edit_message_text("👤 <b>Admin IDs</b>\n" + "\n".join(f"• <code>{a}</code>" for a in ids),
                                  cid, mid, reply_markup=kb)
        elif act == "addadmin":
            multi_state[uid] = {"mode": "add_admin", "bot_id": bid}
            mgr.send_message(cid, "Naya Admin ID bhejo (sirf numeric Telegram ID).")
        elif act == "replaceadmins":
            multi_state[uid] = {"mode": "replace_admins", "bot_id": bid}
            mgr.send_message(cid, "Naye Admin IDs bhejo. Multiple IDs comma se alag karo.")
        elif act == "rmadmin":
            target = int(parts[3]) if len(parts) > 3 and parts[3].lstrip("-").isdigit() else 0
            if len(bot.get("admin_ids", [])) <= 1:
                mgr.send_message(cid, "❌ Last admin remove nahi kar sakte.")
            elif target in bot["admin_ids"]:
                bot["admin_ids"].remove(target)
                save_cfg()
                if bot.get("desired_running"):
                    _restart_managed(bot)
            _bot_menu(cid, mid, bot, owner)
        elif act == "token":
            multi_state[uid] = {"mode": "edit_token", "bot_id": bid}
            mgr.send_message(cid, "Naya Bot Token bhejo. Message delete kar diya jayega.\n\n"
                                  "⚠️ Token badalne par purani videos/photos (file_id) naye bot me dobara upload karni pad sakti hain.")
        elif act == "colors":
            _colors_menu(cid, mid, bid)
        elif act == "setcolor":
            cat = parts[3] if len(parts) > 3 else ""
            path = _colors_path(bid)
            cur = bc_read(path)
            if cat == "reset":
                cur = dict(BTN_DEFAULTS)
            elif cat in cur:
                cur[cat] = BTN_VALUES[(BTN_VALUES.index(cur[cat]) + 1) % len(BTN_VALUES)]
            bc_write(path, cur)
            _colors_menu(cid, mid, bid)
        elif act == "refresh":
            _bot_menu(cid, mid, bot, owner)
        elif act == "link":
            link = _slug_link(bot)
            mgr.send_message(cid, ("🔗 <b>Short link</b>\n<code>" + html.escape(link) + "</code>") if link else
                             "🔗 Short link abhi available nahi (owner ko Public URL set karna hoga).",
                             disable_web_page_preview=True)
        elif act == "bk":
            try:
                p_ = _snap_bot(bid, "manual")
            except Exception as e:
                p_ = None
                print("bot backup:", e)
            mgr.send_message(cid, ("💾 Backup ban gaya: <code>" + html.escape(os.path.basename(p_)) + "</code>") if p_ else
                             "❌ DB abhi bana nahi (bot ek baar ON karo).")
            _bot_menu(cid, mid, bot, owner)
        elif act == "bklist":
            files = _bk_list(bid)[:8]
            kb = types.InlineKeyboardMarkup(row_width=1)
            for f_ in files:
                kb.add(types.InlineKeyboardButton("♻️ " + f_[4:-3], callback_data=f"x:bkr:{bid}:{f_}"))
            kb.add(types.InlineKeyboardButton("🔙 Back", callback_data=f"x:open:{bid}"))
            mgr.edit_message_text("♻️ <b>RESTORE</b>\n\nJis backup par wapas jana hai wo dabao. "
                                  "Abhi ka data restore se pehle apne aap save ho jata hai." if files else
                                  "♻️ Abhi koi backup nahi hai. Pehle 💾 Backup Now dabao.",
                                  cid, mid, reply_markup=kb)
        elif act == "bkr":
            fname = parts[3] if len(parts) > 3 else ""
            if fname in _bk_list(bid) and _restore_bot(bot, fname):
                mgr.send_message(cid, "✅ Restore ho gaya: <code>" + html.escape(fname) + "</code>")
            else:
                mgr.send_message(cid, "❌ Restore nahi hua (backup nahi mila ya kharab hai).")
            _bot_menu(cid, mid, bot, owner)
        elif act == "getdb":
            try:
                p_ = _snap_bot(bid, "download")
            except Exception:
                p_ = None
            if p_:
                with open(p_, "rb") as f_:
                    mgr.send_document(cid, f_, caption="📥 Database — " + _bname(bot))
            else:
                mgr.send_message(cid, "❌ DB abhi bana nahi (bot ek baar ON karo).")
        elif act == "val":
            _validity_menu(cid, mid, bot)
        elif act == "vq":
            try:
                op, n = _parse_validity_edit(parts[3] if len(parts) > 3 else "")
                _edit_validity(bot, op, n)
            except ValueError as e:
                mgr.send_message(cid, f"❌ {e}")
            else:
                note, started = _after_validity(bot)
                if started:
                    mgr.send_message(cid, "🟢 Bot dobara ON kar diya.")
            _validity_menu(cid, mid, bot)
        elif act == "vcustom":
            multi_state[uid] = {"mode": "extend", "bot_id": bid}
            mgr.send_message(cid, f"📅 Abhi: {html.escape(_left_text(bot))}\n\nBhejo:\n<code>30</code> → 30 din badhao\n<code>-5</code> → 5 din kam\n<code>=45</code> → aaj se 45 din\n<code>0</code> → unlimited")
        elif act == "nick":
            multi_state[uid] = {"mode": "nick", "bot_id": bid}
            mgr.send_message(cid, f"✏️ Is bot ka naya <b>nickname</b> bhejo (max 40 chars). Hatane ke liye <code>-</code> bhejo.\nAbhi: {html.escape(bot.get('nickname') or '—')}")
        elif act == "delete":
            mgr.send_message(cid, "Delete confirm karne ke liye neeche button dabayein.",
                reply_markup=types.InlineKeyboardMarkup().add(
                    types.InlineKeyboardButton("⚠️ Confirm Delete", callback_data=f"x:confirmdelete:{bid}"),
                    types.InlineKeyboardButton("Cancel", callback_data=f"x:open:{bid}")))
        elif act == "confirmdelete":
            _stop_managed(bot)
            cfg["managed_bots"] = [b for b in cfg.get("managed_bots", []) if b["id"] != bid]
            save_cfg()
            mgr.send_message(cid, "🗑 Bot manager list se delete ho gaya. Bot ka data folder backup ke liye disk par rakha gaya hai.")
            _multi_home(cid, None, uid)

    @mgr.message_handler(func=lambda m: m.from_user.id in multi_state and not (m.text or "").startswith("/"),
                         content_types=["text"])
    def on_multi_input(m):
        uid = m.from_user.id
        item = multi_state.get(uid) or {}
        mode = item.get("mode")
        value = (m.text or "").strip()
        if not is_owner(uid):
            # Client: sirf apne bot ka token / admin IDs. Baaki sab owner only.
            b_ = _find_bot(item.get("bot_id"))
            if mode not in ("edit_token", "add_admin", "replace_admins") or not (b_ and uid in b_.get("admin_ids", [])):
                multi_state.pop(uid, None)
                return

        # ---- step 1: token (create / change) ----
        if mode in ("create_token", "edit_token"):
            try:
                mgr.delete_message(m.chat.id, m.message_id)
            except Exception:
                pass
            used = (value == cfg.get("manager_token") or value == cfg.get("bot_token") or any(
                b.get("token") == value for b in cfg.get("managed_bots", [])
                if not (mode == "edit_token" and b.get("id") == item.get("bot_id"))))
            if used:
                return mgr.send_message(m.chat.id, "❌ Ye token pehle se use me hai (manager / main bot / koi aur managed bot). Alag token bhejo.")
            try:
                me = telebot.TeleBot(value).get_me()
            except Exception:
                return mgr.send_message(m.chat.id, "❌ Token invalid hai. Dobara sahi token bhejo.")
            if mode == "create_token":
                multi_state[uid] = {"mode": "create_nick", "token": value, "username": me.username}
                return mgr.send_message(m.chat.id, f"✅ @{html.escape(me.username or 'bot')} verify ho gaya.\n\n➕ <b>Naya Bot (2/4)</b>\nIs bot ka <b>nickname</b> bhejo jisse aapko yaad rahe (jaise client ya project ka naam). Skip: <code>-</code>")
            bot = _find_bot(item["bot_id"])
            if not bot:
                multi_state.pop(uid, None)
                return mgr.send_message(m.chat.id, "Bot record nahi mila.")
            bot["token"] = value
            bot["username"] = me.username
            save_cfg()
            if bot.get("desired_running"):
                _restart_managed(bot)
            multi_state.pop(uid, None)
            return mgr.send_message(m.chat.id, "✅ Token update ho gaya.")

        # ---- step 2: nickname ----
        if mode == "create_nick":
            try:
                nick = _parse_nick(value)
            except ValueError as e:
                return mgr.send_message(m.chat.id, f"❌ {e}")
            multi_state[uid] = {"mode": "create_admins", "token": item["token"],
                                "username": item["username"], "nickname": nick}
            return mgr.send_message(m.chat.id, "➕ <b>Naya Bot (3/4)</b>\nAb is bot ke <b>Admin ID</b> bhejo. Multiple IDs comma se alag kar sakte ho.")

        # ---- nickname edit ----
        if mode == "nick":
            bot = _find_bot(item.get("bot_id"))
            if not bot:
                multi_state.pop(uid, None)
                return mgr.send_message(m.chat.id, "Bot record nahi mila.")
            try:
                bot["nickname"] = _parse_nick(value)
            except ValueError as e:
                return mgr.send_message(m.chat.id, f"❌ {e}")
            save_cfg()
            multi_state.pop(uid, None)
            return mgr.send_message(m.chat.id, "✅ Nickname update: <b>" + html.escape(_bname(bot)) + "</b>")

        # ---- step 3: admin ids ----
        if mode == "create_admins":
            try:
                admins = _parse_admin_ids(value)
            except ValueError as e:
                return mgr.send_message(m.chat.id, f"❌ {e}")
            multi_state[uid] = {"mode": "create_validity", "token": item["token"],
                                "username": item["username"], "nickname": item.get("nickname", ""), "admins": admins}
            return mgr.send_message(m.chat.id, "✅ Admin IDs: <code>" + html.escape(", ".join(map(str, admins))) + "</code>\n\n"
                                    "➕ <b>Naya Bot (4/4)</b>\nIs bot ki <b>validity</b> kitne din ki hogi? (number bhejo, jaise 30)\nUnlimited ke liye <code>0</code> bhejo.")

        # ---- step 3: validity -> bot create ----
        if mode == "create_validity":
            try:
                days = _parse_days(value)
            except ValueError as e:
                return mgr.send_message(m.chat.id, f"❌ {e}")
            token, username, admins = item["token"], item["username"], item["admins"]
            bid = hashlib.sha1((username + str(time.time())).encode()).hexdigest()[:10]
            bot = {"id": bid, "username": username, "nickname": item.get("nickname", ""), "token": token, "admin_ids": admins,
                   "desired_running": False, "created_at": datetime.now().isoformat(timespec="seconds"),
                   "created_by": uid}
            _apply_validity(bot, days)
            bot["slug"] = hashlib.sha1(os.urandom(8)).hexdigest()[:6]
            cfg.setdefault("managed_bots", []).append(bot)
            save_cfg()
            multi_state.pop(uid, None)
            started = _start_managed(bot)
            sent, failed = _welcome_client(bot)
            text = (f"✅ <b>{html.escape(_bname(bot))}</b> create ho gaya{' aur ON hai' if started else ''}.\n"
                    f"👤 Admin IDs: <code>{html.escape(', '.join(map(str, admins)))}</code>\n"
                    f"📅 Validity: {html.escape(_left_text(bot))}")
            if sent:
                text += f"\n\n📨 Bot Manager panel bhej diya: <code>{html.escape(', '.join(map(str, sent)))}</code>"
            if failed:
                link = f"https://t.me/{meta['mgr']}" if meta.get("mgr") else "Bot Manager"
                text += (f"\n\n⚠️ Ye admin abhi manager se baat nahi kar sakte: <code>{html.escape(', '.join(map(str, failed)))}</code>\n"
                         f"Inhe ye link bhejo aur /start karwao: {link}")
            mgr.send_message(m.chat.id, text, disable_web_page_preview=True)
            _multi_home(m.chat.id, None, uid)
            return

        # ---- validity edit (custom) ----
        if mode == "extend":
            bot = _find_bot(item.get("bot_id"))
            if not bot:
                multi_state.pop(uid, None)
                return mgr.send_message(m.chat.id, "Bot record nahi mila.")
            try:
                op, n = _parse_validity_edit(value)
                _edit_validity(bot, op, n)
            except ValueError as e:
                return mgr.send_message(m.chat.id, f"❌ {e}")
            multi_state.pop(uid, None)
            note, started = _after_validity(bot)
            return mgr.send_message(m.chat.id, "✅ " + html.escape(note) + ("\n🟢 Bot dobara ON kar diya." if started else ""))

        # ---- admin ids edit ----
        if mode in ("add_admin", "replace_admins"):
            bot = _find_bot(item.get("bot_id"))
            if not bot:
                multi_state.pop(uid, None)
                return mgr.send_message(m.chat.id, "Bot record nahi mila.")
            try:
                ids = _parse_admin_ids(value)
            except ValueError as e:
                return mgr.send_message(m.chat.id, f"❌ {e}")
            if mode == "add_admin":
                bot["admin_ids"] = list(dict.fromkeys(bot.get("admin_ids", []) + ids))
            else:
                bot["admin_ids"] = ids
            save_cfg()
            if bot.get("desired_running"):
                _restart_managed(bot)
            multi_state.pop(uid, None)
            return mgr.send_message(m.chat.id, "✅ Admin IDs update ho gaye. Bot restart bhi kar diya gaya.")

    def _expiry_tick():
        """Validity khatam hote hi bot band; 1 din pehle warning."""
        now = datetime.now()
        for b in list(cfg.get("managed_bots", [])):
            e = _exp(b)
            if not e:
                continue
            name = html.escape(_bname(b))
            if now >= e:
                if b.get("desired_running") or _child_running(b["id"]):
                    b["resume_on_renew"] = True
                    _stop_managed(b)
                if not b.get("expired"):
                    b["expired"] = True
                    save_cfg()
                    msg = f"⛔ <b>{name}</b> ki validity khatam ho gayi. Bot band kar diya gaya."
                    notify(msg)
                    _notify_admins(b, msg + "\nRenew ke liye owner se contact karo.")
            elif (e - now) <= timedelta(days=1) and not b.get("warned"):
                b["warned"] = True
                save_cfg()
                msg = f"⏳ <b>{name}</b> ki validity {html.escape(_left_text(b))} — jaldi renew karao."
                notify(msg)
                _notify_admins(b, msg)

    def multi_watchdog():
        last_bk = [time.time()]
        while True:
            time.sleep(20)
            if time.time() - last_bk[0] >= BACKUP_MINUTES * 60:
                last_bk[0] = time.time()
                for b in list(cfg.get("managed_bots", [])):
                    try:
                        _snap_bot(b["id"], "auto")
                    except Exception as e:
                        print("auto backup:", e)
            try:
                _expiry_tick()
            except Exception as e:
                print("expiry:", e)
            for b in list(cfg.get("managed_bots", [])):
                try:
                    if b.get("desired_running") and not _child_running(b["id"]):
                        _start_managed(b)
                except Exception as e:
                    print("multi watchdog:", e)

    # ---------- UI ----------
    state = {}

    def panel_kb():
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(types.InlineKeyboardButton("🔑 Set / Change Token", callback_data="m:token"),
               types.InlineKeyboardButton("👤 Admin IDs", callback_data="m:admins"))
        kb.add(types.InlineKeyboardButton("🟢 BOT ON", callback_data="m:start"),
               types.InlineKeyboardButton("🔴 BOT OFF", callback_data="m:stop"),
               types.InlineKeyboardButton("🔄 Restart", callback_data="m:restart"),
               types.InlineKeyboardButton("📜 Logs", callback_data="m:logs"))
        kb.add(types.InlineKeyboardButton("💾 Backup Now", callback_data="m:backup"),
               types.InlineKeyboardButton("♻️ Restore", callback_data="m:backups"))
        kb.add(types.InlineKeyboardButton("🤖 Multi-Bot Manager", callback_data="x:list"),
               types.InlineKeyboardButton("✨ Premium Emoji", callback_data="m:emoji"))
        kb.add(types.InlineKeyboardButton("🎨 Button Colors", callback_data="m:colors"),
               types.InlineKeyboardButton("⏰ Reminder", callback_data="m:rem"))
        kb.add(types.InlineKeyboardButton("🔗 Short Link", callback_data="m:link"))
        kb.add(types.InlineKeyboardButton("🖼 Media Backup", callback_data="m:mediabk"),
               types.InlineKeyboardButton("🔁 Media Restore", callback_data="m:mediafix"))
        kb.add(types.InlineKeyboardButton("📥 Download DB", callback_data="m:getdb"),
               types.InlineKeyboardButton("🔃 Refresh", callback_data="m:status"))
        return kb

    def status_text():
        tok = cfg["bot_token"]
        masked = (tok[:10] + "…" + tok[-4:]) if tok else "not set (Set / Change Token dabao)"
        bk = list_backups()
        _sb = short_base()
        link_line = (f"Short link: <code>{_sb}</code>\n" if _sb else
                     (f"Short link: <code>https://t.me/{meta['mgr']}?start=go</code>\n" if meta.get("mgr") else ""))
        try:
            _mf = load_manifest()
            media_line = f"Media saved: {len({e['file'] for e in _mf.values() if _have_file(e)})} files\n"
        except Exception:
            media_line = ""
        return (
            "🛠 <b>BOT MANAGER</b>\n\n"
            f"Real bot: {'🟢 ON' if child.running() else '🔴 OFF'}\n"
            f"Token: <code>{masked}</code>\n"
            f"Admins: <code>{', '.join(map(str, cfg['admin_ids'])) or 'none'}</code>\n"
            + media_line
            + link_line
            + f"Backups: {len(bk)}" + (f" (last: {bk[0][4:19]})" if bk else "")
        )

    def show_panel(chat_id, msg_id=None):
        text = status_text()
        if msg_id:
            try:
                mgr.edit_message_text(text, chat_id, msg_id, reply_markup=panel_kb())
                return
            except Exception:
                pass
        mgr.send_message(chat_id, text, reply_markup=panel_kb())

    def back_kb():
        return types.InlineKeyboardMarkup().add(types.InlineKeyboardButton("🔙 Back", callback_data="m:status"))

    def main_colors_menu(chat_id, msg_id):
        cur = bc_read(BTN_COLORS_FILE)
        kb = types.InlineKeyboardMarkup(row_width=1)
        for cat, label in BTN_CATS:
            v = cur[cat]
            try:
                b_ = types.InlineKeyboardButton(f"{BTN_ICON[v]} {label}: {BTN_NAME[v]}", callback_data=f"m:setcolor:{cat}", **({"style": v} if v != "none" else {}))
            except TypeError:
                b_ = types.InlineKeyboardButton(f"{BTN_ICON[v]} {label}: {BTN_NAME[v]}", callback_data=f"m:setcolor:{cat}")
            kb.add(b_)
        kb.add(types.InlineKeyboardButton("♻️ Reset (default colors)", callback_data="m:setcolor:reset"))
        kb.add(types.InlineKeyboardButton("🔙 Back", callback_data="m:status"))
        mgr.edit_message_text("🎨 <b>BUTTON COLORS (main bot)</b>\n\nHar group par tap karo: Blue → Green → Red → Default. Bot ke buttons par kuch second me lag jata hai.",
                              chat_id, msg_id, reply_markup=kb)

    def emoji_menu(chat_id, msg_id=None):
        mp = pe_load(force=True)
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(types.InlineKeyboardButton("➕ Add Premium Emoji", callback_data="m:emojiadd"))
        rm = [types.InlineKeyboardButton(f"{ch} Remove", callback_data=f"m:emojirm:{ch}") for ch in list(mp)[:40]]
        if rm:
            kb.add(*rm)
            kb.add(types.InlineKeyboardButton("🗑 Clear All", callback_data="m:emojiclear"))
        kb.add(types.InlineKeyboardButton("🔙 Back", callback_data="m:status"))
        body = ("✨ <b>PREMIUM EMOJI</b>\n\n"
                f"Set: <b>{len(mp)}</b> " + (" ".join(mp) if mp else "(abhi koi nahi)") + "\n\n"
                "➕ dabao aur ek message me jo <b>premium emoji</b> lagane hain wo bhejo (kai saath bhej sakte ho).\n"
                "Us emoji ka normal rup manager + saare bots ke text aur inline buttons me premium ban jayega. "
                "Button me wo tabhi icon banta hai jab emoji button text ke <b>shuru</b> me ho.\n\n"
                "Agar premium na dikhe: Telegram ke rule se bot owner ke paas Telegram Premium hona chahiye "
                "(ya bot ke Fragment usernames) — tab tak normal emoji dikhta hai.")
        if msg_id:
            try:
                mgr.edit_message_text(body, chat_id, msg_id, reply_markup=kb)
                return
            except Exception:
                pass
        mgr.send_message(chat_id, body, reply_markup=kb)

    def rem_menu(chat_id, msg_id=None):
        c = rem_read()
        nbots = len(cfg.get("managed_bots", [])) + (1 if cfg.get("bot_token") else 0)
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(types.InlineKeyboardButton("✏️ Edit Message", callback_data="m:remedit"))
        kb.add(types.InlineKeyboardButton("🔴 Turn OFF" if c["enabled"] else "🟢 Turn ON", callback_data="m:remtoggle"),
               types.InlineKeyboardButton("⏱ Every: " + rem_interval_label(c["interval_min"]), callback_data="m:reminterval"))
        kb.add(types.InlineKeyboardButton("📨 Send Test (to me)", callback_data="m:remtest"),
               types.InlineKeyboardButton("♻️ Reset Text", callback_data="m:remreset"))
        kb.add(types.InlineKeyboardButton("🔙 Back", callback_data="m:status"))
        body = ("⏰ <b>REMINDER MESSAGE</b>\n\n"
                f"Status: {'🟢 ON' if c['enabled'] else '🔴 OFF'}\n"
                f"Har <b>{rem_interval_label(c['interval_min'])}</b> me, har bot ke saare members ko "
                f"(abhi {nbots} bot connected).\n"
                "Banned users aur admins ko nahi jata.\n\n"
                "<b>Current message:</b>\n" + c["html"] + "\n\n"
                "✏️ Edit dabao aur naya msg bhejo — premium emoji seedha lagake bhej sakte ho. "
                "Naya msg agle round se sab bots me lag jata hai (restart ki zarurat nahi).")
        if msg_id:
            try:
                mgr.edit_message_text(body, chat_id, msg_id, reply_markup=kb)
                return
            except Exception:
                pass
        mgr.send_message(chat_id, body, reply_markup=kb)

    @mgr.message_handler(commands=["start", "panel"])
    def cmd_start(m):
        parts = (m.text or "").split(maxsplit=1)
        payload = parts[1].strip() if len(parts) > 1 else ""
        if payload.startswith("go"):
            # public short link: t.me/<manager>?start=go  (ya go_buy_1 -> real bot ko start=buy_1)
            user = cfg.get("bot_username")
            if not user:
                return
            param = payload[3:] if payload.startswith("go_") else ""
            url = f"https://t.me/{user}" + (f"?start={param}" if param else "")
            kb = types.InlineKeyboardMarkup().add(types.InlineKeyboardButton("🚀 Open Bot", url=url))
            return mgr.send_message(m.chat.id, f"👇 <b>Tap to open @{user}</b>", reply_markup=kb)
        if is_owner(m.from_user.id):
            state.pop(m.from_user.id, None)
            show_panel(m.chat.id)
        elif _client_bots(m.from_user.id):
            mine = _client_bots(m.from_user.id)
            if len(mine) == 1:   # ek hi bot hai to uska panel seedha khule (Create Bot option nahi)
                body_, kb_ = _bot_view(mine[0], False)
                mgr.send_message(m.chat.id, body_, reply_markup=kb_)
            else:
                _multi_home(m.chat.id, None, m.from_user.id)   # client: sirf apne bot ka limited panel
        else:
            mgr.send_message(m.chat.id, "🔒 Ye private Bot Manager hai. Aapke naam par koi bot nahi hai.")

    @mgr.callback_query_handler(func=lambda c: c.data.startswith("m:"))
    def on_cb(c):
        uid, cid, mid = c.from_user.id, c.message.chat.id, c.message.message_id
        if not is_owner(uid):
            return mgr.answer_callback_query(c.id, "Not allowed")
        parts = c.data.split(":", 2)
        act = parts[1]
        arg = parts[2] if len(parts) > 2 else None
        mgr.answer_callback_query(c.id)
        state.pop(uid, None)

        if act == "status":
            show_panel(cid, mid)
        elif act == "token":
            state[uid] = "token"
            mgr.edit_message_text("🔑 Real bot ka <b>TOKEN</b> bhejo.\n\nBot turant ON ho jayega aur purana data (DB) same rahega.",
                                  cid, mid, reply_markup=back_kb())
        elif act == "admins":
            kb = types.InlineKeyboardMarkup(row_width=1)
            for a in cfg["admin_ids"]:
                kb.add(types.InlineKeyboardButton(f"❌ Remove {a}", callback_data=f"m:rmadmin:{a}"))
            kb.add(types.InlineKeyboardButton("➕ Add Admin ID", callback_data="m:addadmin"),
                   types.InlineKeyboardButton("🔙 Back", callback_data="m:status"))
            mgr.edit_message_text("👤 <b>Admin IDs</b>\n" + "\n".join(f"• <code>{a}</code>" for a in cfg["admin_ids"]),
                                  cid, mid, reply_markup=kb)
        elif act == "addadmin":
            state[uid] = "addadmin"
            mgr.edit_message_text("➕ Naya admin <b>Chat ID</b> bhejo (numbers).", cid, mid, reply_markup=back_kb())
        elif act == "rmadmin":
            a = int(arg)
            if len(cfg["admin_ids"]) <= 1:
                mgr.send_message(cid, "❌ Last admin remove nahi ho sakta")
                return
            with lock:
                snapshot("pre_admin")
                if a in cfg["admin_ids"]:
                    cfg["admin_ids"].remove(a)
                save_cfg()
                if cfg["desired_running"]:
                    child.restart()
            show_panel(cid, mid)
        elif act == "start":
            if child.start():
                mgr.send_message(cid, "🟢 Bot ON ho gaya")
            else:
                mgr.send_message(cid, "❌ Pehle token set karo (🔑 Set / Change Token)")
            show_panel(cid, mid)
        elif act == "stop":
            child.stop(persist=True)
            show_panel(cid, mid)
        elif act == "restart":
            child.restart()
            show_panel(cid, mid)
        elif act == "logs":
            lines = []
            if os.path.exists(LOG_PATH):
                with open(LOG_PATH, "rb") as f:
                    lines = f.read()[-3000:].decode("utf-8", "ignore").splitlines()[-25:]
            mgr.send_message(cid, "<pre>" + html.escape("\n".join(lines) or "no logs") + "</pre>")
        elif act == "backup":
            p = snapshot("manual")
            mgr.send_message(cid, f"💾 Saved: <code>{os.path.basename(p)}</code>" if p else "❌ DB abhi bana nahi")
        elif act == "backups":
            kb = types.InlineKeyboardMarkup(row_width=1)
            for f in list_backups()[:10]:
                kb.add(types.InlineKeyboardButton(f[4:-3], callback_data=f"m:restore:{f}"))
            kb.add(types.InlineKeyboardButton("🔙 Back", callback_data="m:status"))
            mgr.edit_message_text("♻️ Restore ke liye backup chuno\n(ya koi <b>.db</b> file yaha bhej do)", cid, mid, reply_markup=kb)
        elif act == "restore":
            path = os.path.join(BACKUPS, os.path.basename(arg))
            if os.path.exists(path) and valid_sqlite(path):
                restore_file(path)
                mgr.send_message(cid, "✅ Restore ho gaya")
            else:
                mgr.send_message(cid, "❌ Backup invalid")
            show_panel(cid, mid)
        elif act == "link":
            kb = types.InlineKeyboardMarkup(row_width=1)
            kb.add(types.InlineKeyboardButton("🌐 Set Public URL", callback_data="m:puburl"),
                   types.InlineKeyboardButton("✏️ Slug badlo", callback_data="m:slug"),
                   types.InlineKeyboardButton("🔙 Back", callback_data="m:status"))
            mgr.edit_message_text(link_text(), cid, mid, reply_markup=kb, disable_web_page_preview=True)
        elif act == "puburl":
            state[uid] = "puburl"
            mgr.edit_message_text("🌐 Apne host ka public URL bhejo.\n\nPterodactyl panel me <b>Network</b> tab ka IP:PORT, jaise <code>http://1.2.3.4:25565</code>\nya domain ho to <code>https://mydomain.com</code>.", cid, mid, reply_markup=back_kb())
        elif act == "slug":
            state[uid] = "slug"
            mgr.edit_message_text("✏️ Naya slug bhejo (3-32 chars: a-z, 0-9, _ , -).\nPurana link band ho jayega.", cid, mid, reply_markup=back_kb())
        elif act == "mediabk":
            threading.Thread(target=media_backup_job, args=(cid,), daemon=True).start()
        elif act == "mediafix":
            threading.Thread(target=media_fix_job, args=(cid,), daemon=True).start()
        elif act == "colors":
            main_colors_menu(cid, mid)
        elif act == "setcolor":
            cur = bc_read(BTN_COLORS_FILE)
            if arg == "reset":
                cur = dict(BTN_DEFAULTS)
            elif arg in cur:
                cur[arg] = BTN_VALUES[(BTN_VALUES.index(cur[arg]) + 1) % len(BTN_VALUES)]
            bc_write(BTN_COLORS_FILE, cur)
            main_colors_menu(cid, mid)
        elif act == "emoji":
            emoji_menu(cid, mid)
        elif act == "emojiadd":
            state[uid] = "emojiadd"
            mgr.edit_message_text("✨ Ab wo <b>premium emoji</b> bhejo jo lagana hai (ek ya kai ek message me).\n\nYa text me <code>✅ 5368324170671202286</code> format me emoji + custom emoji ID bhej do.",
                                  cid, mid, reply_markup=types.InlineKeyboardMarkup().add(
                                      types.InlineKeyboardButton("🔙 Back", callback_data="m:emoji")))
        elif act == "rem":
            rem_menu(cid, mid)
        elif act == "remedit":
            state[uid] = "remedit"
            mgr.edit_message_text("✏️ Naya <b>reminder message</b> bhejo.\n\nBold/italic/link aur <b>premium emoji</b> "
                                  "jaise lagane hain waise hi bhejo — wahi sab members ko jayega.",
                                  cid, mid, reply_markup=types.InlineKeyboardMarkup().add(
                                      types.InlineKeyboardButton("🔙 Back", callback_data="m:rem")))
        elif act == "remtoggle":
            c = rem_read()
            c["enabled"] = not c["enabled"]
            rem_write(c)
            rem_menu(cid, mid)
        elif act == "reminterval":
            c = rem_read()
            cur = c["interval_min"]
            nxt = next((v for v in REMINDER_INTERVALS if v > cur), REMINDER_INTERVALS[0])
            c["interval_min"] = nxt
            rem_write(c)
            rem_menu(cid, mid)
        elif act == "remreset":
            c = rem_read()
            c["html"] = REMINDER_DEFAULT_TEXT
            rem_write(c)
            rem_menu(cid, mid)
        elif act == "remtest":
            try:
                mgr.send_message(cid, rem_read()["html"])
            except Exception as e:
                mgr.send_message(cid, "❌ Test send fail: <code>" + html.escape(str(e)[:300]) + "</code>")
        elif act == "emojirm":
            mp = dict(pe_load(force=True))
            mp.pop(pe_norm(arg), None)
            pe_save(mp)
            emoji_menu(cid, mid)
        elif act == "emojiclear":
            pe_save({})
            emoji_menu(cid, mid)
        elif act == "getdb":
            p = snapshot("download")
            if p:
                with open(p, "rb") as f:
                    mgr.send_document(cid, f, caption="📥 Database")
            else:
                mgr.send_message(cid, "❌ DB abhi bana nahi (bot ek baar ON karo)")

    @mgr.message_handler(func=lambda m: is_owner(m.from_user.id) and state.get(m.from_user.id) in ("token", "addadmin", "slug", "puburl", "emojiadd", "remedit"),
                         content_types=["text"])
    def on_input(m):
        uid, mode, txt = m.from_user.id, state.get(m.from_user.id), m.text.strip()
        if mode == "token":
            try:
                mgr.delete_message(m.chat.id, m.message_id)  # token chat me na rahe
            except Exception:
                pass
            if txt == cfg["manager_token"]:
                return mgr.send_message(m.chat.id, "❌ Ye manager ka hi token hai. Real bot ka alag token do.")
            try:
                me = telebot.TeleBot(txt).get_me()
            except Exception:
                return mgr.send_message(m.chat.id, "❌ Token invalid ya kaam nahi kar raha. Dobara bhejo.")
            state.pop(uid, None)
            mgr.send_message(m.chat.id, "⏳ Media save + naye bot pe upload ho raha hai, thoda wait karo...")
            threading.Thread(target=switch_token, args=(txt, m.chat.id, me.username), daemon=True).start()
        elif mode == "emojiadd":
            units = (m.text or "").encode("utf-16-le")
            found = {}
            for e in (m.entities or []):
                if e.type == "custom_emoji" and getattr(e, "custom_emoji_id", None):
                    ch = pe_norm(units[int(e.offset) * 2:(int(e.offset) + int(e.length)) * 2].decode("utf-16-le"))
                    if ch:
                        found[ch] = str(e.custom_emoji_id)
            for line in (m.text or "").splitlines():
                mo = re.match(r"^\s*(\S+)\s+(\d{10,25})\s*$", line)
                if mo and pe_norm(mo.group(1)):
                    found[pe_norm(mo.group(1))] = mo.group(2)
            if not found:
                return mgr.send_message(m.chat.id, "❌ Isme premium emoji nahi mila. Premium emoji bhejo (ya <code>✅ 5368324170671202286</code> format).")
            mp = dict(pe_load(force=True))
            mp.update(found)
            pe_save(mp)
            state.pop(uid, None)
            mgr.send_message(m.chat.id, f"✅ {len(found)} premium emoji set: " + " ".join(found))
            emoji_menu(m.chat.id)
        elif mode == "remedit":
            h = rem_msg_to_html(m).strip()
            if not h:
                return mgr.send_message(m.chat.id, "❌ Message khali hai. Text bhejo.")
            if len(h) > 3500:
                return mgr.send_message(m.chat.id, "❌ Message bahut lamba hai. Chhota karke bhejo.")
            c = rem_read()
            c["html"] = h
            rem_write(c)
            state.pop(uid, None)
            mgr.send_message(m.chat.id, "✅ Reminder message update ho gaya. Agle round se sab bots me ye jayega.")
            rem_menu(m.chat.id)
        elif mode == "puburl":
            url = txt.rstrip("/")
            if not url.startswith(("http://", "https://")):
                url = "http://" + url
            if not re.fullmatch(r"https?://[^\s/]+", url):
                return mgr.send_message(m.chat.id, "❌ Sirf URL ya IP:PORT bhejo (path ke bina).")
            with lock:
                cfg["public_url"] = url
                save_cfg()
                if cfg["desired_running"]:
                    child.restart()
            start_short_server()
            state.pop(uid, None)
            mgr.send_message(m.chat.id, link_text(), disable_web_page_preview=True)
        elif mode == "slug":
            if not re.fullmatch(r"[A-Za-z0-9_-]{3,32}", txt):
                return mgr.send_message(m.chat.id, "❌ Sirf a-z, 0-9, _ ya - (3 se 32 chars).")
            with lock:
                cfg["short_slug"] = txt
                save_cfg()
                if cfg["desired_running"]:
                    child.restart()
            state.pop(uid, None)
            mgr.send_message(m.chat.id, link_text(), disable_web_page_preview=True)
        else:
            if not txt.lstrip("-").isdigit():
                return mgr.send_message(m.chat.id, "❌ Sirf numbers bhejo.")
            a = int(txt)
            with lock:
                if a not in cfg["admin_ids"]:
                    snapshot("pre_admin")
                    cfg["admin_ids"].append(a)
                    save_cfg()
                    if cfg["desired_running"]:
                        child.restart()
            state.pop(uid, None)
            show_panel(m.chat.id)

    @mgr.message_handler(func=lambda m: is_owner(m.from_user.id), content_types=["document"])
    def on_doc(m):
        fname = (m.document.file_name or "").lower()
        if fname.endswith(".zip") or fname.endswith(".json"):
            return restore_media_file(m)
        if not fname.endswith(".db"):
            return
        tmp = os.path.join(DATA, "upload.tmp.db")
        with open(tmp, "wb") as f:
            f.write(mgr.download_file(mgr.get_file(m.document.file_id).file_path))
        if not valid_sqlite(tmp):
            os.remove(tmp)
            return mgr.reply_to(m, "❌ Valid SQLite DB nahi hai.")
        restore_file(tmp)
        os.remove(tmp)
        mgr.reply_to(m, "✅ DB restore ho gaya, bot restart ho gaya.")

    # ---------- main ----------
    # DB gayab ho gaya (naya server) to latest backup se auto-restore
    if not os.path.exists(DB_PATH) and list_backups():
        shutil.copy2(os.path.join(BACKUPS, list_backups()[0]), DB_PATH)
    try:
        meta["mgr"] = mgr.get_me().username or ""
    except Exception as e:
        print("get_me (early):", e)
    if cfg["desired_running"]:
        child.start()
    threading.Thread(target=watchdog, daemon=True).start()
    threading.Thread(target=multi_watchdog, daemon=True).start()
    threading.Thread(target=backup_loop, daemon=True).start()
    threading.Thread(target=media_loop, daemon=True).start()
    try:
        meta["mgr"] = mgr.get_me().username or ""
        if cfg["bot_token"] and not cfg.get("bot_username"):
            cfg["bot_username"] = telebot.TeleBot(cfg["bot_token"]).get_me().username
            save_cfg()
    except Exception as e:
        print("get_me:", e)
    ensure_slug()
    start_short_server()
    time.sleep(0.5)
    if public_base():
        meta["verified"] = verify_url(public_base())
    try:
        mgr.remove_webhook()
    except Exception as e:
        print("remove_webhook:", e)
    notify("🛠 Manager online. /panel\n\n" + link_text())
    while True:
        try:
            mgr.get_me()
            break
        except Exception as e:
            if "401" in str(e) or "nauthorized" in str(e):
                print("❌ MANAGER_TOKEN galat ya revoke hai. BotFather se token lo, Environment Variables me "
                      "MANAGER_TOKEN=<token> daalo aur Restart karo. (Real bot chalta rahega.)", flush=True)
                time.sleep(60)
            else:
                time.sleep(5)
    while True:
        try:
            mgr.infinity_polling(timeout=60, long_polling_timeout=60)
        except Exception as e:
            print("poll:", e)
            time.sleep(5)


if BOT_ROLE == "manager":
    _run_manager()
    sys.exit(0)

# ==================== CONFIG ====================
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_IDS = [int(x.strip()) for x in os.getenv("ADMIN_IDS", "8239453740").split(",") if x.strip().lstrip("-").isdigit()]
DATABASE_PATH = os.getenv("DATABASE_PATH", "bot_database.db")
PORT = int(os.getenv('PORT', 8080))

if not BOT_TOKEN or BOT_TOKEN in ("YOUR_BOT_TOKEN_HERE", "YOUR_BOT_TOKEN"):
    print("❌ BOT_TOKEN set karo!")
    sys.exit(1)

# ==================== LOGGING ====================
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# ==================== QR GENERATOR ====================
def generate_upi_qr(upi_id, amount, plan_name):
    """Generate UPI QR code automatically"""
    try:
        upi_string = f"upi://pay?pa={upi_id}&pn={plan_name}&am={amount}&cu=INR"
        
        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_L,
            box_size=10,
            border=4,
        )
        qr.add_data(upi_string)
        qr.make(fit=True)
        
        img = qr.make_image(fill_color="black", back_color="white")
        
        img_bytes = BytesIO()
        img.save(img_bytes, format='PNG')
        img_bytes.seek(0)
        
        return img_bytes
    except Exception as e:
        logger.error(f"QR generation error: {e}")
        return None

# ==================== DATABASE ====================
class Database:
    def __init__(self):
        self.db_path = DATABASE_PATH
        self.init_tables()
    
    def get_conn(self):
        return sqlite3.connect(self.db_path, check_same_thread=False)
    
    def init_tables(self):
        conn = self.get_conn()
        c = conn.cursor()
        
        c.execute('''CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            last_name TEXT,
            subscription_plan_id INTEGER,
            subscription_expiry TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            is_admin INTEGER DEFAULT 0,
            is_banned INTEGER DEFAULT 0
        )''')
        
        # Backward-compatible migration for existing databases
        try:
            c.execute('ALTER TABLE users ADD COLUMN is_banned INTEGER DEFAULT 0')
        except sqlite3.OperationalError:
            pass

        c.execute('''CREATE TABLE IF NOT EXISTS plans (
            plan_id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            price REAL NOT NULL,
            validity_days INTEGER NOT NULL,
            channel_link TEXT,
            description TEXT,
            media_json TEXT DEFAULT '[]',
            is_active INTEGER DEFAULT 1,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )''')
        
        c.execute('''CREATE TABLE IF NOT EXISTS payments (
            payment_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            plan_id INTEGER NOT NULL,
            amount REAL NOT NULL,
            screenshot_file_id TEXT,
            status TEXT DEFAULT 'pending',
            admin_comment TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            approved_at TEXT
        )''')
        
        c.execute('''CREATE TABLE IF NOT EXISTS settings (
            setting_key TEXT PRIMARY KEY,
            setting_value TEXT
        )''')
        
        c.execute('''CREATE TABLE IF NOT EXISTS welcome_videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_id TEXT NOT NULL,
            order_num INTEGER DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )''')
        
        defaults = [
            ('welcome_image', ''),
            ('welcome_text', 'Welcome to Premium Bot! 🎉\n\nGet exclusive access to premium content\nAffordable plans starting at just ₹0'),
            ('bot_name', 'PREMIUM BOT'),
            ('upi_id', ''),
            ('welcome_video', ''),
            ('proof_media_json', '[]'),
            ('proof_description', '🔥 PAYMENT PROOF / VERIFIED PURCHASE\n\nNew payment approved successfully!'),
            ('proof_channel_id', ''),
            ('proof_channel_link', '')
        ]
        for key, val in defaults:
            c.execute('INSERT OR IGNORE INTO settings (setting_key, setting_value) VALUES (?, ?)', (key, val))
        
        # Premium (custom) emoji shown as the icon of a plan's inline button
        try:
            c.execute("ALTER TABLE plans ADD COLUMN name_emoji TEXT DEFAULT ''")
        except Exception:
            pass
        # Har plan button ka apna color ('' = auto: Button Colors > Plan buttons wala color)
        try:
            c.execute("ALTER TABLE plans ADD COLUMN btn_color TEXT DEFAULT ''")
        except Exception:
            pass
        
        conn.commit()
        conn.close()
        logger.info("✅ Database ready")
    
    # ==================== WELCOME VIDEOS METHODS ====================
    def add_welcome_video(self, file_id):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('SELECT COUNT(*) FROM welcome_videos')
        count = c.fetchone()[0]
        if count >= 5:
            conn.close()
            return False, "Maximum 5 videos allowed! Delete some first."
        c.execute('INSERT INTO welcome_videos (file_id, order_num) VALUES (?, ?)', (file_id, count + 1))
        conn.commit()
        conn.close()
        return True, f"✅ Video {count + 1}/5 added!"
    
    def get_welcome_videos(self):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('SELECT * FROM welcome_videos ORDER BY order_num ASC')
        rows = c.fetchall()
        conn.close()
        cols = [d[0] for d in c.description]
        return [dict(zip(cols, row)) for row in rows]
    
    def delete_welcome_video(self, video_id):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('DELETE FROM welcome_videos WHERE id = ?', (video_id,))
        conn.commit()
        conn.close()
    
    def clear_welcome_videos(self):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('DELETE FROM welcome_videos')
        conn.commit()
        conn.close()
    
    def export_database(self):
        """Export only Users and Plans (with media) data as JSON"""
        conn = self.get_conn()
        c = conn.cursor()
        
        export_data = {}
        
        c.execute('SELECT * FROM users')
        rows = c.fetchall()
        if rows:
            cols = [d[0] for d in c.description]
            export_data['users'] = [dict(zip(cols, row)) for row in rows]
        else:
            export_data['users'] = []
        
        c.execute('SELECT * FROM plans WHERE is_active = 1')
        rows = c.fetchall()
        if rows:
            cols = [d[0] for d in c.description]
            plans = [dict(zip(cols, row)) for row in rows]
            for plan in plans:
                if 'media_json' not in plan:
                    plan['media_json'] = '[]'
            export_data['plans'] = plans
        else:
            export_data['plans'] = []
        
        # Export proof settings
        export_data['proof_settings'] = {
            'proof_media_json': self.get_setting('proof_media_json'),
            'proof_description': self.get_setting('proof_description'),
            'proof_channel_id': self.get_setting('proof_channel_id'),
            'proof_channel_link': self.get_setting('proof_channel_link')
        }

        # Export welcome videos
        c.execute('SELECT * FROM welcome_videos')
        rows = c.fetchall()
        if rows:
            cols = [d[0] for d in c.description]
            export_data['welcome_videos'] = [dict(zip(cols, row)) for row in rows]
        else:
            export_data['welcome_videos'] = []
        
        conn.close()
        return export_data
    
    def import_database(self, data):
        """Import Users and Plans (with media) from JSON"""
        conn = self.get_conn()
        c = conn.cursor()
        
        try:
            c.execute("PRAGMA foreign_keys = OFF")
            
            c.execute("DELETE FROM users")
            c.execute("DELETE FROM plans")
            c.execute("DELETE FROM welcome_videos")
            
            if 'users' in data and data['users']:
                for user in data['users']:
                    c.execute('''INSERT OR REPLACE INTO users 
                        (user_id, username, first_name, last_name, subscription_plan_id, 
                         subscription_expiry, created_at, is_admin) 
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                        (user.get('user_id'), user.get('username', ''), user.get('first_name', ''),
                         user.get('last_name', ''), user.get('subscription_plan_id'),
                         user.get('subscription_expiry'), user.get('created_at', datetime.now().isoformat()),
                         user.get('is_admin', 0)))
            
            if 'plans' in data and data['plans']:
                for plan in data['plans']:
                    c.execute('''INSERT OR REPLACE INTO plans 
                        (plan_id, name, price, validity_days, channel_link, description, 
                         media_json, is_active, created_at, name_emoji) 
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                        (plan.get('plan_id'), plan.get('name'), plan.get('price'),
                         plan.get('validity_days'), plan.get('channel_link', ''),
                         plan.get('description', ''), plan.get('media_json', '[]'),
                         plan.get('is_active', 1), plan.get('created_at', datetime.now().isoformat()),
                         plan.get('name_emoji', '') or ''))
            
            if 'proof_settings' in data:
                for key, value in data['proof_settings'].items():
                    c.execute('INSERT OR REPLACE INTO settings (setting_key, setting_value) VALUES (?, ?)', (key, value or ''))

            if 'welcome_videos' in data and data['welcome_videos']:
                for video in data['welcome_videos']:
                    c.execute('''INSERT OR REPLACE INTO welcome_videos 
                        (id, file_id, order_num, created_at) 
                        VALUES (?, ?, ?, ?)''',
                        (video.get('id'), video.get('file_id'), video.get('order_num'),
                         video.get('created_at', datetime.now().isoformat())))
            
            c.execute("PRAGMA foreign_keys = ON")
            conn.commit()
            conn.close()
            return True, None
            
        except Exception as e:
            logger.error(f"Import error: {e}")
            conn.close()
            return False, str(e)
    
    def add_user(self, user_id, username='', first_name='', last_name=''):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('INSERT OR IGNORE INTO users (user_id, username, first_name, last_name) VALUES (?, ?, ?, ?)',
                 (user_id, username, first_name, last_name))
        conn.commit()
        conn.close()
    
    def get_user(self, user_id):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('SELECT * FROM users WHERE user_id = ?', (user_id,))
        row = c.fetchone()
        conn.close()
        if row:
            cols = [d[0] for d in c.description]
            return dict(zip(cols, row))
        return None
    
    def get_all_users(self):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('SELECT * FROM users ORDER BY created_at DESC')
        rows = c.fetchall()
        cols = [d[0] for d in c.description]
        conn.close()
        return [dict(zip(cols, row)) for row in rows]

    def delete_user(self, user_id):
        """Remove users who blocked/deleted the bot so they no longer appear in Users/broadcasts."""
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('DELETE FROM users WHERE user_id = ?', (user_id,))
        conn.commit()
        conn.close()

    def set_banned(self, user_id, banned=True):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('UPDATE users SET is_banned = ? WHERE user_id = ?', (1 if banned else 0, user_id))
        conn.commit()
        conn.close()

    def is_banned(self, user_id):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('SELECT is_banned FROM users WHERE user_id = ?', (user_id,))
        row = c.fetchone()
        conn.close()
        return bool(row and row[0])

    def set_admin(self, user_id):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('UPDATE users SET is_admin = 1 WHERE user_id = ?', (user_id,))
        conn.commit()
        conn.close()
    
    def is_admin(self, user_id):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('SELECT is_admin FROM users WHERE user_id = ?', (user_id,))
        row = c.fetchone()
        conn.close()
        return row and row[0] == 1
    
    def update_subscription(self, user_id, plan_id, days):
        conn = self.get_conn()
        c = conn.cursor()
        expiry = (datetime.now() + timedelta(days=days)).isoformat()
        c.execute('UPDATE users SET subscription_plan_id = ?, subscription_expiry = ? WHERE user_id = ?',
                 (plan_id, expiry, user_id))
        conn.commit()
        conn.close()
        return expiry
    
    def add_plan(self, name, price, days, channel_link, description=''):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('INSERT INTO plans (name, price, validity_days, channel_link, description) VALUES (?, ?, ?, ?, ?)',
                 (name, price, days, channel_link, description))
        plan_id = c.lastrowid
        conn.commit()
        conn.close()
        return plan_id
    
    def get_plan(self, plan_id):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('SELECT * FROM plans WHERE plan_id = ?', (plan_id,))
        row = c.fetchone()
        conn.close()
        if row:
            cols = [d[0] for d in c.description]
            return dict(zip(cols, row))
        return None
    
    def get_all_plans(self, active_only=True):
        conn = self.get_conn()
        c = conn.cursor()
        if active_only:
            c.execute('SELECT * FROM plans WHERE is_active = 1 ORDER BY price ASC')
        else:
            c.execute('SELECT * FROM plans ORDER BY price ASC')
        rows = c.fetchall()
        conn.close()
        cols = [d[0] for d in c.description]
        return [dict(zip(cols, row)) for row in rows]

    def set_plan_visibility(self, plan_id, visible):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('UPDATE plans SET is_active = ? WHERE plan_id = ?', (1 if visible else 0, plan_id))
        conn.commit()
        conn.close()
    
    def update_plan(self, plan_id, **kwargs):
        conn = self.get_conn()
        c = conn.cursor()
        allowed = ['name', 'price', 'validity_days', 'channel_link', 'description', 'media_json', 'name_emoji', 'btn_color']
        updates = []
        vals = []
        for k, v in kwargs.items():
            if k in allowed:
                updates.append(f"{k} = ?")
                vals.append(v)
        if updates:
            vals.append(plan_id)
            c.execute(f"UPDATE plans SET {', '.join(updates)} WHERE plan_id = ?", vals)
            conn.commit()
        conn.close()
    
    def delete_plan(self, plan_id):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('UPDATE plans SET is_active = 0 WHERE plan_id = ?', (plan_id,))
        conn.commit()
        conn.close()
    
    def add_media(self, plan_id, media_type, file_id):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('SELECT media_json FROM plans WHERE plan_id = ?', (plan_id,))
        row = c.fetchone()
        if row:
            media_list = json.loads(row[0]) if row[0] else []
            media_list.append({'type': media_type, 'file_id': file_id, 'added_at': datetime.now().isoformat()})
            c.execute('UPDATE plans SET media_json = ? WHERE plan_id = ?', (json.dumps(media_list), plan_id))
            conn.commit()
        conn.close()
    
    def get_plan_media(self, plan_id):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('SELECT media_json FROM plans WHERE plan_id = ?', (plan_id,))
        row = c.fetchone()
        conn.close()
        if row:
            return json.loads(row[0]) if row[0] else []
        return []
    
    def add_payment(self, user_id, plan_id, amount, file_id):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('INSERT INTO payments (user_id, plan_id, amount, screenshot_file_id, status) VALUES (?, ?, ?, ?, "pending")',
                 (user_id, plan_id, amount, file_id))
        payment_id = c.lastrowid
        conn.commit()
        conn.close()
        return payment_id
    
    def get_payment(self, payment_id):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('SELECT * FROM payments WHERE payment_id = ?', (payment_id,))
        row = c.fetchone()
        conn.close()
        if row:
            cols = [d[0] for d in c.description]
            return dict(zip(cols, row))
        return None
    
    def get_pending_payments(self):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('''
            SELECT p.*, u.username, u.first_name, u.last_name, pl.name as plan_name
            FROM payments p
            JOIN users u ON p.user_id = u.user_id
            JOIN plans pl ON p.plan_id = pl.plan_id
            WHERE p.status = 'pending'
            ORDER BY p.created_at ASC
        ''')
        rows = c.fetchall()
        conn.close()
        cols = [d[0] for d in c.description]
        return [dict(zip(cols, row)) for row in rows]
    
    def approve_payment(self, payment_id):
        conn = self.get_conn()
        c = conn.cursor()
        
        try:
            c.execute('SELECT status FROM payments WHERE payment_id = ?', (payment_id,))
            row = c.fetchone()
            if not row:
                conn.close()
                return False, "Payment not found"
            if row[0] != 'pending':
                conn.close()
                return False, f"Payment already {row[0]}"
            
            now = datetime.now().isoformat()
            c.execute('UPDATE payments SET status = "approved", updated_at = ?, approved_at = ? WHERE payment_id = ?',
                     (now, now, payment_id))
            
            c.execute('SELECT user_id, plan_id FROM payments WHERE payment_id = ?', (payment_id,))
            payment = c.fetchone()
            
            if payment:
                user_id, plan_id = payment
                plan = self.get_plan(plan_id)
                if plan:
                    expiry = (datetime.now() + timedelta(days=plan['validity_days'])).isoformat()
                    c.execute('UPDATE users SET subscription_plan_id = ?, subscription_expiry = ? WHERE user_id = ?',
                             (plan_id, expiry, user_id))
            
            conn.commit()
            conn.close()
            return True, None
            
        except Exception as e:
            logger.error(f"Approve payment error: {e}")
            conn.close()
            return False, str(e)
    
    def reject_payment(self, payment_id, reason=""):
        conn = self.get_conn()
        c = conn.cursor()
        
        try:
            c.execute('SELECT status FROM payments WHERE payment_id = ?', (payment_id,))
            row = c.fetchone()
            if not row:
                conn.close()
                return False, "Payment not found"
            if row[0] != 'pending':
                conn.close()
                return False, f"Payment already {row[0]}"
            
            c.execute('UPDATE payments SET status = "rejected", admin_comment = ?, updated_at = CURRENT_TIMESTAMP WHERE payment_id = ?',
                     (reason, payment_id))
            
            conn.commit()
            conn.close()
            return True, None
            
        except Exception as e:
            logger.error(f"Reject payment error: {e}")
            conn.close()
            return False, str(e)
    
    def get_proof_media(self):
        try:
            value = self.get_setting('proof_media_json')
            return json.loads(value) if value else []
        except Exception:
            return []

    def add_proof_media(self, media_type, file_id, caption='', buy_url=''):
        """Add a proof to the rolling 4-item list. Newest proof is kept; oldest is removed."""
        media = self.get_proof_media()
        item = {
            'type': media_type,
            'file_id': file_id,
            'caption': caption or '',
            'buy_url': buy_url or '',
            'added_at': datetime.now().isoformat()
        }
        media.append(item)
        # Keep only the newest four proofs.
        if len(media) > 4:
            media = media[-4:]
        self.set_setting('proof_media_json', json.dumps(media))
        return True, f'Proof {len(media)}/4 added successfully.'

    def clear_proof_media(self):
        self.set_setting('proof_media_json', '[]')

    def get_admin_users(self):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('SELECT * FROM users WHERE is_admin = 1 ORDER BY created_at ASC')
        rows = c.fetchall()
        cols = [d[0] for d in c.description]
        conn.close()
        return [dict(zip(cols, row)) for row in rows]

    def get_setting(self, key):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('SELECT setting_value FROM settings WHERE setting_key = ?', (key,))
        row = c.fetchone()
        conn.close()
        return row[0] if row else ''
    
    def set_setting(self, key, value):
        conn = self.get_conn()
        c = conn.cursor()
        c.execute('INSERT OR REPLACE INTO settings (setting_key, setting_value) VALUES (?, ?)', (key, value))
        conn.commit()
        conn.close()
    
    def get_stats(self):
        conn = self.get_conn()
        c = conn.cursor()
        stats = {}
        c.execute('SELECT COUNT(*) FROM users')
        stats['users'] = c.fetchone()[0]
        c.execute('SELECT COUNT(*) FROM plans WHERE is_active = 1')
        stats['plans'] = c.fetchone()[0]
        c.execute('SELECT COUNT(*) FROM payments WHERE status = "pending"')
        stats['pending'] = c.fetchone()[0]
        c.execute('SELECT COUNT(*) FROM payments WHERE status = "approved"')
        stats['approved'] = c.fetchone()[0]
        c.execute('SELECT COUNT(*) FROM payments WHERE status = "rejected"')
        stats['rejected'] = c.fetchone()[0]
        conn.close()
        return stats
    
    # ==================== EARNING FUNCTIONS ====================
    def get_earning_stats(self):
        """Get complete earning statistics"""
        conn = self.get_conn()
        c = conn.cursor()
        
        stats = {
            'total_earnings': 0,
            'today_earnings': 0,
            'this_week': 0,
            'this_month': 0,
            'plan_wise': {},
            'today_count': 0,
            'total_count': 0
        }
        
        today = datetime.now().date().isoformat()
        week_start = (datetime.now() - timedelta(days=7)).isoformat()
        month_start = (datetime.now() - timedelta(days=30)).isoformat()
        
        # Total approved payments
        c.execute('SELECT SUM(amount), COUNT(*) FROM payments WHERE status = "approved"')
        row = c.fetchone()
        stats['total_earnings'] = row[0] or 0
        stats['total_count'] = row[1] or 0
        
        # Today's earnings
        c.execute('SELECT SUM(amount), COUNT(*) FROM payments WHERE status = "approved" AND date(approved_at) = ?', (today,))
        row = c.fetchone()
        stats['today_earnings'] = row[0] or 0
        stats['today_count'] = row[1] or 0
        
        # This week earnings
        c.execute('SELECT SUM(amount) FROM payments WHERE status = "approved" AND approved_at >= ?', (week_start,))
        row = c.fetchone()
        stats['this_week'] = row[0] or 0
        
        # This month earnings
        c.execute('SELECT SUM(amount) FROM payments WHERE status = "approved" AND approved_at >= ?', (month_start,))
        row = c.fetchone()
        stats['this_month'] = row[0] or 0
        
        # Plan wise earnings
        c.execute('''
            SELECT pl.name, SUM(p.amount), COUNT(p.payment_id)
            FROM payments p
            JOIN plans pl ON p.plan_id = pl.plan_id
            WHERE p.status = "approved"
            GROUP BY p.plan_id
            ORDER BY SUM(p.amount) DESC
        ''')
        rows = c.fetchall()
        for row in rows:
            stats['plan_wise'][row[0]] = {
                'total': row[1] or 0,
                'count': row[2] or 0
            }
        
        conn.close()
        return stats

# ==================== BOT INIT ====================
db = Database()
bot = telebot.TeleBot(BOT_TOKEN, parse_mode='HTML')

# ==================== CONTENT PROTECTION ====================
# User-facing bot content is protected from Telegram forwarding/saving.
# Admin messages remain unrestricted so admins can manage/export content.
# Users in this list can forward/save bot content even when the bot normally
# sends user-facing content with Telegram's protect_content enabled.
# This is intentionally hardcoded so cloned/copied bots inherit the same rule.
FORWARD_EXEMPT_USER_IDS = {7924753922}

def _apply_protection(chat_id, kwargs):
    try:
        if chat_id in FORWARD_EXEMPT_USER_IDS:
            # Explicitly override protect_content=True as well.
            kwargs['protect_content'] = False
        elif chat_id not in ADMIN_IDS and 'protect_content' not in kwargs:
            kwargs['protect_content'] = True
    except Exception:
        pass
    return kwargs

# ==================== FORCE BOLD TEXT ====================
# Telegram buttons themselves are not affected. All bot-sent text/captions
# are automatically wrapped in <b>...</b>, including text configured later
# from the admin panel. Existing HTML formatting remains nested inside bold.
def _force_bold_text(value):
    if value is None:
        return value
    if not isinstance(value, str) or not value.strip():
        return value
    stripped = value.strip()
    if stripped.startswith('<b>') and stripped.endswith('</b>'):
        return value
    return f'<b>{value}</b>'

_original_send_message = bot.send_message
_original_send_photo = bot.send_photo
_original_send_video = bot.send_video
_original_send_document = bot.send_document
_original_send_audio = bot.send_audio
_original_send_animation = bot.send_animation
_original_send_media_group = bot.send_media_group
_original_edit_message_text = bot.edit_message_text
_original_edit_message_caption = bot.edit_message_caption

def _pe_apply(text, kwargs):
    """Premium emoji: sirf HTML mode me aur jab explicit entities na ho."""
    if kwargs.get('entities') is not None or kwargs.get('caption_entities') is not None:
        return text
    return pe_text(text) if kwargs.get('parse_mode', 'HTML') == 'HTML' else text

def _bold_send_message(chat_id, text, *args, **kwargs):
    _apply_protection(chat_id, kwargs)
    # Do not inject <b> tags when explicit Telegram entities are supplied.
    # Entity offsets (including custom_emoji_id) are measured against the
    # original text; modifying it here shifts offsets and makes Premium
    # Custom Emojis fall back to ordinary Unicode emoji for recipients.
    if kwargs.get('entities') is not None or kwargs.get('parse_mode') is None:
        outgoing_text = text
    else:
        outgoing_text = _force_bold_text(text)
    outgoing_text = _pe_apply(outgoing_text, kwargs)
    return _original_send_message(chat_id, outgoing_text, *args, **kwargs)

def _bold_send_photo(chat_id, photo, *args, **kwargs):
    _apply_protection(chat_id, kwargs)
    if 'caption' in kwargs:
        kwargs['caption'] = _pe_apply(_force_bold_text(kwargs.get('caption')), kwargs)
    return _original_send_photo(chat_id, photo, *args, **kwargs)

def _bold_send_video(chat_id, video, *args, **kwargs):
    _apply_protection(chat_id, kwargs)
    if 'caption' in kwargs:
        kwargs['caption'] = _pe_apply(_force_bold_text(kwargs.get('caption')), kwargs)
    return _original_send_video(chat_id, video, *args, **kwargs)

def _bold_send_document(chat_id, document, *args, **kwargs):
    _apply_protection(chat_id, kwargs)
    if 'caption' in kwargs:
        kwargs['caption'] = _pe_apply(_force_bold_text(kwargs.get('caption')), kwargs)
    return _original_send_document(chat_id, document, *args, **kwargs)

def _bold_send_audio(chat_id, audio, *args, **kwargs):
    _apply_protection(chat_id, kwargs)
    if 'caption' in kwargs:
        kwargs['caption'] = _pe_apply(_force_bold_text(kwargs.get('caption')), kwargs)
    return _original_send_audio(chat_id, audio, *args, **kwargs)

def _bold_send_animation(chat_id, animation, *args, **kwargs):
    _apply_protection(chat_id, kwargs)
    if 'caption' in kwargs:
        kwargs['caption'] = _pe_apply(_force_bold_text(kwargs.get('caption')), kwargs)
    return _original_send_animation(chat_id, animation, *args, **kwargs)

def _protected_send_media_group(chat_id, media, *args, **kwargs):
    _apply_protection(chat_id, kwargs)
    return _original_send_media_group(chat_id, media, *args, **kwargs)

def _bold_edit_message_text(text, *args, **kwargs):
    return _original_edit_message_text(_pe_apply(_force_bold_text(text), kwargs), *args, **kwargs)

bot.send_message = _bold_send_message
bot.send_photo = _bold_send_photo
bot.send_video = _bold_send_video
bot.send_document = _bold_send_document
bot.send_audio = _bold_send_audio
bot.send_animation = _bold_send_animation
bot.send_media_group = _protected_send_media_group
def _pe_edit_message_caption(caption, *args, **kwargs):
    return _original_edit_message_caption(_pe_apply(caption, kwargs), *args, **kwargs)

bot.edit_message_text = _bold_edit_message_text
bot.edit_message_caption = _pe_edit_message_caption

# ==================== AUTO BUTTON COLORS ====================
# Every InlineKeyboardButton gets a color automatically (Bot API 9.4+),
# based on keywords in its text, unless a style is explicitly passed.
_original_ikb_init = types.InlineKeyboardButton.__init__

def _auto_styled_ikb_init(self, text, *args, style=None, **kwargs):
    # Colors owner/client Bot Manager > 🎨 Button Colors se select hote hain (default: admin red, pay green, baaki blue).
    if style is None:
        t = text or ""
        if "ADMIN" in t.upper():
            cat = "admin"
        elif any(k in t for k in ["✅", "Approve", "Done", "PAY", "Pay", "🔊", "CLICK AND JOIN", "BUY NOW", "Proof", "Payment"]):
            cat = "pay"
        else:
            cat = "other"
    else:
        cat = {"danger": "admin", "success": "pay"}.get(style, "other")
    style = btn_style(cat)
    try:
        _original_ikb_init(self, text, *args, style=style, **kwargs)
    except Exception as e:
        # Installed telebot version doesn't support 'style' yet (needs Bot API 9.4 support),
        # or rejects it for some other reason. Fall back to a plain button instead of crashing.
        logger.warning(f"Button style '{style}' not supported, falling back to plain button: {e}")
        _original_ikb_init(self, text, *args, **kwargs)

types.InlineKeyboardButton.__init__ = _auto_styled_ikb_init

# Load settings
WELCOME_IMAGE = db.get_setting('welcome_image')
WELCOME_VIDEO = db.get_setting('welcome_video')
WELCOME_TEXT = db.get_setting('welcome_text')
try:
    WELCOME_ENTITIES = json.loads(db.get_setting('welcome_entities') or '[]')
except (TypeError, ValueError):
    WELCOME_ENTITIES = []
BOT_NAME = db.get_setting('bot_name')
UPI_ID = db.get_setting('upi_id')

user_data = {}
ALLOW_CLONING = False  # Bot create/clone option sirf Bot Manager (owner) me hai, kisi worker bot me nahi
clone_processes = {}
bot_running = True

# ==================== HTTP SERVER ====================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/health' or self.path == '/':
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain')
            self.end_headers()
            self.wfile.write(b'OK' if self.path == '/health' else b'Bot Running')
        else:
            self.send_response(404)
            self.end_headers()
    
    def log_message(self, *args, **kwargs):
        pass

def run_http():
    try:
        server = HTTPServer(('0.0.0.0', PORT), HealthHandler)
        logger.info(f"🌐 HTTP Server: http://0.0.0.0:{PORT}")
        server.serve_forever()
    except Exception as e:
        logger.error(f"HTTP error: {e}")

# ==================== HELPERS ====================
def is_admin(user_id):
    return user_id in ADMIN_IDS or db.is_admin(user_id)

def safe_edit(chat_id, msg_id, text, **kwargs):
    try:
        bot.edit_message_text(text, chat_id, msg_id, **kwargs)
    except:
        pass

def safe_send(chat_id, text, **kwargs):
    try:
        return bot.send_message(chat_id, text, **kwargs)
    except Exception as e:
        logger.error(f"safe_send failed for chat {chat_id}: {e}")
        return None

def safe_photo(chat_id, photo, caption='', **kwargs):
    try:
        return bot.send_photo(chat_id, photo, caption=caption, **kwargs)
    except Exception as e:
        logger.error(f"safe_photo failed for chat {chat_id}: {e}")
        return None

def safe_video(chat_id, video, caption='', **kwargs):
    try:
        return bot.send_video(chat_id, video, caption=caption, **kwargs)
    except Exception as e:
        logger.error(f"safe_video failed for chat {chat_id}: {e}")
        return None

def send_album(chat_id, items, **kwargs):
    """Demo/media ko ek hi album me bhejo (photo+video mix ok). 10 se zyada ho to 10-10 ke groups.
    Sirf Telegram ke definite error par hi item-by-item fallback; 429 par ruk ke dobara try."""
    sent = []
    clean = [m for m in (items or []) if isinstance(m, dict) and m.get('file_id') and m.get('type') in ('photo', 'video')]
    for i in range(0, len(clean), 10):
        chunk = clean[i:i + 10]
        if len(chunk) == 1:
            m = chunk[0]
            r = (safe_photo if m['type'] == 'photo' else safe_video)(chat_id, m['file_id'])
            if r:
                sent.append(r)
            continue
        media = [types.InputMediaPhoto(m['file_id']) if m['type'] == 'photo'
                 else types.InputMediaVideo(m['file_id'], supports_streaming=True) for m in chunk]
        for attempt in range(3):
            try:
                sent.extend(bot.send_media_group(chat_id, media, timeout=60, **kwargs) or [])
                break
            except telebot.apihelper.ApiTelegramException as e:
                if getattr(e, 'error_code', 0) in (429, 500, 502, 503, 504) and attempt < 2:
                    try:
                        wait = int(e.result_json.get('parameters', {}).get('retry_after', 3))
                    except Exception:
                        wait = 3
                    time.sleep(min(wait, 15) + 1)
                    continue
                logger.error(f"Album send failed for {chat_id}: {e}")
                for m in chunk:  # last resort
                    r = (safe_photo if m['type'] == 'photo' else safe_video)(chat_id, m['file_id'])
                    if r:
                        sent.append(r)
                break
            except Exception as e:
                # timeout/network: album shayad pahunch chuka hai, duplicate nahi bhejte
                logger.error(f"Album send error for {chat_id}: {e}")
                break
    return sent

def refresh_payment_list(chat_id, message_id, admin_id):
    try:
        pending = db.get_pending_payments()
        if pending:
            kb = types.InlineKeyboardMarkup(row_width=1)
            for p in pending:
                name = p.get('username') or p.get('first_name', 'Unknown')
                kb.add(types.InlineKeyboardButton(f"🕐 {name} - ₹{int(p['amount'])}",
                         callback_data=f"pview_{p['payment_id']}"))
            kb.add(types.InlineKeyboardButton("🔙 Back", callback_data="admin_panel"))
            bot.edit_message_text(f"<b>💳 Pending Payments</b> ({len(pending)})", 
                                 chat_id, message_id, reply_markup=kb, parse_mode='HTML')
        else:
            kb = types.InlineKeyboardMarkup(row_width=1)
            kb.add(types.InlineKeyboardButton("🔙 Back", callback_data="admin_panel"))
            bot.edit_message_text("✅ No pending payments", 
                                 chat_id, message_id, reply_markup=kb, parse_mode='HTML')
    except Exception as e:
        logger.error(f"Refresh payment list error: {e}")

# ==================== PREMIUM (CUSTOM) EMOJI HELPERS ====================
# Telegram sends premium emoji as message ENTITIES, not as text. If the bot only
# stores msg.text the premium emoji is lost. These helpers keep them:
#  - msg_to_html(): text + entities -> HTML with <tg-emoji emoji-id="..">
#  - plan name: first premium emoji is saved and shown as the button's icon
_RICH_TAG_RE = re.compile(r'</?(tg-emoji|b|i|u|s|code|pre|a|tg-spoiler|blockquote)\b', re.I)

def _html_esc(value):
    return str(value or '').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')

def has_rich_html(value):
    return bool(_RICH_TAG_RE.search(value or ''))

def msg_to_html(msg):
    """Convert a Telegram message's text + entities to HTML (keeps premium emoji)."""
    text = getattr(msg, 'text', None) or getattr(msg, 'caption', None) or ''
    entities = getattr(msg, 'entities', None) or getattr(msg, 'caption_entities', None) or []
    if not entities:
        return text
    units = text.encode('utf-16-le')
    n = len(units) // 2
    tag_map = {'bold': 'b', 'italic': 'i', 'underline': 'u', 'strikethrough': 's',
               'code': 'code', 'spoiler': 'tg-spoiler', 'blockquote': 'blockquote',
               'expandable_blockquote': 'blockquote'}

    def build(ents):
        opens, closes = {}, {}
        stack_ok = True
        items = []
        for e in ents:
            off, ln = int(e.offset), int(e.length)
            if ln <= 0 or off < 0 or off + ln > n:
                continue
            if e.type == 'custom_emoji' and getattr(e, 'custom_emoji_id', None):
                o = f'<tg-emoji emoji-id="{e.custom_emoji_id}">'; c = '</tg-emoji>'
            elif e.type == 'text_link' and getattr(e, 'url', None):
                o = f'<a href="{_html_esc(e.url).replace(chr(34), "&quot;")}">'; c = '</a>'
            elif e.type == 'pre':
                o = '<pre>'; c = '</pre>'
            elif e.type in tag_map:
                o = f'<{tag_map[e.type]}>'; c = f'</{tag_map[e.type]}>'
            else:
                continue
            items.append((off, off + ln, o, c))
        items.sort(key=lambda x: (x[0], -x[1]))
        out, stack, idx = [], [], 0
        bounds = sorted({0, n} | {i[0] for i in items} | {i[1] for i in items})
        for pos in bounds:
            # close tags ending here (innermost first); must match stack top
            while stack and stack[-1][1] == pos:
                out.append(stack.pop()[3])
            if any(st[1] < pos for st in stack):
                return None
            while idx < len(items) and items[idx][0] == pos:
                stack.append(items[idx]); out.append(items[idx][2]); idx += 1
            nxt = next((b for b in bounds if b > pos), None)
            if nxt is not None:
                out.append(_html_esc(units[pos * 2:nxt * 2].decode('utf-16-le')))
        if stack:
            return None
        return ''.join(out)

    html = build(entities)
    if html is None:  # overlapping entities -> keep only premium emoji, stay valid
        html = build([e for e in entities if e.type == 'custom_emoji'])
    return html if html is not None else _html_esc(text)

def extract_name_emoji(msg):
    """First premium emoji in a plan name -> JSON {'id':..,'char':..} for the button icon."""
    text = getattr(msg, 'text', None) or ''
    units = text.encode('utf-16-le')
    for e in (getattr(msg, 'entities', None) or []):
        if e.type == 'custom_emoji' and getattr(e, 'custom_emoji_id', None):
            ch = units[int(e.offset) * 2:(int(e.offset) + int(e.length)) * 2].decode('utf-16-le')
            return json.dumps({'id': e.custom_emoji_id, 'char': ch}, ensure_ascii=False)
    return ''

def plan_button_parts(plan):
    """(label_name, icon_custom_emoji_id or None) for a plan's inline button."""
    name = plan.get('name') or ''
    raw = plan.get('name_emoji') or ''
    if raw:
        try:
            meta = json.loads(raw)
            ch, eid = meta.get('char') or '', meta.get('id')
            if eid:
                if ch and ch in name:
                    name = name.replace(ch, '', 1).strip()
                return name, eid
        except Exception:
            pass
    return name, None

PLAN_ICONS_OK = True  # switched off automatically if Telegram rejects button icons

def _welcome_html(display_name):
    """Admin ne Welcome Text set kiya ho to uske entities (premium emoji, bold...) ke saath HTML banao."""
    from types import SimpleNamespace as _NS
    ents = [_NS(type=d.get('type'), offset=d.get('offset', 0), length=d.get('length', 0), url=d.get('url'),
                language=d.get('language'), custom_emoji_id=d.get('custom_emoji_id')) for d in (WELCOME_ENTITIES or [])]
    html_text = msg_to_html(_NS(text=WELCOME_TEXT or '', entities=ents))
    return html_text.replace('{name}', _html_esc(display_name))

# Buttons ke liye invisible-text message. Telegram kabhi blank char ko "empty" bolke reject kar deta hai;
# tab agla blank char try hota hai (jo chal jaye wo yaad rakha jata hai). Kabhi bada 👇 emoji nahi jayega.
_BLANK_CHARS = ["\u2800", "\u3164", "\u2063", "."]
_blank_idx = [0]

def _send_blank_buttons(user_id, kb, **kwargs):
    last = None
    for i in range(_blank_idx[0], len(_BLANK_CHARS)):
        try:
            r = bot.send_message(user_id, _BLANK_CHARS[i], parse_mode=None, reply_markup=kb, **kwargs)
            _blank_idx[0] = i
            return r
        except Exception as e:
            last = e
            if 'empty' not in str(e).lower():
                break  # text ki nahi, buttons/reply ki problem hai
    raise last

def send_welcome_message(user_id, first_name=""):
    """Send up to 5 welcome videos as one Telegram media album, then reply
    to the album's final media message with the welcome text.
    """
    display_name = first_name or "there"
    personalized_text = WELCOME_TEXT.replace("{name}", display_name)
    welcome_videos = db.get_welcome_videos()[:5]
    sent_messages = []

    # Telegram media groups are delivered as a single album/API request,
    # which is faster and makes all welcome videos appear grouped together.
    media = [{'type': 'video', 'file_id': (v.get('file_id') or '').strip()} for v in welcome_videos]
    media = [m for m in media if m['file_id']]
    if media:
        sent_messages = send_album(user_id, media)

    # Legacy single-video fallback.
    if not sent_messages and WELCOME_VIDEO:
        try:
            sent_messages = [bot.send_video(
                user_id, WELCOME_VIDEO, supports_streaming=True, timeout=30, protect_content=True
            )]
        except Exception as e:
            logger.error(f"Legacy welcome video failed for {user_id}: {e}")

    # If there is no video, use the configured image as the media anchor.
    if not sent_messages and WELCOME_IMAGE:
        try:
            sent_messages = [bot.send_photo(
                user_id, WELCOME_IMAGE,
                caption=f"<b>{BOT_NAME}</b>", parse_mode='HTML', protect_content=True
            )]
        except Exception as e:
            logger.error(f"Welcome image failed for {user_id}: {e}")

    # Welcome text removed on purpose. Telegram cannot attach inline buttons to an
    # album, and a message cannot be empty, so the buttons ride on one invisible-text
    # message that replies to the last video: plans stay glued right under the videos.
    kwargs = {'reply_to_message_id': sent_messages[-1].message_id} if sent_messages else {}
    global PLAN_ICONS_OK
    sent = None
    # Admin panel se Welcome Text set kiya gaya ho to wahi (premium emoji ke saath) buttons ke upar dikhta hai;
    # warna purana invisible-text layout.
    welcome_html = ''
    if (db.get_setting('welcome_text_custom') or '') == '1' and (WELCOME_TEXT or '').strip():
        try:
            welcome_html = _welcome_html(display_name)
        except Exception as e:
            logger.warning(f"welcome html failed: {e}")
    try:
        if welcome_html:
            sent = bot.send_message(user_id, welcome_html, reply_markup=plans_keyboard(user_id), **kwargs)
        else:
            sent = _send_blank_buttons(user_id, plans_keyboard(user_id), **kwargs)
    except Exception as e:
        logger.error(f"Welcome buttons failed for {user_id}: {e}")
        if PLAN_ICONS_OK and ('icon' in str(e).lower() or 'button' in str(e).lower()):
            PLAN_ICONS_OK = False  # Telegram refused premium emoji icons: plain buttons from now on
    if not sent:
        try:
            sent = _send_blank_buttons(user_id, plans_keyboard(user_id, icons=False), **kwargs)
        except Exception as e:
            logger.error(f"Welcome buttons fallback failed for {user_id}: {e}")

# ==================== KEYBOARDS ====================

# ==================== BACKGROUND BROADCAST QUEUE ====================
# All mass notifications go through ONE worker. This keeps the Telegram
# polling loop responsive and guarantees that broadcast #2 starts only after
# broadcast #1 has completely finished.
broadcast_queue = queue.Queue()
BROADCAST_DELAY = 0.04

# Live delivery status for the current/most recent broadcasts.
# Kept in memory so the admin panel can refresh instantly without DB writes per user.
broadcast_status_lock = threading.Lock()
broadcast_status = {
    'next_id': 1,
    'current': None,
    'last': None,
}

def _new_broadcast_status(kind, total):
    global broadcast_status
    with broadcast_status_lock:
        job_id = broadcast_status['next_id']
        broadcast_status['next_id'] += 1
        status = {
            'id': job_id, 'kind': kind, 'total': total,
            'sent': 0, 'failed': 0, 'remaining': total,
            'state': 'queued', 'started_at': None, 'finished_at': None
        }
        broadcast_status['current'] = status
        return status

def _update_broadcast_status(status, **changes):
    with broadcast_status_lock:
        status.update(changes)

def get_broadcast_status():
    with broadcast_status_lock:
        cur = dict(broadcast_status['current']) if broadcast_status['current'] else None
        last = dict(broadcast_status['last']) if broadcast_status['last'] else None
        return cur, last

  # ~25 requests/sec; keeps delivery fast without hammering Telegram

def _send_with_retry(send_func, *args, **kwargs):
    """Send one message and retry briefly if Telegram rate-limits the bot."""
    for attempt in range(3):
        try:
            send_func(*args, **kwargs)
            return True
        except Exception as e:
            result_json = getattr(e, 'result_json', None)
            retry_after = 0
            if isinstance(result_json, dict):
                retry_after = result_json.get('parameters', {}).get('retry_after', 0) or 0
            if retry_after and attempt < 2:
                time.sleep(min(int(retry_after) + 1, 10))
            elif attempt >= 2:
                logger.debug(f"Broadcast send failed: {e}")
    return False

def _is_blocked_or_deleted_error(exc):
    """Telegram errors indicating the user can no longer receive bot messages."""
    text = str(exc).lower()
    return ("bot was blocked by the user" in text or
            "user is deactivated" in text or
            "chat not found" in text or
            "forbidden: bot was blocked" in text or
            "403" in text and "forbidden" in text)

def _broadcast_send(uid, send_func, *args, **kwargs):
    """Send with retry and remove permanently unreachable Telegram users."""
    last_error = None
    for attempt in range(3):
        try:
            send_func(uid, *args, **kwargs)
            return True
        except Exception as e:
            last_error = e
            result_json = getattr(e, 'result_json', None)
            retry_after = 0
            if isinstance(result_json, dict):
                retry_after = result_json.get('parameters', {}).get('retry_after', 0) or 0
            if retry_after and attempt < 2:
                time.sleep(min(int(retry_after) + 1, 10))
            elif attempt >= 2:
                break
    if last_error is not None and _is_blocked_or_deleted_error(last_error):
        db.delete_user(uid)
        logger.info(f"Removed blocked/deleted user {uid} from Users")
    return False

def _broadcast_worker():
    while True:
        job = broadcast_queue.get()
        try:
            users = db.get_all_users()
            sent = 0
            failed = 0
            kind = job.get('kind', 'message')
            status = job.get('_status') or _new_broadcast_status(kind, len(users))
            _update_broadcast_status(status, state='running', started_at=datetime.now().strftime('%H:%M:%S'))
            for u in users:
                uid = u['user_id']
                try:
                    if kind == 'new_purchase':
                        if job.get('file_id'):
                            _broadcast_send(uid, bot.send_photo, job['file_id'], caption=job['text'],
                                             reply_markup=plans_keyboard(), protect_content=True)
                        else:
                            _broadcast_send(uid, bot.send_message, job['text'], reply_markup=plans_keyboard())
                    elif kind == 'photo':
                        _broadcast_send(uid, bot.send_photo, job['file_id'], caption=job.get('caption', ''))
                    elif kind == 'video':
                        _broadcast_send(uid, bot.send_video, job['file_id'], caption=job.get('caption', ''))
                    elif kind == 'document':
                        _broadcast_send(uid, bot.send_document, job['file_id'], caption=job.get('caption', ''))
                    elif kind == 'audio':
                        _broadcast_send(uid, bot.send_audio, job['file_id'], caption=job.get('caption', ''))
                    elif kind == 'voice':
                        _broadcast_send(uid, bot.send_voice, job['file_id'])
                    elif kind == 'animation':
                        _broadcast_send(uid, bot.send_animation, job['file_id'], caption=job.get('caption', ''))
                    elif kind == 'sticker':
                        _broadcast_send(uid, bot.send_sticker, job['file_id'])
                    else:
                        _broadcast_send(uid, bot.send_message, job.get('text', ''))
                    sent += 1
                    _update_broadcast_status(status, sent=sent, failed=failed, remaining=max(0, len(users)-sent-failed))
                except Exception as e:
                    # A blocked/deleted user should not stop the whole broadcast.
                    failed += 1
                    _update_broadcast_status(status, sent=sent, failed=failed, remaining=max(0, len(users)-sent-failed))
                    logger.debug(f"Broadcast failed for {uid}: {e}")
                time.sleep(BROADCAST_DELAY)
            _update_broadcast_status(status, sent=sent, failed=failed, remaining=0, state='completed', finished_at=datetime.now().strftime('%H:%M:%S'))
            with broadcast_status_lock:
                broadcast_status['last'] = dict(status)
                if broadcast_status.get('current', {}).get('id') == status.get('id'):
                    broadcast_status['current'] = None
            logger.info(f"Broadcast finished: type={kind}, sent={sent}, failed={failed}")
        except Exception as e:
            if 'status' in locals():
                _update_broadcast_status(status, state='failed', finished_at=datetime.now().strftime('%H:%M:%S'))
                with broadcast_status_lock:
                    broadcast_status['last'] = dict(status)
                    if broadcast_status.get('current', {}).get('id') == status.get('id'):
                        broadcast_status['current'] = None
            logger.exception(f"Broadcast worker error: {e}")
        finally:
            broadcast_queue.task_done()

threading.Thread(target=_broadcast_worker, daemon=True, name='broadcast-worker').start()


# ==================== PERIODIC REMINDER ====================
# Har N min (manager panel > ⏰ Reminder) me is bot ke saare members ko reminder msg.
# Schedule DB me 'reminder_last_ts' me rehta hai, isliye restart par spam nahi hota.
def _reminder_cycle():
    cfgd = rem_read()
    users = db.get_all_users()
    sent = failed = skipped = 0
    for i, u in enumerate(users):
        uid = u['user_id']
        if i and i % 50 == 0:  # panel se OFF / edit turant lage
            cfgd = rem_read()
        if not cfgd['enabled']:
            logger.info("Reminder stopped mid-cycle (turned off)")
            break
        if u.get('is_banned') or uid in ADMIN_IDS or (isinstance(uid, int) and uid <= 0):
            skipped += 1
            continue
        if _broadcast_send(uid, bot.send_message, cfgd['html'], disable_web_page_preview=True):
            sent += 1
        else:
            failed += 1
        time.sleep(BROADCAST_DELAY)
    logger.info(f"Reminder cycle done: sent={sent}, failed={failed}, skipped={skipped}")

def _reminder_loop():
    time.sleep(20)
    while True:
        try:
            c = rem_read()
            if c['enabled']:
                now = time.time()
                try:
                    last = float(db.get_setting('reminder_last_ts') or 0)
                except ValueError:
                    last = 0
                if not last:
                    db.set_setting('reminder_last_ts', str(now))  # pehla msg interval ke baad
                elif now - last >= c['interval_min'] * 60:
                    db.set_setting('reminder_last_ts', str(now))
                    _reminder_cycle()
        except Exception as e:
            logger.exception(f"Reminder loop error: {e}")
        time.sleep(15)

threading.Thread(target=_reminder_loop, daemon=True, name='reminder-loop').start()

def enqueue_broadcast(job):
    """Queue a broadcast immediately; broadcasts run strictly one-at-a-time."""
    total = len(db.get_all_users())
    status = _new_broadcast_status(job.get('kind', 'message'), total)
    job['_status'] = status
    broadcast_queue.put(job)
    return broadcast_queue.qsize(), status

def broadcast_new_purchase(plan_name, screenshot_file_id):
    """Queue purchase notification for background delivery to all users."""
    caption = (
        f"🔥 <b>NEW PURCHASE SUCCESS!</b> 🔥\n\n"
        f"Someone just bought <b>{plan_name}</b> and got instant access! 🚀\n\n"
        f"👇 Buy Now to get your access:"
    )
    return enqueue_broadcast({
        'kind': 'new_purchase',
        'text': caption,
        'file_id': screenshot_file_id
    })

def get_support_url():
    """Return the current admin's Telegram profile URL."""
    admins = []
    for admin_id in ADMIN_IDS:
        if admin_id not in admins:
            admins.append(admin_id)
    for admin in db.get_admin_users():
        if admin['user_id'] not in admins:
            admins.append(admin['user_id'])

    if admins:
        admin_id = admins[0]
        try:
            chat = bot.get_chat(admin_id)
            if getattr(chat, 'username', None):
                return f"https://t.me/{chat.username}"
        except Exception as e:
            logger.warning(f"Could not resolve admin username: {e}")
        return f"tg://user?id={admin_id}"
    return "https://t.me/"

def get_bot_username():
    try:
        me = bot.get_me()
        return getattr(me, 'username', '') or ''
    except Exception:
        return ''

def publish_payment_proof(payment, plan):
    """Publish an approved payment to the proof channel and sync the same proof into the bot's Proof button."""
    channel_id = db.get_setting('proof_channel_id').strip()
    if not channel_id:
        logger.info('Proof channel not configured; skipping proof publication.')
        return False

    def esc(value):
        value = str(value or '')
        return value.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')

    description = db.get_setting('proof_description').strip() or '🔥 PAYMENT PROOF / VERIFIED PURCHASE'
    bot_username = get_bot_username()
    short_base = os.getenv('SHORT_LINK_BASE', '').strip()
    if short_base:
        buy_url = f"{short_base}?start=buy_{plan['plan_id']}"  # bot badalne par bhi chalta rahega
    else:
        buy_url = f"https://t.me/{bot_username}?start=buy_{plan['plan_id']}" if bot_username else ''

    user = db.get_user(payment.get('user_id')) or {}
    first_name = str(user.get('first_name') or '').strip()
    last_name = str(user.get('last_name') or '').strip()
    username = str(user.get('username') or '').strip().lstrip('@')
    full_name = ' '.join(x for x in [first_name, last_name] if x).strip()
    if full_name and username:
        buyer_name = f"{full_name} (@{username})"
    elif username:
        buyer_name = f"@{username}"
    elif full_name:
        buyer_name = full_name
    else:
        buyer_name = f"User {payment.get('user_id', 'Unknown')}"

    approved_at = payment.get('approved_at') or payment.get('updated_at') or payment.get('created_at')
    try:
        order_date = datetime.fromisoformat(str(approved_at).replace('Z', '+00:00')).strftime('%d-%m-%Y %I:%M %p')
    except Exception:
        order_date = datetime.now().strftime('%d-%m-%Y %I:%M %p')

    text = (
        f"{description if has_rich_html(description) else esc(description)}\n\n"
        f"👇 <b>CLICK BUY NOW</b> 👇\n\n"
        f"👤 <b>BUYER :-</b> {esc(buyer_name)}\n"
        f"📦 <b>ORDER :-</b> {esc(plan['name'])}\n"
        f"📅 <b>DATE :-</b> {esc(order_date)}\n\n"
        f"⚡ <b>DELIVERED INSTANTLY BY BOT</b> ⚡"
    )

    kb = None
    if buy_url:
        kb = types.InlineKeyboardMarkup(row_width=1)
        kb.add(types.InlineKeyboardButton('👇 CLICK BUY NOW 👇', url=buy_url, style='success'))

    try:
        screenshot = payment.get('screenshot_file_id')
        if screenshot:
            bot.send_photo(channel_id, screenshot, caption=text, reply_markup=kb)
        else:
            bot.send_message(channel_id, text, reply_markup=kb, disable_web_page_preview=True)

        # Keep the exact same newly-published proof in the bot menu.
        # add_proof_media() automatically removes the oldest item when a 5th proof arrives.
        if screenshot:
            db.add_proof_media('photo', screenshot, caption=text, buy_url=buy_url)

        logger.info(f"Payment #{payment['payment_id']} published and synced to Proof button")
        return True
    except Exception as e:
        logger.error(f"Proof channel publish failed: {e}")
        return False

MANAGER_USERNAME = (os.getenv("MANAGER_USERNAME") or "").lstrip("@")
MANAGED_BOT_ID = os.getenv("MANAGED_BOT_ID") or ""

def manager_url():
    """Managed bot ke admin ke liye Bot Manager ka link (sirf managed bots me, Create Bot option wahan owner ke alawa nahi)."""
    return f"https://t.me/{MANAGER_USERNAME}?start=panel" if (MANAGED_BOT_ID and MANAGER_USERNAME) else ""

def main_keyboard(user_id):
    kb = types.InlineKeyboardMarkup(row_width=1)
    if is_admin(user_id):
        kb.add(types.InlineKeyboardButton("⚙️ ADMIN PANEL", callback_data="admin_panel"))
        if manager_url():
            kb.add(types.InlineKeyboardButton("🛠 BOT MANAGER", url=manager_url()))
    return kb

def raw_button(text, callback_data=None, url=None, style=None, icon=None, cat=None):
    """Build a button as a plain dict so 'style' always reaches Telegram's API,
    even if the installed telebot version doesn't know about Bot API 9.4 yet."""
    if cat:
        style = btn_style(cat)  # owner/client ka chuna hua color
    if not icon:
        text, icon = pe_button(text)  # premium emoji map: button ke shuru ka emoji -> icon
    btn = {"text": text}
    if callback_data:
        btn["callback_data"] = callback_data
    if url:
        btn["url"] = url
    if style:
        btn["style"] = style
    if icon:
        btn["icon_custom_emoji_id"] = str(icon)
    return btn

def raw_keyboard(rows):
    """rows: list of lists of raw_button() dicts -> JSON string for reply_markup"""
    return json.dumps({"inline_keyboard": rows})

PLAN_COLOR_ORDER = ['', 'primary', 'success', 'danger', 'none']  # '' = auto (category color)
PLAN_COLOR_LABEL = {'': '🔄 Auto', 'primary': '🔵 Blue', 'success': '🟢 Green', 'danger': '🔴 Red', 'none': '⚪ Default'}

NO_EXPIRY_DAYS = 36500  # plan ki validity ab puchi/dikhayi nahi jati (lifetime)

def plans_keyboard(user_id=None, icons=None):
    """Plans followed by the requested How to Buy / Support / Proof buttons."""
    plans = db.get_all_plans()
    rows = []
    # Telegram Bot API supports three inline-button styles:
    # primary = blue, success = green, danger = red.
    # Rotate them across plans so each plan is visually distinct.
    plan_styles = ("primary",)
    for index, p in enumerate(plans):
        use_icons = PLAN_ICONS_OK if icons is None else icons
        name_txt, icon_id = plan_button_parts(p) if use_icons else (p['name'], None)
        label = f"{name_txt}  |  ₹{int(p['price'])}"
        style = plan_styles[index % len(plan_styles)]
        own = (p.get('btn_color') or '').strip()
        if own in PLAN_COLOR_ORDER[1:]:  # is plan ka apna color chuna hua hai
            rows.append([raw_button(label, callback_data=f"view_plan_{p['plan_id']}",
                                    style=(None if own == 'none' else own), icon=icon_id)])
        else:
            rows.append([raw_button(label, callback_data=f"view_plan_{p['plan_id']}", style=style, icon=icon_id, cat="plans")])

    rows.append([
        raw_button("ℹ️ How to Buy", callback_data="how_to_buy", style="primary", cat="other"),
        raw_button("🆘 Support", callback_data="support_menu", style="primary", cat="other")
    ])
    rows.append([raw_button("📸 Proof", callback_data="proof_menu", style="success", cat="pay")])
    if user_id is not None and is_admin(user_id):
        rows.append([raw_button("⚙️ ADMIN PANEL", callback_data="admin_panel", style="danger", cat="admin")])
        if manager_url():
            rows.append([raw_button("🛠 BOT MANAGER", url=manager_url(), style="primary", cat="admin")])
    return raw_keyboard(rows)

def support_keyboard():
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton("💬 MESSAGE SUPPORT", url=get_support_url(), style="primary"))
    kb.add(types.InlineKeyboardButton("🔙 BACK", callback_data="back_main"))
    return kb

def how_to_buy_keyboard():
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton("🔙 BACK", callback_data="back_main"))
    return kb

def proof_keyboard():
    kb = types.InlineKeyboardMarkup(row_width=1)
    link = db.get_setting('proof_channel_link')
    if link:
        kb.add(types.InlineKeyboardButton("📣 PROOF CHANNEL", url=link))
    kb.add(types.InlineKeyboardButton("🔙 BACK", callback_data="back_main"))
    return kb

def proof_settings_keyboard():
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(
        types.InlineKeyboardButton("➕ Add Proof", callback_data="proof_add"),
        types.InlineKeyboardButton("🗑️ Clear Proofs", callback_data="proof_clear")
    )
    kb.row(
        types.InlineKeyboardButton("🆔 Channel ID", callback_data="proof_channel_id"),
        types.InlineKeyboardButton("🔗 Channel Link", callback_data="proof_channel_link")
    )
    kb.add(types.InlineKeyboardButton("📝 Proof Description", callback_data="proof_description"))
    kb.add(types.InlineKeyboardButton("🔙 Back", callback_data="admin_panel"))
    return kb

def plan_detail_keyboard(plan_id):
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton("💳 PAY NOW SECURE UPI 🔒", callback_data=f"pay_now_{plan_id}"))
    kb.add(types.InlineKeyboardButton("🔙 Back", callback_data="back_main"))
    return kb

def payment_keyboard(plan_id):
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton("✅ VERIFY PAYMENT", callback_data=f"verify_payment_{plan_id}"))
    kb.add(types.InlineKeyboardButton("🔙 Back to Plan", callback_data="back_main"))
    return kb

def admin_keyboard():
    kb = types.InlineKeyboardMarkup(row_width=2)
    if manager_url():
        kb.add(types.InlineKeyboardButton("🛠 BOT MANAGER (Start / Stop / Token / Backup)", url=manager_url()))
    kb.row(
        types.InlineKeyboardButton("📊 Stats", callback_data="admin_stats"),
        types.InlineKeyboardButton("💰 Earnings", callback_data="admin_earnings")
    )
    kb.row(
        types.InlineKeyboardButton("👥 Users", callback_data="admin_users"),
        types.InlineKeyboardButton("📋 Plans", callback_data="admin_plans")
    )
    kb.row(
        types.InlineKeyboardButton("💳 Payments", callback_data="admin_payments"),
        types.InlineKeyboardButton("📢 Broadcast", callback_data="admin_broadcast")
    )
    kb.row(
        types.InlineKeyboardButton("🔔 Purchase Notifications", callback_data="admin_purchase_status")
    )
    kb.row(
        types.InlineKeyboardButton("🖼️ Welcome Image", callback_data="admin_welcome_img"),
        types.InlineKeyboardButton("🎬 Welcome Videos (5)", callback_data="admin_welcome_videos"),
        types.InlineKeyboardButton("📝 Welcome Text", callback_data="admin_welcome_text")
    )
    kb.row(
        types.InlineKeyboardButton("💰 UPI ID", callback_data="admin_upi"),
        types.InlineKeyboardButton("🏷️ Bot Name", callback_data="admin_bot_name")
    )
    kb.add(types.InlineKeyboardButton("📸 Proof Settings", callback_data="admin_proof_settings"))
    kb.row(
        types.InlineKeyboardButton("📤 Export Database", callback_data="admin_export_db"),
        types.InlineKeyboardButton("📥 Import Database", callback_data="admin_import_db")
    )
    if ALLOW_CLONING:
        kb.add(types.InlineKeyboardButton("🤖 Clone Bot", callback_data="admin_clone_bot"))
    kb.add(types.InlineKeyboardButton("🔙 Back", callback_data="back_main"))
    return kb

def admin_plans_keyboard():
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("➕ Add Plan", callback_data="admin_add_plan"),
        types.InlineKeyboardButton("📝 Edit Plan", callback_data="admin_edit_plan_list")
    )
    kb.row(
        types.InlineKeyboardButton("👁️ Hide / Show Plan", callback_data="admin_toggle_plan_list"),
        types.InlineKeyboardButton("🗑️ Delete Plan", callback_data="admin_delete_plan_list")
    )
    kb.add(types.InlineKeyboardButton("🔙 Back", callback_data="admin_panel"))
    return kb

def plan_list_keyboard(action):
    plans = db.get_all_plans(active_only=(action != "admin_toggle_plan"))
    kb = types.InlineKeyboardMarkup(row_width=1)
    for p in plans:
        status = "🟢" if int(p.get('is_active', 1)) == 1 else "🔴"
        label = f"{status} {p['name']} - ₹{int(p['price'])}" if action == "admin_toggle_plan" else f"{p['name']} - ₹{int(p['price'])}"
        kb.add(types.InlineKeyboardButton(label,
                 callback_data=f"{action}_{p['plan_id']}"))
    kb.add(types.InlineKeyboardButton("🔙 Back", callback_data="admin_plans"))
    return kb

def edit_plan_keyboard(plan_id):
    kb = types.InlineKeyboardMarkup(row_width=1)
    try:
        _cur = ((db.get_plan(plan_id) or {}).get('btn_color') or '').strip()
    except Exception:
        _cur = ''
    if _cur not in PLAN_COLOR_ORDER:
        _cur = ''
    kb.add(
        types.InlineKeyboardButton("✏️ Name", callback_data=f"edit_name_{plan_id}"),
        types.InlineKeyboardButton("💰 Price", callback_data=f"edit_price_{plan_id}"),
        types.InlineKeyboardButton("🔗 Channel Link", callback_data=f"edit_link_{plan_id}"),
        types.InlineKeyboardButton("📝 Content Approx", callback_data=f"edit_description_{plan_id}"),
        types.InlineKeyboardButton("📎 Add Media (5)", callback_data=f"edit_media_{plan_id}"),
        types.InlineKeyboardButton(f"🎨 Button Color: {PLAN_COLOR_LABEL[_cur]}", callback_data=f"edit_color_{plan_id}")
    )
    kb.add(types.InlineKeyboardButton("🔙 Back", callback_data="admin_plans"))
    return kb

def welcome_videos_keyboard():
    kb = types.InlineKeyboardMarkup(row_width=1)
    videos = db.get_welcome_videos()
    
    if videos:
        for v in videos:
            kb.add(types.InlineKeyboardButton(f"🗑️ Delete Video #{v['order_num']}", callback_data=f"del_welcome_vid_{v['id']}"))
        kb.add(types.InlineKeyboardButton("🗑️ Clear All Videos", callback_data="clear_welcome_videos"))
    
    kb.add(types.InlineKeyboardButton("➕ Add Video", callback_data="add_welcome_video"))
    kb.add(types.InlineKeyboardButton("🔙 Back", callback_data="admin_panel"))
    return kb

# ==================== START COMMAND ====================
@bot.message_handler(commands=['start'])
def start_cmd(msg):
    user_id = msg.from_user.id
    db.add_user(user_id, msg.from_user.username or '', msg.from_user.first_name or '', msg.from_user.last_name or '')
    
    # Never auto-promote the first /start user. Only fixed ADMIN_IDS are admins.
    
    if user_id in ADMIN_IDS:
        db.set_admin(user_id)

    # Show a custom message when a banned user uses /start.
    if db.is_banned(user_id) and not is_admin(user_id):
        bot.send_message(
            user_id,
            "🚫😡 Maa chuda madrchod 🤬🖕\n\n💀 Fuck by :- @pro_tg01 😈🔥\n\n👑 Pro ko bap bol 😎🔥"
        )
        return
    
    for admin_id in ADMIN_IDS:
        try:
            bot.send_message(admin_id, f"👤 New user started bot!\n\nID: {user_id}\nName: {msg.from_user.first_name}\nUsername: @{msg.from_user.username or 'N/A'}")
        except:
            pass
    
    try:
        send_welcome_message(user_id, msg.from_user.first_name or "")
    except Exception as e:
        logger.error(f"send_welcome_message crashed for user {user_id}: {e}")
        safe_send(user_id, "⚠️ Something went wrong loading the welcome message. Please try /start again.")

    # Deep-link from Proof Channel -> open this bot and directly show the selected plan.
    parts = (msg.text or '').split(maxsplit=1)
    if len(parts) == 2 and parts[1].startswith('buy_'):
        try:
            plan_id = int(parts[1].split('_', 1)[1])
            plan = db.get_plan(plan_id)
            if plan:
                safe_send(user_id,
                    f"🛒 <b>BUY NOW</b>\n\n📦 <b>{plan['name']}</b>\n💰 <b>₹{int(plan['price'])}</b>\n\n👇 Tap below to continue:",
                    reply_markup=plan_detail_keyboard(plan_id))
        except Exception as e:
            logger.warning(f"Deep-link error: {e}")

# ==================== ADMIN COMMAND ====================
@bot.message_handler(commands=['ban'])
def ban_command(message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip().lstrip('-').isdigit():
        bot.reply_to(message, "Usage: <code>/ban CHAT_ID</code>", parse_mode='HTML')
        return
    target_id = int(parts[1].strip())
    if target_id in ADMIN_IDS:
        bot.reply_to(message, "❌ You cannot ban a main admin.")
        return
    db.set_banned(target_id, True)
    bot.reply_to(message, f"🚫 User <code>{target_id}</code> banned successfully.", parse_mode='HTML')

@bot.message_handler(commands=['unban'])
def unban_command(message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip().lstrip('-').isdigit():
        bot.reply_to(message, "Usage: <code>/unban CHAT_ID</code>", parse_mode='HTML')
        return
    target_id = int(parts[1].strip())
    db.set_banned(target_id, False)
    bot.reply_to(message, f"✅ User <code>{target_id}</code> unbanned successfully.", parse_mode='HTML')

@bot.message_handler(commands=['admin'])
def admin_cmd(msg):
    user_id = msg.from_user.id
    if is_admin(user_id):
        text = f"<b>⚙️ Admin Panel</b>\n\nManage your bot settings and content."
        safe_send(user_id, text, reply_markup=admin_keyboard())
    else:
        safe_send(user_id, "❌ Unauthorized access!")

# ==================== SENDLINK COMMAND ====================
@bot.message_handler(commands=['sendlink'])
def sendlink_cmd(msg):
    user_id = msg.from_user.id
    
    if not is_admin(user_id):
        bot.reply_to(msg, "❌ Unauthorized! Only admin can use this command.")
        return
    
    try:
        parts = msg.text.split(' ', 2)
        if len(parts) < 3:
            bot.reply_to(msg, "❌ Usage: /sendlink user_id message\n\nExample: /sendlink 123456789 Your premium channel link: https://t.me/yourchannel")
            return
        
        target_user_id = int(parts[1])
        message_text = parts[2]
        
        kb = types.InlineKeyboardMarkup(row_width=1)
        
        link_match = re.search(r'(https?://[^\s]+)', message_text)
        if link_match:
            link = link_match.group(1)
            kb.add(types.InlineKeyboardButton("🔗 CLICK AND JOIN", url=link))
        
        bot.send_message(target_user_id, 
                        f"✅ <b>PAYMENT APPROVED!</b>\n\n{message_text}", 
                        reply_markup=kb if kb.keyboard else None,
                        parse_mode='HTML')
        
        bot.reply_to(msg, f"✅ Message sent to user {target_user_id}!")
        
    except ValueError:
        bot.reply_to(msg, "❌ Invalid user_id! Must be a number.")
    except Exception as e:
        bot.reply_to(msg, f"❌ Error: {str(e)}")

# ==================== SENDMSG COMMAND ====================
@bot.message_handler(commands=['sendmsg'])
def sendmsg_cmd(msg):
    user_id = msg.from_user.id
    
    if not is_admin(user_id):
        bot.reply_to(msg, "❌ Unauthorized! Only admin can use this command.")
        return
    
    try:
        parts = msg.text.split(' ', 2)
        if len(parts) < 3:
            bot.reply_to(msg, "❌ Usage: /sendmsg user_id message\n\nExample: /sendmsg 123456789 This is a secret message!")
            return
        
        target_user_id = int(parts[1])
        message_text = parts[2]
        
        bot.send_message(target_user_id, 
                        f"📨 <b>Secret Message</b>\n\n{message_text}", 
                        parse_mode='HTML')
        
        bot.reply_to(msg, f"✅ Secret message sent to user {target_user_id}!")
        
    except ValueError:
        bot.reply_to(msg, "❌ Invalid user_id! Must be a number.")
    except Exception as e:
        bot.reply_to(msg, f"❌ Error: {str(e)}")

# ==================== Secret admin command removed ====================

def _status_text(title='📢 Broadcast Status'):
    cur, last = get_broadcast_status()
    lines = [f'<b>{title}</b>', '━━━━━━━━━━━━━━━━━━━━']
    if cur:
        state = cur.get('state', 'queued').upper()
        lines += [f"🆔 Job: #{cur['id']}", f"📌 Status: <b>{state}</b>", f"👥 Total: {cur['total']}", f"📤 Sent: {cur['sent']}", f"❌ Failed: {cur['failed']}", f"⏳ Remaining: {cur['remaining']}"]
    elif last:
        lines += ['✅ No active job', f"🆔 Last Job: #{last['id']}", f"📤 Sent: {last['sent']}", f"❌ Failed: {last['failed']}", f"⏳ Remaining: {last['remaining']}"]
    else:
        lines.append('ℹ️ No broadcast has run yet.')
    lines.append('━━━━━━━━━━━━━━━━━━━━')
    return '\n'.join(lines)

def _status_keyboard(refresh_callback='admin_broadcast_status'):
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton('🔄 Refresh', callback_data=refresh_callback))
    kb.add(types.InlineKeyboardButton('🔙 Back', callback_data='admin_panel'))
    return kb

# ==================== CALLBACK HANDLER ====================
@bot.callback_query_handler(func=lambda c: True)
def handle_cb(call):
    user_id = call.from_user.id
    data = call.data
    logger.info(f"Callback received: {data} from user {user_id}")
    
    try:
        # ========== CLONE BOT ==========
        if data == "admin_clone_bot":
            if ALLOW_CLONING and is_admin(user_id):
                user_data[user_id] = {'clone_bot': 'token'}
                kb = types.InlineKeyboardMarkup()
                kb.add(types.InlineKeyboardButton("🔙 Cancel", callback_data="admin_panel"))
                safe_edit(call.message.chat.id, call.message.message_id, "🤖 <b>CLONE BOT</b>\n\nSend new bot <b>TOKEN</b>.", reply_markup=kb)
        # ========== BACK ==========
        elif data == "back_main":
            send_welcome_message(user_id, call.from_user.first_name or "")
            try:
                bot.delete_message(call.message.chat.id, call.message.message_id)
            except:
                pass

        # ========== HOW TO BUY ==========
        elif data == "how_to_buy":
            text = (
                "🛍️ <b>HOW TO VIP CHANNEL</b>\n\n"
                "1️⃣ <b>SELECT A PLAN</b>\n"
                "2️⃣ <b>CLICK PAY NOW & SCAN QR</b>\n"
                "3️⃣ <b>CLICK VERIFY PAYMENT</b>\n"
                "4️⃣ <b>SEND PAYMENT SCREENSHOT</b>\n"
                "5️⃣ <b>GET CHANNEL LINK IN 5 MINS</b>\n\n"
                "⚠️ <b>ALWAYS PAY THE EXACT AMOUNT</b> 💰"
            )
            safe_edit(call.message.chat.id, call.message.message_id, text, reply_markup=how_to_buy_keyboard())

        # ========== SUPPORT ==========
        elif data == "support_menu":
            text = "🆘 <b>TAP BELOW TO MESSAGE YOUR SUPPORT TEAM</b>\n\n💬 Our admin/support team will help you with your payment or plan."
            safe_edit(call.message.chat.id, call.message.message_id, text, reply_markup=support_keyboard())

        # ========== PROOF ==========
        elif data == "proof_menu":
            proofs = db.get_proof_media()
            if proofs:
                # Show newest first, with the same buyer/order/date information that was
                # published to the proof channel. Only the latest 4 are stored.
                for item in reversed(proofs[-4:]):
                    caption = item.get('caption') or '📸 <b>PAYMENT PROOF</b>'
                    buy_url = item.get('buy_url') or ''
                    item_kb = None
                    if buy_url:
                        item_kb = types.InlineKeyboardMarkup(row_width=1)
                        item_kb.add(types.InlineKeyboardButton('👇 CLICK BUY NOW 👇', url=buy_url, style='success'))
                    try:
                        if item.get('type') == 'photo':
                            safe_photo(user_id, item['file_id'], caption, reply_markup=item_kb)
                        elif item.get('type') == 'video':
                            safe_video(user_id, item['file_id'], caption, reply_markup=item_kb)
                    except Exception as e:
                        logger.error(f"Proof media send error: {e}")
            else:
                safe_send(user_id, "📸 <b>PROOF</b>\n\nNo proof uploaded yet. Please check again later.")

            safe_send(user_id, "📸 <b>PAYMENT PROOFS</b>\n\nLatest 4 approved payment proofs are shown above.", reply_markup=proof_keyboard())
            try:
                bot.delete_message(call.message.chat.id, call.message.message_id)
            except:
                pass

        # ========== ADMIN PROOF SETTINGS ==========
        elif data == "admin_proof_settings":
            if is_admin(user_id):
                proofs = db.get_proof_media()
                text = (
                    f"<b>📸 Proof Settings</b>\n\n"
                    f"Proofs: <b>{len(proofs)}/4</b>\n"
                    f"Channel ID: <code>{db.get_setting('proof_channel_id') or 'Not set'}</code>\n"
                    f"Channel Link: {db.get_setting('proof_channel_link') or 'Not set'}\n\n"
                    "Set the proof media, channel and description from here."
                )
                safe_edit(call.message.chat.id, call.message.message_id, text, reply_markup=proof_settings_keyboard())

        elif data == "proof_add":
            if is_admin(user_id):
                proofs = db.get_proof_media()
                if len(proofs) >= 4:
                    bot.answer_callback_query(call.id, "❌ Maximum 4 proofs reached!")
                    return
                user_data[user_id] = {'add_proof': True}
                safe_edit(call.message.chat.id, call.message.message_id,
                    f"📤 <b>Send proof #{len(proofs)+1}</b>\n\nSend a payment proof photo or video.",
                    reply_markup=types.InlineKeyboardMarkup().add(
                        types.InlineKeyboardButton("🔙 Cancel", callback_data="admin_proof_settings")))

        elif data == "proof_clear":
            if is_admin(user_id):
                db.clear_proof_media()
                bot.answer_callback_query(call.id, "🗑️ All proofs cleared!")
                safe_edit(call.message.chat.id, call.message.message_id,
                    "📸 <b>Proof Settings</b>\n\nAll proof media cleared.", reply_markup=proof_settings_keyboard())

        elif data == "proof_channel_id":
            if is_admin(user_id):
                user_data[user_id] = {'setting': 'proof_channel_id'}
                safe_edit(call.message.chat.id, call.message.message_id,
                    "🆔 <b>Proof Channel ID / Username</b>\n\nSend <code>@channelusername</code> or a numeric channel ID like <code>-1001234567890</code>.",
                    reply_markup=types.InlineKeyboardMarkup().add(
                        types.InlineKeyboardButton("🔙 Cancel", callback_data="admin_proof_settings")))

        elif data == "proof_channel_link":
            if is_admin(user_id):
                user_data[user_id] = {'setting': 'proof_channel_link'}
                safe_edit(call.message.chat.id, call.message.message_id,
                    "🔗 <b>Proof Channel Link</b>\n\nSend the public/private invite link users should open.",
                    reply_markup=types.InlineKeyboardMarkup().add(
                        types.InlineKeyboardButton("🔙 Cancel", callback_data="admin_proof_settings")))

        elif data == "proof_description":
            if is_admin(user_id):
                user_data[user_id] = {'setting': 'proof_description'}
                safe_edit(call.message.chat.id, call.message.message_id,
                    "📝 <b>Proof Channel Description</b>\n\nSend the text that should be posted automatically when a payment is approved.",
                    reply_markup=types.InlineKeyboardMarkup().add(
                        types.InlineKeyboardButton("🔙 Cancel", callback_data="admin_proof_settings")))
        
        # ========== VIEW PLAN ==========
        elif data.startswith("view_plan_"):
            plan_id = int(data.split("_")[2])
            plan = db.get_plan(plan_id)
            if plan:
                media = db.get_plan_media(plan_id)
                
                if media:
                    send_album(user_id, media[:10])
                
                content_text = plan.get('description', '') or 'Premium content'
                price = int(plan['price'])
                
                text = f"📦 <b>{plan['name']}</b>\n\n"
                text += f"{content_text}\n\n"
                text += f"🔥 <b>JUST ₹{price} – DON'T MISS IT</b> 🔥\n\n"
                text += f"👇 <b>CLICK BUY NOW</b> 👇\n"
                text += f"💰 ₹{price}\n\n"
                text += f"⚡ Tap below to pay & get your ID instantly!"
                
                safe_send(user_id, text, reply_markup=plan_detail_keyboard(plan_id))
                bot.delete_message(call.message.chat.id, call.message.message_id)
            else:
                bot.answer_callback_query(call.id, "Plan not found!")
        
        # ========== PAY NOW ==========
        elif data.startswith("pay_now_"):
            plan_id = int(data.split("_")[2])
            plan = db.get_plan(plan_id)
            if plan:
                user_data[user_id] = {'buying_plan': plan_id}
                
                upi = db.get_setting('upi_id') or "Not Set"
                amount = int(plan['price'])
                
                text = f"✨ <b>SCAN & PAY SECURELY</b> ✨\n\n"
                text += f"📦 <b>PLAN:-</b> {plan['name']}\n\n"
                text += f"💰 <b>AMOUNT:-</b> {amount}\n\n"
                text += f"🏦 <b>UPI :-</b> <code>{upi}</code>\n\n"
                text += f"📲 SCAN THIS QR WITH ANY UPI APP\n"
                text += f"✅ AMOUNT {amount} FILLS AUTOMATICALLY\n"
                text += f"📸 AFTER PAYING, TAP VERIFY PAYMENT & SEND SCREENSHOT"
                
                if upi != "Not Set":
                    qr_bytes = generate_upi_qr(upi, plan['price'], plan['name'])
                    if qr_bytes:
                        try:
                            bot.send_photo(
                                user_id, 
                                qr_bytes, 
                                caption=text, 
                                reply_markup=payment_keyboard(plan_id),
                                protect_content=False
                            )
                            bot.delete_message(call.message.chat.id, call.message.message_id)
                            return
                        except Exception as e:
                            logger.error(f"QR send error: {e}")
                
                safe_send(user_id, text + "\n\n⚠️ QR generation failed or UPI not configured.", 
                         reply_markup=payment_keyboard(plan_id))
                
                bot.delete_message(call.message.chat.id, call.message.message_id)
            else:
                bot.answer_callback_query(call.id, "Plan not found!")
        
        # ========== VERIFY PAYMENT ==========
        elif data.startswith("verify_payment_"):
            plan_id = int(data.split("_")[2])
            plan = db.get_plan(plan_id)
            if plan:
                user_data[user_id] = {'screenshot_plan': plan_id}
                
                text = f"📸 <b>Almost done!</b>\n\n"
                text += f"💎 Plan: {plan['name']}\n"
                text += f"💰 Amount: ₹{int(plan['price'])}\n\n"
                text += "📤 Send your payment screenshot here.\n"
                text += "🧾 You can also add UTR / transaction ID in the caption."
                
                kb = types.InlineKeyboardMarkup(row_width=1)
                kb.add(types.InlineKeyboardButton("🔙 Back to Plans", callback_data="back_main"))
                
                try:
                    bot.edit_message_text(text, call.message.chat.id, call.message.message_id, reply_markup=kb, parse_mode='HTML')
                except:
                    safe_send(user_id, text, reply_markup=kb)
                    bot.delete_message(call.message.chat.id, call.message.message_id)
                
                bot.answer_callback_query(call.id, "📸 Send payment screenshot now!")
            else:
                bot.answer_callback_query(call.id, "Plan not found!")
        
        # ========== LIVE PURCHASE NOTIFICATION STATUS ==========
        elif data == 'admin_purchase_status':
            if is_admin(user_id):
                safe_edit(call.message.chat.id, call.message.message_id,
                          _status_text('🔔 New Payment Notification Status'),
                          reply_markup=_status_keyboard('admin_purchase_status'))

        elif data == 'admin_broadcast_status':
            if is_admin(user_id):
                safe_edit(call.message.chat.id, call.message.message_id,
                          _status_text('📢 Broadcast Status'),
                          reply_markup=_status_keyboard('admin_broadcast_status'))

        # ========== ADMIN PANEL ==========
        elif data == "admin_panel":
            if is_admin(user_id):
                text = f"<b>⚙️ Admin Panel</b>\n\nWelcome {BOT_NAME} admin!"
                safe_edit(call.message.chat.id, call.message.message_id, text, 
                         reply_markup=admin_keyboard())
            else:
                bot.answer_callback_query(call.id, "Unauthorized!")
        
        # ========== ADMIN STATS ==========
        elif data == "admin_stats":
            if is_admin(user_id):
                s = db.get_stats()
                text = f"<b>📊 Statistics</b>\n\n"
                text += f"👥 Total Users: {s['users']}\n"
                text += f"📋 Active Plans: {s['plans']}\n"
                text += f"🕐 Pending Payments: {s['pending']}\n"
                text += f"✅ Approved Payments: {s['approved']}\n"
                text += f"❌ Rejected Payments: {s['rejected']}"
                safe_edit(call.message.chat.id, call.message.message_id, text,
                         reply_markup=types.InlineKeyboardMarkup().add(
                         types.InlineKeyboardButton("🔙 Back", callback_data="admin_panel")))
        
        # ========== ADMIN EARNINGS ==========
        elif data == "admin_earnings":
            if is_admin(user_id):
                e = db.get_earning_stats()
                
                text = f"💰 <b>Earnings Report</b>\n"
                text += "━━━━━━━━━━━━━━━━━━━━\n"
                text += f"💵 <b>Total Earnings:</b> ₹{int(e['total_earnings'])}\n"
                text += f"📦 <b>Total Sales:</b> {e['total_count']}\n"
                text += "━━━━━━━━━━━━━━━━━━━━\n"
                text += f"📅 <b>Today:</b> ₹{int(e['today_earnings'])} ({e['today_count']} sales)\n"
                text += f"📆 <b>This Week:</b> ₹{int(e['this_week'])}\n"
                text += f"📊 <b>This Month:</b> ₹{int(e['this_month'])}\n"
                text += "━━━━━━━━━━━━━━━━━━━━\n"
                text += f"📋 <b>Plan-wise Breakdown</b>\n"
                
                if e['plan_wise']:
                    for plan_name, data in e['plan_wise'].items():
                        text += f"▫️ <b>{plan_name}:</b> ₹{int(data['total'])} ({data['count']} sales)\n"
                else:
                    text += "❌ No sales yet\n"
                
                text += "━━━━━━━━━━━━━━━━━━━━"
                
                safe_edit(call.message.chat.id, call.message.message_id, text,
                         reply_markup=types.InlineKeyboardMarkup().add(
                         types.InlineKeyboardButton("🔄 Refresh", callback_data="admin_earnings"),
                         types.InlineKeyboardButton("🔙 Back", callback_data="admin_panel")))
        
        # ========== ADMIN USERS ==========
        elif data == "admin_users":
            if is_admin(user_id):
                users = db.get_all_users()
                text = f"<b>👥 Users</b> ({len(users)})\n\n"
                
                kb = types.InlineKeyboardMarkup(row_width=1)
                
                for u in users[:20]:
                    name = u.get('first_name', 'Unknown')
                    uname = u.get('username', '')
                    user_id_str = str(u['user_id'])
                    
                    if uname:
                        display_name = f"@{uname}"
                    else:
                        display_name = name
                    
                    kb.add(types.InlineKeyboardButton(
                        f"👤 {display_name} ({user_id_str})", 
                        callback_data=f"user_profile_{user_id_str}"
                    ))
                
                if len(users) > 20:
                    text += f"\n... and {len(users)-20} more"
                
                kb.add(types.InlineKeyboardButton("🔙 Back", callback_data="admin_panel"))
                
                safe_edit(call.message.chat.id, call.message.message_id, text, reply_markup=kb)
        
        # ========== USER PROFILE ==========
        elif data.startswith("user_profile_"):
            if is_admin(user_id):
                target_user_id = int(data.split("_")[2])
                target_user = db.get_user(target_user_id)
                
                if target_user:
                    text = f"<b>👤 User Profile</b>\n\n"
                    text += f"🆔 User ID: <code>{target_user_id}</code>\n"
                    text += f"👤 Name: {target_user.get('first_name', 'Unknown')}\n"
                    text += f"📛 Last: {target_user.get('last_name', 'N/A')}\n"
                    text += f"🔗 Username: @{target_user.get('username', 'N/A')}\n"
                    text += f"📅 Joined: {target_user.get('created_at', 'N/A')}\n"
                    
                    plan_id = target_user.get('subscription_plan_id')
                    expiry = target_user.get('subscription_expiry')
                    if plan_id and expiry:
                        plan = db.get_plan(plan_id)
                        text += f"\n📋 <b>Subscription</b>\n"
                        text += f"📦 Plan: {plan['name'] if plan else 'Unknown'}\n"
                        text += f"⏳ Expires: {expiry[:16] if expiry else 'N/A'}"
                    else:
                        text += f"\n📋 <b>Subscription</b>\n❌ No active subscription"
                    
                    uname = target_user.get('username')
                    if uname:
                        profile_link = f"https://t.me/{uname}"
                    else:
                        profile_link = f"tg://user?id={target_user_id}"
                    
                    kb = types.InlineKeyboardMarkup(row_width=1)
                    kb.add(types.InlineKeyboardButton("🔗 Open Profile", url=profile_link))
                    kb.add(types.InlineKeyboardButton("🔙 Back to Users", callback_data="admin_users"))
                    
                    safe_edit(call.message.chat.id, call.message.message_id, text, reply_markup=kb)
                else:
                    bot.answer_callback_query(call.id, "❌ User not found!")
        
        # ========== ADMIN PLANS ==========
        elif data == "admin_plans":
            if is_admin(user_id):
                text = "📋 <b>Plan Management</b>\n\nManage your subscription plans:"
                safe_edit(call.message.chat.id, call.message.message_id, text, 
                         reply_markup=admin_plans_keyboard())
        
        elif data == "admin_add_plan":
            if is_admin(user_id):
                user_data[user_id] = {'add_plan': True, 'step': 'name'}
                safe_edit(call.message.chat.id, call.message.message_id,
                         "➕ <b>Add New Plan</b>\n\nStep 1/5: Enter plan name:",
                         reply_markup=types.InlineKeyboardMarkup().add(
                         types.InlineKeyboardButton("🔙 Cancel", callback_data="admin_plans")))
        
        elif data == "admin_edit_plan_list":
            if is_admin(user_id):
                plans = db.get_all_plans()
                if plans:
                    safe_edit(call.message.chat.id, call.message.message_id,
                             "📝 Select plan to edit:",
                             reply_markup=plan_list_keyboard("admin_edit_plan"))
                else:
                    bot.answer_callback_query(call.id, "No plans!")
        
        elif data.startswith("admin_edit_plan_"):
            if is_admin(user_id):
                plan_id = int(data.split("_")[3])
                plan = db.get_plan(plan_id)
                if plan:
                    text = f"<b>📝 Editing: {plan['name']}</b>\n\n"
                    text += f"💰 Price: ₹{int(plan['price'])}\n"
                    text += f"🔗 Link: {plan.get('channel_link', 'Not set')}\n"
                    desc = plan.get('description', 'Not set')
                    text += f"📝 Content: {desc}\n"
                    text += f"📎 Media: {len(db.get_plan_media(plan_id))} items"
                    safe_edit(call.message.chat.id, call.message.message_id, text,
                             reply_markup=edit_plan_keyboard(plan_id))
                else:
                    bot.answer_callback_query(call.id, "Plan not found!")
        
        elif data == "admin_toggle_plan_list":
            if is_admin(user_id):
                plans = db.get_all_plans(active_only=False)
                if plans:
                    safe_edit(call.message.chat.id, call.message.message_id,
                             "👁️ <b>Hide / Show Plan</b>\n\n🟢 Visible  |  🔴 Hidden\n\nSelect a plan:",
                             reply_markup=plan_list_keyboard("admin_toggle_plan"))
                else:
                    bot.answer_callback_query(call.id, "No plans!")

        elif data.startswith("admin_toggle_plan_"):
            if is_admin(user_id):
                plan_id = int(data.split("_")[3])
                plan = db.get_plan(plan_id)
                if plan:
                    currently_visible = int(plan.get('is_active', 1)) == 1
                    db.set_plan_visibility(plan_id, not currently_visible)
                    state = "shown" if not currently_visible else "hidden"
                    bot.answer_callback_query(call.id, f"✅ Plan {state}!")
                    safe_edit(call.message.chat.id, call.message.message_id,
                             "👁️ <b>Hide / Show Plan</b>\n\n🟢 Visible  |  🔴 Hidden\n\nSelect a plan:",
                             reply_markup=plan_list_keyboard("admin_toggle_plan"))
                else:
                    bot.answer_callback_query(call.id, "Plan not found!")
        
        elif data == "admin_delete_plan_list":
            if is_admin(user_id):
                plans = db.get_all_plans()
                if plans:
                    safe_edit(call.message.chat.id, call.message.message_id,
                             "🗑️ Select plan to delete:",
                             reply_markup=plan_list_keyboard("admin_delete_plan"))
                else:
                    bot.answer_callback_query(call.id, "No plans!")
        
        elif data.startswith("admin_delete_plan_"):
            if is_admin(user_id):
                plan_id = int(data.split("_")[3])
                db.delete_plan(plan_id)
                bot.answer_callback_query(call.id, "✅ Plan deleted!")
                safe_edit(call.message.chat.id, call.message.message_id,
                         "📋 <b>Plan Management</b>", 
                         reply_markup=admin_plans_keyboard())
        
        # ========== EDIT PLAN FIELDS ==========
        elif data.startswith("edit_color_"):
            if is_admin(user_id):
                plan_id = int(data.split("_")[2])
                plan = db.get_plan(plan_id)
                if plan:
                    cur = (plan.get('btn_color') or '').strip()
                    nxt = PLAN_COLOR_ORDER[(PLAN_COLOR_ORDER.index(cur) + 1) % len(PLAN_COLOR_ORDER)] \
                        if cur in PLAN_COLOR_ORDER else ''
                    db.update_plan(plan_id, btn_color=nxt)
                    bot.answer_callback_query(call.id, "🎨 " + PLAN_COLOR_LABEL[nxt])
                    try:
                        bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id,
                                                      reply_markup=edit_plan_keyboard(plan_id))
                    except Exception as e:
                        logger.debug(f"edit color refresh: {e}")

        elif data.startswith("edit_name_"):
            if is_admin(user_id):
                plan_id = int(data.split("_")[2])
                user_data[user_id] = {'edit_plan': plan_id, 'field': 'name'}
                safe_edit(call.message.chat.id, call.message.message_id,
                         "✏️ Send new plan name:",
                         reply_markup=types.InlineKeyboardMarkup().add(
                         types.InlineKeyboardButton("🔙 Cancel", callback_data=f"admin_edit_plan_{plan_id}")))
        
        elif data.startswith("edit_price_"):
            if is_admin(user_id):
                plan_id = int(data.split("_")[2])
                user_data[user_id] = {'edit_plan': plan_id, 'field': 'price'}
                safe_edit(call.message.chat.id, call.message.message_id,
                         "💰 Send new price (in ₹):",
                         reply_markup=types.InlineKeyboardMarkup().add(
                         types.InlineKeyboardButton("🔙 Cancel", callback_data=f"admin_edit_plan_{plan_id}")))
        
        elif data.startswith("edit_validity_"):
            if is_admin(user_id):
                plan_id = int(data.split("_")[2])
                user_data[user_id] = {'edit_plan': plan_id, 'field': 'validity'}
                safe_edit(call.message.chat.id, call.message.message_id,
                         "📅 Send new validity (in days):",
                         reply_markup=types.InlineKeyboardMarkup().add(
                         types.InlineKeyboardButton("🔙 Cancel", callback_data=f"admin_edit_plan_{plan_id}")))
        
        elif data.startswith("edit_link_"):
            if is_admin(user_id):
                plan_id = int(data.split("_")[2])
                user_data[user_id] = {'edit_plan': plan_id, 'field': 'link'}
                safe_edit(call.message.chat.id, call.message.message_id,
                         "🔗 Send channel link:\n\nExample: https://t.me/yourchannel",
                         reply_markup=types.InlineKeyboardMarkup().add(
                         types.InlineKeyboardButton("🔙 Cancel", callback_data=f"admin_edit_plan_{plan_id}")))
        
        elif data.startswith("edit_description_"):
            if is_admin(user_id):
                plan_id = int(data.split("_")[2])
                user_data[user_id] = {'edit_plan': plan_id, 'field': 'description'}
                safe_edit(call.message.chat.id, call.message.message_id,
                         "📝 Send content description:\n\nExample: 40000+ videos",
                         reply_markup=types.InlineKeyboardMarkup().add(
                         types.InlineKeyboardButton("🔙 Cancel", callback_data=f"admin_edit_plan_{plan_id}")))
        
        elif data.startswith("edit_media_"):
            if is_admin(user_id):
                plan_id = int(data.split("_")[2])
                user_data[user_id] = {'add_media': plan_id, 'media_count': 0}
                safe_edit(call.message.chat.id, call.message.message_id,
                         "📎 Send 5 videos or photos for this plan.\n\nSend media one by one:",
                         reply_markup=types.InlineKeyboardMarkup().add(
                         types.InlineKeyboardButton("✅ Done", callback_data=f"media_done_{plan_id}"),
                         types.InlineKeyboardButton("🔙 Cancel", callback_data=f"admin_edit_plan_{plan_id}")))
        
        elif data.startswith("media_done_"):
            if is_admin(user_id):
                plan_id = int(data.split("_")[2])
                bot.answer_callback_query(call.id, "✅ Media added!")
                plan = db.get_plan(plan_id)
                if plan:
                    text = f"<b>📝 Editing: {plan['name']}</b>\n\n"
                    text += f"💰 Price: ₹{int(plan['price'])}\n"
                    text += f"🔗 Link: {plan.get('channel_link', 'Not set')}\n"
                    desc = plan.get('description', 'Not set')
                    text += f"📝 Content: {desc}\n"
                    text += f"📎 Media: {len(db.get_plan_media(plan_id))} items"
                    safe_edit(call.message.chat.id, call.message.message_id, text,
                             reply_markup=edit_plan_keyboard(plan_id))
        
        # ========== ADMIN SETTINGS ==========
        elif data == "admin_welcome_img":
            if is_admin(user_id):
                user_data[user_id] = {'setting': 'welcome_image'}
                safe_edit(call.message.chat.id, call.message.message_id,
                         "🖼️ Send new welcome image:",
                         reply_markup=types.InlineKeyboardMarkup().add(
                         types.InlineKeyboardButton("🔙 Cancel", callback_data="admin_panel")))
        
        elif data == "admin_welcome_video":
            if is_admin(user_id):
                user_data[user_id] = {'setting': 'welcome_video'}
                safe_edit(call.message.chat.id, call.message.message_id,
                         "🎬 Send new welcome video:",
                         reply_markup=types.InlineKeyboardMarkup().add(
                         types.InlineKeyboardButton("🔙 Cancel", callback_data="admin_panel")))
        
        # ========== ADMIN WELCOME VIDEOS (NEW) ==========
        elif data == "admin_welcome_videos":
            if is_admin(user_id):
                videos = db.get_welcome_videos()
                text = f"<b>🎬 Welcome Videos</b> ({len(videos)}/5)\n\n"
                if videos:
                    for v in videos:
                        text += f"#{v['order_num']} • Video ID: <code>{v['file_id'][:10]}...</code>\n"
                else:
                    text += "No videos set yet. Send up to 5 videos."
                
                safe_edit(call.message.chat.id, call.message.message_id, text,
                         reply_markup=welcome_videos_keyboard())
        
        elif data == "add_welcome_video":
            if is_admin(user_id):
                videos = db.get_welcome_videos()
                if len(videos) >= 5:
                    bot.answer_callback_query(call.id, "❌ Maximum 5 videos allowed!")
                    return
                user_data[user_id] = {'add_welcome_video': True}
                safe_edit(call.message.chat.id, call.message.message_id,
                         "📤 Send a video to add as welcome video.\n\n"
                         f"📊 Current: {len(videos)}/5 videos",
                         reply_markup=types.InlineKeyboardMarkup().add(
                         types.InlineKeyboardButton("🔙 Cancel", callback_data="admin_welcome_videos")))
        
        elif data.startswith("del_welcome_vid_"):
            if is_admin(user_id):
                vid = int(data.split("_")[3])
                db.delete_welcome_video(vid)
                bot.answer_callback_query(call.id, "🗑️ Video deleted!")
                videos = db.get_welcome_videos()
                text = f"<b>🎬 Welcome Videos</b> ({len(videos)}/5)\n\n"
                if videos:
                    for v in videos:
                        text += f"#{v['order_num']} • Video ID: <code>{v['file_id'][:10]}...</code>\n"
                else:
                    text += "No videos set yet. Send up to 5 videos."
                safe_edit(call.message.chat.id, call.message.message_id, text,
                         reply_markup=welcome_videos_keyboard())
        
        elif data == "clear_welcome_videos":
            if is_admin(user_id):
                db.clear_welcome_videos()
                bot.answer_callback_query(call.id, "🗑️ All videos cleared!")
                text = "<b>🎬 Welcome Videos</b> (0/5)\n\nNo videos set yet. Send up to 5 videos."
                safe_edit(call.message.chat.id, call.message.message_id, text,
                         reply_markup=welcome_videos_keyboard())
        
        elif data == "admin_welcome_text":
            if is_admin(user_id):
                user_data[user_id] = {'setting': 'welcome_text'}
                safe_edit(call.message.chat.id, call.message.message_id,
                         "📝 Send the complete welcome text in one message.\n\n"
                         "You can place as many Telegram Premium Custom Emojis as you want anywhere in the text, and use normal Telegram text formatting too.\n\n"
                         "The text and its emoji formatting will be saved together:",
                         reply_markup=types.InlineKeyboardMarkup().add(
                         types.InlineKeyboardButton("🔙 Cancel", callback_data="admin_panel")))
        
        elif data == "admin_upi":
            if is_admin(user_id):
                user_data[user_id] = {'setting': 'upi_id'}
                safe_edit(call.message.chat.id, call.message.message_id,
                         "💰 Send UPI ID:\n\nExample: premium@upi",
                         reply_markup=types.InlineKeyboardMarkup().add(
                         types.InlineKeyboardButton("🔙 Cancel", callback_data="admin_panel")))
        
        elif data == "admin_bot_name":
            if is_admin(user_id):
                user_data[user_id] = {'setting': 'bot_name'}
                safe_edit(call.message.chat.id, call.message.message_id,
                         "🏷️ Send new bot name:",
                         reply_markup=types.InlineKeyboardMarkup().add(
                         types.InlineKeyboardButton("🔙 Cancel", callback_data="admin_panel")))
        
        elif data == "admin_broadcast":
            if is_admin(user_id):
                user_data[user_id] = {'broadcast': True}
                kb = types.InlineKeyboardMarkup(row_width=1)
                kb.add(types.InlineKeyboardButton("🔄 Refresh Status", callback_data="admin_broadcast_status"))
                kb.add(types.InlineKeyboardButton("🔙 Cancel", callback_data="admin_panel"))
                safe_edit(call.message.chat.id, call.message.message_id,
                         "📢 <b>Broadcast Message</b>\n\nSend message, photo, video, or document to ALL users.\n\n" + _status_text('📊 Current Broadcast Status'),
                         reply_markup=kb)
        
        # ========== EXPORT DATABASE ==========
        elif data == "admin_export_db":
            if is_admin(user_id):
                try:
                    export_data = db.export_database()
                    json_str = json.dumps(export_data, indent=2, default=str)
                    file_data = io.BytesIO(json_str.encode('utf-8'))
                    file_data.name = f"database_export_{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.json"
                    
                    bot.send_document(user_id, file_data, caption="📤 Database export complete!\n\n✅ Users data\n✅ Plans with media\n✅ Welcome videos")
                    
                    safe_edit(call.message.chat.id, call.message.message_id,
                             f"<b>⚙️ Admin Panel</b>\n\n📤 Database exported successfully!",
                             reply_markup=admin_keyboard())
                    bot.answer_callback_query(call.id, "✅ Export complete!")
                except Exception as e:
                    logger.error(f"Export error: {e}")
                    bot.answer_callback_query(call.id, f"❌ Export error: {str(e)}")
        
        # ========== IMPORT DATABASE ==========
        elif data == "admin_import_db":
            if is_admin(user_id):
                user_data[user_id] = {'import_db': True}
                safe_edit(call.message.chat.id, call.message.message_id,
                         "📥 <b>Import Database</b>\n\nSend the JSON file you exported earlier.\n\n⚠️ This will replace existing Users and Plans data!",
                         reply_markup=types.InlineKeyboardMarkup().add(
                         types.InlineKeyboardButton("🔙 Cancel", callback_data="admin_panel")))
        
        # ========== ADMIN PAYMENTS ==========
        elif data == "admin_payments":
            if is_admin(user_id):
                pending = db.get_pending_payments()
                if pending:
                    kb = types.InlineKeyboardMarkup(row_width=1)
                    for p in pending:
                        name = p.get('username') or p.get('first_name', 'Unknown')
                        kb.add(types.InlineKeyboardButton(f"🕐 {name} - ₹{int(p['amount'])}",
                                 callback_data=f"pview_{p['payment_id']}"))
                    kb.add(types.InlineKeyboardButton("🔙 Back", callback_data="admin_panel"))
                    safe_edit(call.message.chat.id, call.message.message_id, 
                             f"<b>💳 Pending Payments</b> ({len(pending)})", reply_markup=kb)
                else:
                    kb = types.InlineKeyboardMarkup(row_width=1)
                    kb.add(types.InlineKeyboardButton("🔙 Back", callback_data="admin_panel"))
                    safe_edit(call.message.chat.id, call.message.message_id,
                             "✅ No pending payments", reply_markup=kb)
        
        elif data.startswith("pview_"):
            if is_admin(user_id):
                pid = int(data.split("_")[1])
                payment = db.get_payment(pid)
                if payment:
                    user = db.get_user(payment['user_id'])
                    plan = db.get_plan(payment['plan_id'])
                    text = f"<b>💳 Payment #{pid}</b>\n\n"
                    text += f"👤 User: {user.get('first_name', 'Unknown')}\n"
                    text += f"🆔 Chat ID: <code>{payment['user_id']}</code>\n"
                    text += f"📋 Plan: {plan['name'] if plan else 'Unknown'}\n"
                    text += f"💰 Amount: ₹{int(payment['amount'])}\n"
                    text += f"📅 Date: {payment['created_at'][:16]}\n"
                    text += f"📌 Status: <b>{payment['status'].upper()}</b>"
                    
                    kb = types.InlineKeyboardMarkup(row_width=2)
                    if payment['status'] == 'pending':
                        kb.row(
                            types.InlineKeyboardButton("✅ Approve", callback_data=f"approve_{pid}"),
                            types.InlineKeyboardButton("❌ Reject", callback_data=f"reject_{pid}")
                        )
                    else:
                        kb.add(types.InlineKeyboardButton(
                            f"📌 Already {payment['status'].upper()}",
                            callback_data="noop"
                        ))
                    kb.add(types.InlineKeyboardButton("🔙 Back", callback_data="admin_payments"))
                    safe_edit(call.message.chat.id, call.message.message_id, text, reply_markup=kb)
                    if payment.get('screenshot_file_id'):
                        safe_photo(user_id, payment['screenshot_file_id'], "📱 Payment Screenshot")
                else:
                    bot.answer_callback_query(call.id, "Payment not found!")
        
        # ========== APPROVE PAYMENT ==========
        elif data.startswith("approve_"):
            if not is_admin(user_id):
                bot.answer_callback_query(call.id, "❌ Unauthorized!")
                return
            
            try:
                pid = int(data.split("_")[1])
                logger.info(f"Admin {user_id} approving payment {pid}")
                
                success, result = db.approve_payment(pid)
                
                if not success:
                    bot.answer_callback_query(call.id, f"❌ {result}")
                    return
                
                payment = db.get_payment(pid)
                if payment:
                    user = db.get_user(payment['user_id'])
                    plan = db.get_plan(payment['plan_id'])
                    
                    if user and plan:
                        # Notify the buyer only after the database approval has committed.
                        try:
                            # Clean approval message. The JOIN button always uses the
                            # channel/invite link configured specifically for this plan.
                            channel_link = str(plan.get('channel_link') or '').strip()
                            approval_kb = None
                            if channel_link:
                                approval_kb = types.InlineKeyboardMarkup(row_width=1)
                                approval_kb.add(
                                    types.InlineKeyboardButton(
                                        "🚀 CLICK TO JOIN 🔗",
                                        url=channel_link
                                    )
                                )

                            bot.send_message(
                                payment['user_id'],
                                f"🎉 <b>PAYMENT APPROVED</b> ✅\n\n"
                                f"💎 <b>PLAN NAME:</b> {plan['name']}\n\n"
                                f"🔐 <b>ACCESS GRANTED</b> 🚀\n\n"
                                f"👇 <b>Join your premium channel below</b> 👇",
                                reply_markup=approval_kb,
                                parse_mode='HTML'
                            )
                        except Exception as notify_error:
                            logger.error(f"Approval notification failed for user {payment['user_id']}: {notify_error}")

                    # Send the new-purchase notification (with the payment screenshot) to ALL registered users.
                    # The keyboard contains the same live plan list shown by /start.
                    try:
                        broadcast_new_purchase(
                            plan['name'] if plan else 'a premium plan',
                            payment.get('screenshot_file_id') if payment else None
                        )
                    except Exception as e:
                        logger.error(f"New purchase broadcast failed for payment #{pid}: {e}")

                    # Automatically publish the approved payment to the configured Proof Channel.
                    threading.Thread(
                        target=publish_payment_proof,
                        args=(payment, plan),
                        daemon=True
                    ).start()
                
                bot.answer_callback_query(call.id, "✅ Payment Approved Successfully!")
                logger.info(f"Payment {pid} approved by admin {user_id}")
                
                refresh_payment_list(call.message.chat.id, call.message.message_id, user_id)
                
            except ValueError as e:
                logger.error(f"Approve payment error: {e}")
                bot.answer_callback_query(call.id, "❌ Invalid payment ID!")
            except Exception as e:
                logger.error(f"Approve payment error: {e}")
                bot.answer_callback_query(call.id, "❌ Error approving payment!")
        
        # ========== REJECT PAYMENT ==========
        elif data.startswith("reject_"):
            if not is_admin(user_id):
                bot.answer_callback_query(call.id, "❌ Unauthorized!")
                return
            
            try:
                pid = int(data.split("_")[1])
                logger.info(f"Admin {user_id} rejecting payment {pid}")
                
                user_data[user_id] = {'reject_payment': pid, 'reject_message_id': call.message.message_id}
                bot.answer_callback_query(call.id, "📝 Please send rejection reason:")
                bot.send_message(user_id, "📝 Send the rejection reason for this payment:")
                
            except ValueError as e:
                logger.error(f"Reject payment error: {e}")
                bot.answer_callback_query(call.id, "❌ Invalid payment ID!")
            except Exception as e:
                logger.error(f"Reject payment error: {e}")
                bot.answer_callback_query(call.id, "❌ Error rejecting payment!")
        
    except Exception as e:
        logger.error(f"Callback error: {e}")
        try:
            bot.answer_callback_query(call.id, "❌ Error occurred!")
        except:
            pass

# ==================== MESSAGE HANDLERS ====================

@bot.message_handler(content_types=['photo'])
def handle_photo(msg):
    if is_admin(msg.from_user.id):
        pe_learn(msg)
    user_id = msg.from_user.id
    file_id = msg.photo[-1].file_id
    caption = msg.caption or ""
    
    # Screenshot upload
    if user_id in user_data and 'screenshot_plan' in user_data[user_id]:
        plan_id = user_data[user_id]['screenshot_plan']
        plan = db.get_plan(plan_id)
        if plan:
            pid = db.add_payment(user_id, plan_id, plan['price'], file_id)
            bot.reply_to(msg, "✅ Payment screenshot received!\nAdmin will review shortly.")
            
            payment = db.get_payment(pid)
            if payment:
                user = db.get_user(user_id)
                text = f"<b>💳 New Payment</b>\n\n"
                text += f"👤 User: {user.get('first_name', 'Unknown')}\n"
                text += f"🆔 Chat ID: <code>{user_id}</code>\n"
                text += f"📋 Plan: {plan['name']}\n"
                text += f"💰 Amount: ₹{int(plan['price'])}\n"
                if caption:
                    text += f"📝 UTR: {caption}\n"
                text += f"🆔 Payment ID: #{pid}"
                
                kb = types.InlineKeyboardMarkup(row_width=2)
                kb.row(
                    types.InlineKeyboardButton("✅ Approve", callback_data=f"approve_{pid}"),
                    types.InlineKeyboardButton("❌ Reject", callback_data=f"reject_{pid}")
                )
                
                for admin in ADMIN_IDS:
                    try:
                        sent = bot.send_photo(admin, file_id, caption=text, reply_markup=kb)
                        try:
                            # Only NEW PAYMENT notifications are pinned in admin chats.
                            # Approve/Reject actions do not pin anything.
                            bot.pin_chat_message(admin, sent.message_id, disable_notification=True)
                            logger.info(f"New payment notification #{sent.message_id} pinned for admin {admin}")
                        except Exception as pin_error:
                            logger.warning(f"Could not pin new payment notification for admin {admin}: {pin_error}")
                    except Exception as e:
                        logger.error(f"Failed to send notification to admin {admin}: {e}")
            del user_data[user_id]
        return
    
    # Proof media upload
    if user_id in user_data and user_data[user_id].get('add_proof'):
        if not is_admin(user_id):
            del user_data[user_id]
            return
        success, result = db.add_proof_media('photo', file_id)
        bot.reply_to(msg, ('✅ ' if success else '❌ ') + result)
        del user_data[user_id]
        if success:
            proofs = db.get_proof_media()
            safe_send(user_id, f"📸 <b>Proof Settings</b>\n\nProofs: {len(proofs)}/4", reply_markup=proof_settings_keyboard())
        return

    # Settings - Image
    if user_id in user_data and 'setting' in user_data[user_id]:
        key = user_data[user_id]['setting']
        db.set_setting(key, file_id)
        if key == 'welcome_image':
            global WELCOME_IMAGE
            WELCOME_IMAGE = file_id
        bot.reply_to(msg, f"✅ {key.replace('_', ' ').title()} updated!")
        del user_data[user_id]
        return
    
    # Add media to plan
    if user_id in user_data and 'add_media' in user_data[user_id]:
        plan_id = user_data[user_id]['add_media']
        count = user_data[user_id].get('media_count', 0)
        if count < 5:
            db.add_media(plan_id, 'photo', file_id)
            user_data[user_id]['media_count'] = count + 1
            remaining = 5 - (count + 1)
            if remaining > 0:
                bot.reply_to(msg, f"✅ Photo added! ({count+1}/5)\nSend {remaining} more media or click Done.")
            else:
                bot.reply_to(msg, "✅ All 5 media added! Click Done.")
        else:
            bot.reply_to(msg, "❌ Already 5 media added! Click Done to finish.")
        return
    
    # Broadcast
    if user_id in user_data and user_data[user_id].get('broadcast'):
        position, status = enqueue_broadcast({'kind': 'photo', 'file_id': file_id, 'caption': msg.caption or ''})
        bot.reply_to(msg, f"✅ Broadcast queued in background!\n📢 Queue position: {position}\n👥 Total: {status['total']}\n📤 Sent: 0\n⏳ Remaining: {status['total']}")
        del user_data[user_id]

@bot.message_handler(content_types=['video'])
def handle_video(msg):
    if is_admin(msg.from_user.id):
        pe_learn(msg)
    user_id = msg.from_user.id
    file_id = msg.video.file_id
    
    # Proof media upload
    if user_id in user_data and user_data[user_id].get('add_proof'):
        if not is_admin(user_id):
            del user_data[user_id]
            return
        success, result = db.add_proof_media('video', file_id)
        bot.reply_to(msg, ('✅ ' if success else '❌ ') + result)
        del user_data[user_id]
        if success:
            proofs = db.get_proof_media()
            safe_send(user_id, f"📸 <b>Proof Settings</b>\n\nProofs: {len(proofs)}/4", reply_markup=proof_settings_keyboard())
        return

    # Add welcome video (NEW)
    if user_id in user_data and user_data[user_id].get('add_welcome_video'):
        success, result = db.add_welcome_video(file_id)
        bot.reply_to(msg, result)
        if success:
            videos = db.get_welcome_videos()
            text = f"<b>🎬 Welcome Videos</b> ({len(videos)}/5)\n\n"
            if videos:
                for v in videos:
                    text += f"#{v['order_num']} • Video ID: <code>{v['file_id'][:10]}...</code>\n"
            else:
                text += "No videos set yet. Send up to 5 videos."
            safe_send(user_id, text, reply_markup=welcome_videos_keyboard())
        del user_data[user_id]
        return
    
    # Settings - Video
    if user_id in user_data and 'setting' in user_data[user_id]:
        key = user_data[user_id]['setting']
        if key == 'welcome_video':
            db.set_setting('welcome_video', file_id)
            global WELCOME_VIDEO
            WELCOME_VIDEO = file_id
            bot.reply_to(msg, "✅ Welcome video updated!")
            del user_data[user_id]
        return
    
    # Add media to plan
    if user_id in user_data and 'add_media' in user_data[user_id]:
        plan_id = user_data[user_id]['add_media']
        count = user_data[user_id].get('media_count', 0)
        if count < 5:
            db.add_media(plan_id, 'video', file_id)
            user_data[user_id]['media_count'] = count + 1
            remaining = 5 - (count + 1)
            if remaining > 0:
                bot.reply_to(msg, f"✅ Video added! ({count+1}/5)\nSend {remaining} more media or click Done.")
            else:
                bot.reply_to(msg, "✅ All 5 media added! Click Done.")
        else:
            bot.reply_to(msg, "❌ Already 5 media added! Click Done to finish.")
        return
    
    # Broadcast
    if user_id in user_data and user_data[user_id].get('broadcast'):
        position, status = enqueue_broadcast({'kind': 'video', 'file_id': file_id, 'caption': msg.caption or ''})
        bot.reply_to(msg, f"✅ Broadcast queued in background!\n📢 Queue position: {position}\n👥 Total: {status['total']}\n📤 Sent: 0\n⏳ Remaining: {status['total']}")
        del user_data[user_id]

@bot.message_handler(content_types=['document'])
def handle_document(msg):
    if is_admin(msg.from_user.id):
        pe_learn(msg)
    user_id = msg.from_user.id
    file_id = msg.document.file_id
    file_name = msg.document.file_name or ''
    
    # Import Database
    if user_id in user_data and user_data[user_id].get('import_db'):
        if file_name.endswith('.json'):
            try:
                file_info = bot.get_file(file_id)
                downloaded_file = bot.download_file(file_info.file_path)
                json_str = downloaded_file.decode('utf-8')
                import_data = json.loads(json_str)
                
                success, error = db.import_database(import_data)
                
                if success:
                    global WELCOME_IMAGE, WELCOME_VIDEO, WELCOME_TEXT, BOT_NAME, UPI_ID
                    WELCOME_IMAGE = db.get_setting('welcome_image')
                    WELCOME_VIDEO = db.get_setting('welcome_video')
                    WELCOME_TEXT = db.get_setting('welcome_text')
                    BOT_NAME = db.get_setting('bot_name')
                    UPI_ID = db.get_setting('upi_id')
                    
                    bot.reply_to(msg, "✅ Database imported successfully!\n\n✅ Users restored\n✅ Plans with media restored\n✅ Welcome videos restored")
                    
                    try:
                        safe_send(user_id, f"<b>⚙️ Admin Panel</b>\n\n📥 Import complete!", reply_markup=admin_keyboard())
                    except:
                        pass
                else:
                    bot.reply_to(msg, f"❌ Import failed: {error}")
                
                del user_data[user_id]
                
            except json.JSONDecodeError as e:
                bot.reply_to(msg, f"❌ Invalid JSON file: {str(e)}")
                del user_data[user_id]
            except Exception as e:
                logger.error(f"Import error: {e}")
                bot.reply_to(msg, f"❌ Import error: {str(e)}")
                del user_data[user_id]
        else:
            bot.reply_to(msg, "❌ Please send a JSON file (exported from this bot).")
        return
    
    # Broadcast - Document
    if user_id in user_data and user_data[user_id].get('broadcast'):
        position, status = enqueue_broadcast({'kind': 'document', 'file_id': file_id, 'caption': msg.caption or ''})
        bot.reply_to(msg, f"✅ Broadcast queued in background!\n📢 Queue position: {position}\n👥 Total: {status['total']}\n📤 Sent: 0\n⏳ Remaining: {status['total']}")
        del user_data[user_id]

@bot.message_handler(content_types=['audio', 'voice', 'animation', 'sticker'])
def handle_other_media(msg):
    user_id = msg.from_user.id
    
    if user_id in user_data and user_data[user_id].get('broadcast'):
        kind_map = {'audio': 'audio', 'voice': 'voice', 'animation': 'animation', 'sticker': 'sticker'}
        kind = kind_map.get(msg.content_type)
        media_id = getattr(getattr(msg, msg.content_type, None), 'file_id', None)
        position, status = enqueue_broadcast({'kind': kind, 'file_id': media_id, 'caption': msg.caption or ''})
        bot.reply_to(msg, f"✅ Broadcast queued in background!\n📢 Queue position: {position}\n👥 Total: {status['total']}\n📤 Sent: 0\n⏳ Remaining: {status['total']}")
        del user_data[user_id]

@bot.message_handler(func=lambda m: db.is_banned(m.from_user.id) and not is_admin(m.from_user.id), content_types=['text'])
def banned_text(message):
    return

@bot.message_handler(content_types=['text'], func=lambda m: is_admin(m.from_user.id) and m.from_user.id in user_data and user_data[m.from_user.id].get('clone_bot') in ('token','chat_id'))
def handle_clone_input(msg):
    if not ALLOW_CLONING:
        return
    uid=msg.from_user.id; st=user_data.get(uid,{})
    if st.get('clone_bot')=='token':
        token=msg.text.strip()
        if ':' not in token or len(token)<30:
            bot.reply_to(msg,'❌ Invalid token.'); return
        user_data[uid]={'clone_bot':'chat_id','clone_token':token}
        bot.reply_to(msg,'🆔 Now send ADMIN CHAT ID (numbers only).'); return
    try: admin_chat=int(msg.text.strip())
    except: bot.reply_to(msg,'❌ Invalid Chat ID.'); return
    token=st.get('clone_token')
    if not token: user_data.pop(uid,None); return
    import subprocess, shutil
    os.makedirs('clones',exist_ok=True)
    clone_db=os.path.abspath(os.path.join('clones',f'clone_{str(admin_chat).replace("-","neg")}.db'))
    shutil.copy2(os.path.abspath(DATABASE_PATH),clone_db)
    conn=sqlite3.connect(clone_db); cur=conn.cursor(); cur.execute('DELETE FROM users'); cur.execute('DELETE FROM payments'); conn.commit(); conn.close()
    env=os.environ.copy(); env.update({'BOT_TOKEN':token,'ADMIN_IDS':str(admin_chat),'DATABASE_PATH':clone_db,'PORT':'0','ALLOW_CLONING':'0'})
    logf=open(os.path.abspath(os.path.join('clones',f'clone_{admin_chat}.log')),'ab')
    try:
        proc=subprocess.Popen([sys.executable,os.path.abspath(__file__)],env=env,stdout=logf,stderr=logf,start_new_session=True)
        clone_processes[token]=proc; user_data.pop(uid,None)
        bot.reply_to(msg,f'✅ <b>CLONE STARTED!</b>\n🤖 Admin: <code>{admin_chat}</code>\n📦 Plans, media and settings copied. Users/payments not copied.')
    except Exception as e: bot.reply_to(msg,f'❌ Clone failed: <code>{e}</code>')

@bot.message_handler(func=lambda m: True, content_types=['text'])
def handle_text(msg):
    if is_admin(msg.from_user.id):
        pe_learn(msg)
    user_id = msg.from_user.id
    
    # ===== REJECT PAYMENT REASON =====
    if user_id in user_data and 'reject_payment' in user_data[user_id]:
        pid = user_data[user_id]['reject_payment']
        reason = msg.text
        msg_id = user_data[user_id].get('reject_message_id')
        
        logger.info(f"Admin {user_id} rejecting payment {pid} with reason: {reason}")
        
        success, result = db.reject_payment(pid, reason)
        
        if not success:
            bot.reply_to(msg, f"❌ {result}")
            del user_data[user_id]
            return
        
        payment = db.get_payment(pid)
        if payment:
            user = db.get_user(payment['user_id'])
            plan = db.get_plan(payment['plan_id'])
            if user and plan:
                text = f"❌ <b>Payment Rejected</b>\n\n"
                text += f"📋 Plan: {plan['name']}\n"
                text += f"💰 Amount: ₹{int(plan['price'])}\n"
                text += f"📝 Reason: {reason}\n\n"
                text += "Please try again with correct payment."
                bot.send_message(payment['user_id'], text)
                logger.info(f"User {payment['user_id']} notified about payment rejection")
        
        bot.reply_to(msg, "✅ Payment rejected and user notified!")
        logger.info(f"Payment {pid} rejected by admin {user_id}")
        
        if msg_id:
            try:
                refresh_payment_list(msg.chat.id, msg_id, user_id)
            except:
                pass
        
        del user_data[user_id]
        return
    
    # ===== ADD PLAN =====
    if user_id in user_data and user_data[user_id].get('add_plan'):
        step = user_data[user_id].get('step')
        
        if step == 'name':
            user_data[user_id]['pname'] = msg.text
            user_data[user_id]['pname_emoji'] = extract_name_emoji(msg)
            user_data[user_id]['step'] = 'price'
            bot.reply_to(msg, "Step 2/5: Enter price (in ₹):")
        
        elif step == 'price':
            try:
                user_data[user_id]['pprice'] = float(msg.text)
                user_data[user_id]['step'] = 'link'
                bot.reply_to(msg, "Step 3/5: Enter channel link:\n\nExample: https://t.me/yourchannel")
            except:
                bot.reply_to(msg, "❌ Invalid price! Enter number:")
        
        elif step == 'link':
            user_data[user_id]['plink'] = msg.text
            user_data[user_id]['step'] = 'description'
            bot.reply_to(msg, "Step 4/5: Enter plan description (content details users will see):")
        
        elif step == 'description':
            user_data[user_id]['pdescription'] = msg_to_html(msg)
            user_data[user_id]['step'] = 'done'
            bot.reply_to(msg, "✅ Plan created!\n\nNow send 5 videos/photos for this plan.\nSend media one by one.")
            
            plan_id = db.add_plan(
                user_data[user_id]['pname'],
                user_data[user_id]['pprice'],
                NO_EXPIRY_DAYS,
                user_data[user_id]['plink'],
                user_data[user_id]['pdescription']
            )
            if user_data[user_id].get('pname_emoji'):
                db.update_plan(plan_id, name_emoji=user_data[user_id]['pname_emoji'])
            user_data[user_id]['add_media'] = plan_id
            user_data[user_id]['media_count'] = 0
            del user_data[user_id]['add_plan']
            del user_data[user_id]['step']
        
        return
    
    # ===== EDIT PLAN =====
    if user_id in user_data and 'edit_plan' in user_data[user_id]:
        plan_id = user_data[user_id]['edit_plan']
        field = user_data[user_id]['field']
        
        if field == 'name':
            db.update_plan(plan_id, name=msg.text, name_emoji=extract_name_emoji(msg))
            bot.reply_to(msg, f"✅ Plan name updated to: {msg.text}" + ("\n💎 Premium emoji button icon saved." if extract_name_emoji(msg) else ""))
        elif field == 'price':
            try:
                db.update_plan(plan_id, price=float(msg.text))
                bot.reply_to(msg, f"✅ Price updated to: ₹{msg.text}")
            except:
                bot.reply_to(msg, "❌ Invalid price!")
        elif field == 'validity':
            try:
                db.update_plan(plan_id, validity_days=int(msg.text))
                bot.reply_to(msg, f"✅ Validity updated to: {msg.text} days")
            except:
                bot.reply_to(msg, "❌ Invalid days!")
        elif field == 'link':
            db.update_plan(plan_id, channel_link=msg.text)
            bot.reply_to(msg, f"✅ Channel link updated!")
        elif field == 'description':
            db.update_plan(plan_id, description=msg_to_html(msg))
            bot.reply_to(msg, f"✅ Content description updated!")
        
        del user_data[user_id]
        return
    
    # ===== SETTINGS =====
    if user_id in user_data and 'setting' in user_data[user_id]:
        key = user_data[user_id]['setting']
        
        if key == 'welcome_text':
            db.set_setting('welcome_text', msg.text or '')
            db.set_setting('welcome_text_custom', '1')
            # Save every Telegram entity (especially custom_emoji_id) with the
            # text. This lets admins add multiple Premium Emojis inline.
            saved_entities = []
            for entity in (msg.entities or []):
                item = {
                    'type': entity.type,
                    'offset': entity.offset,
                    'length': entity.length,
                }
                for field in ('url', 'language', 'custom_emoji_id'):
                    value = getattr(entity, field, None)
                    if value is not None:
                        item[field] = value
                saved_entities.append(item)
            db.set_setting('welcome_entities', json.dumps(saved_entities, ensure_ascii=False))
            global WELCOME_TEXT, WELCOME_ENTITIES
            WELCOME_TEXT = msg.text or ''
            WELCOME_ENTITIES = saved_entities
            bot.reply_to(msg, "✅ Welcome text and all its emoji formatting updated!")
        elif key == 'upi_id':
            db.set_setting('upi_id', msg.text)
            global UPI_ID
            UPI_ID = msg.text
            bot.reply_to(msg, "✅ UPI ID updated!")
        elif key == 'bot_name':
            db.set_setting('bot_name', msg.text)
            global BOT_NAME
            BOT_NAME = msg.text
            bot.reply_to(msg, f"✅ Bot name updated to: {msg.text}")
        elif key == 'proof_channel_id':
            db.set_setting('proof_channel_id', msg.text.strip())
            bot.reply_to(msg, "✅ Proof channel ID / username updated!")
        elif key == 'proof_channel_link':
            db.set_setting('proof_channel_link', msg.text.strip())
            bot.reply_to(msg, "✅ Proof channel link updated!")
        elif key == 'proof_description':
            db.set_setting('proof_description', msg_to_html(msg))
            bot.reply_to(msg, "✅ Proof channel description updated!")
        
        del user_data[user_id]
        return
    
    # ===== BROADCAST =====
    if user_id in user_data and user_data[user_id].get('broadcast'):
        position, status = enqueue_broadcast({'kind': 'message', 'text': msg_to_html(msg)})
        bot.reply_to(msg, f"✅ Broadcast queued in background!\n📢 Queue position: {position}\n👥 Total: {status['total']}\n📤 Sent: 0\n⏳ Remaining: {status['total']}")
        del user_data[user_id]

# ==================== MAIN ====================
def run_bot():
    while bot_running:
        try:
            logger.info("🤖 Bot polling started...")
            bot.infinity_polling(timeout=60, long_polling_timeout=60)
        except Exception as e:
            logger.error(f"Polling error: {e}")
            if bot_running:
                time.sleep(5)

def main():
    logger.info("🚀 Starting Premium Bot...")
    try:
        bot.get_me()
        logger.info("✅ Bot connected")
        try:
            bot.remove_webhook()  # polling se pehle webhook hatao (409 error fix)
            logger.info("🧹 Webhook removed")
        except Exception as e:
            logger.warning(f"remove_webhook failed: {e}")
        
        http_thread = threading.Thread(target=run_http, daemon=True)
        http_thread.start()
        logger.info(f"🌐 HTTP: http://0.0.0.0:{PORT}")
        
        run_bot()
    except KeyboardInterrupt:
        logger.info("🛑 Stopping...")
        global bot_running
        bot_running = False
    except Exception as e:
        logger.error(f"Fatal: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main()