"""
Tech File Store - Telegram Admin Bot (Python)
Bot theke "Add Product": name -> category -> photo -> price -> (optional info) -> review screenshots (min 10) -> file -> Save.
Product Admin Panel er moto same format e Firebase e save hoy, tai Mini App e sathe sathe dekha jay.
File server disk e jay na: Telegram file_id hisebe thake, Mini App er download button bot diye inbox e pathay (Node server).
"""
import os, time, json, hashlib, secrets, base64, html, threading, logging
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("techstore-bot")

# ---------------- CONFIG (Environment Variables) ----------------
BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
DB = os.environ["FIREBASE_DB_URL"].strip().rstrip("/")
DB_SECRET = os.environ.get("FIREBASE_DATABASE_SECRET", "").strip()
ADMIN_IDS = {x.strip() for x in (os.environ.get("ADMIN_IDS") or os.environ.get("ADMIN_TELEGRAM_IDS") or "").split(",") if x.strip()}
APP_URL = os.environ.get("APP_URL", "").strip().rstrip("/")          # Mini App / Node server https URL
MIN_SHOTS = max(1, min(20, int(os.environ.get("BOT_MIN_SCREENSHOTS", "10") or 10)))
MAX_SHOTS = 20
SESSION_TTL = 3 * 3600

TG = f"https://api.telegram.org/bot{BOT_TOKEN}"
TG_FILE = f"https://api.telegram.org/file/bot{BOT_TOKEN}"
OPT_ORDER = ["version", "shortDesc", "description", "demoUrl", "features", "technologies", "tags"]
sessions = {}          # uid -> session dict
summary_due = set()    # uids that need a screenshot-count message after the current batch


# ---------------- Firebase REST ----------------
def _p():
    return {"auth": DB_SECRET} if DB_SECRET else {}


def db_get(path):
    try:
        r = requests.get(f"{DB}/{path}.json", params=_p(), timeout=15)
        return r.json() if r.ok else None
    except Exception:
        return None


def db_put(path, value, timeout=20):
    try:
        return requests.put(f"{DB}/{path}.json", params=_p(), data=json.dumps(value), timeout=timeout).ok
    except Exception:
        return False


def db_post(path, value):
    try:
        r = requests.post(f"{DB}/{path}.json", params=_p(), data=json.dumps(value), timeout=20)
        return r.json().get("name") if r.ok else None
    except Exception:
        return None


def db_delete(path):
    try:
        requests.delete(f"{DB}/{path}.json", params=_p(), timeout=15)
    except Exception:
        pass


# ---------------- Telegram helpers ----------------
def api(method, _t=20, **payload):
    payload = {k: v for k, v in payload.items() if v is not None}
    try:
        return requests.post(f"{TG}/{method}", json=payload, timeout=_t).json()
    except Exception as e:
        return {"ok": False, "description": str(e)}


def esc(s):
    return html.escape(str(s if s is not None else ""))


def send(chat_id, text, markup=None):
    data = {"chat_id": chat_id, "text": text[:4000], "parse_mode": "HTML", "disable_web_page_preview": True}
    if markup:
        data["reply_markup"] = markup
    return api("sendMessage", **data)


def admin_kb():
    rows = [[{"text": "➕ Add Product"}]]
    if APP_URL:
        rows.append([{"text": "🚀 Tech File Store", "web_app": {"url": APP_URL}}])
    return {"keyboard": rows, "resize_keyboard": True}


CANCEL = [{"text": "❌ বাতিল", "callback_data": "ap_cancel"}]
SKIP = [[{"text": "⏭ স্কিপ", "callback_data": "ap_skip"}, {"text": "⏭⏭ বাকি সব স্কিপ", "callback_data": "ap_skipall"}]]


def download_tg_file(file_id, max_bytes=20 * 1024 * 1024):
    info = api("getFile", file_id=file_id)
    path = (info.get("result") or {}).get("file_path")
    if not path:
        return None
    try:
        r = requests.get(f"{TG_FILE}/{path}", timeout=40)
        if not r.ok or len(r.content) > max_bytes:
            return None
        return r.content
    except Exception:
        return None


def sniff_image(b):
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg", "jpg"
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", "png"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None


def save_image(file_id, uid, kind):
    """Same storage as Admin Panel photo upload: uploadedMedia/<id>, served from /api/media/<id>"""
    buf = download_tg_file(file_id)
    if not buf:
        return None
    t = sniff_image(buf)
    if not t:
        return None
    # 1) preferred: let the Mini App server store it (identical to the Admin Panel photo upload)
    st, j = node_post("/api/internal/bot-upload-image",
                      {"base64": base64.b64encode(buf).decode(), "kind": kind, "uploadedBy": uid})
    if st == 200 and j and j.get("ok") and j.get("url"):
        return j["url"]
    if st not in (None, 403, 404):
        log.warning("bot-upload-image failed: %s %s", st, j)
        return None
    # 2) fallback (old server without the endpoint): write straight to Firebase
    now = int(time.time() * 1000)
    media_id = f"img_{base36(now)}_{secrets.token_hex(6)}"
    ok = db_put(f"uploadedMedia/{media_id}", {
        "id": media_id, "kind": kind, "originalName": "telegram-bot-upload",
        "contentType": t[0], "ext": t[1], "size": len(buf),
        "dataBase64": base64.b64encode(buf).decode(), "uploadedBy": uid, "createdAt": now,
    }, timeout=30)
    return f"/api/media/{media_id}" if ok else None


def base36(n):
    chars = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while n:
        n, r = divmod(n, 36)
        out = chars[r] + out
    return out or "0"


def node_post(path, payload, timeout=60):
    """Call the Node (Mini App) server. Returns (status_code, json) or (None, None) when it can't be reached."""
    if not APP_URL:
        return None, None
    secret = hashlib.sha256(("tfs-webhook:" + BOT_TOKEN).encode()).hexdigest()[:40]
    try:
        r = requests.post(f"{APP_URL}{path}", json=payload, headers={"x-bot-secret": secret}, timeout=timeout)
        try:
            return r.status_code, r.json()
        except Exception:
            return r.status_code, None
    except Exception:
        return None, None


def refresh_storefront():
    """Ask the Node server to clear its storefront cache so the new product shows at once (optional)."""
    if not APP_URL:
        return
    secret = hashlib.sha256(("tfs-webhook:" + BOT_TOKEN).encode()).hexdigest()[:40]
    try:
        requests.post(f"{APP_URL}/api/internal/refresh-storefront", headers={"x-bot-secret": secret}, timeout=10)
    except Exception:
        pass


# ---------------- Wizard ----------------
def new_session():
    return {"step": "title", "cats": [], "file": None, "ts": time.time(),
            "d": {"title": "", "category": "", "logo": "", "price": 0, "version": "", "shortDesc": "",
                  "description": "", "demoUrl": "", "features": [], "technologies": [], "tags": [], "previewImages": []}}


def ask(chat_id, s):
    s["ts"] = time.time()
    st = s["step"]
    if st == "title":
        send(chat_id, "🆕 <b>নতুন প্রোডাক্ট</b>\n\n1️⃣ প্রোডাক্টের <b>নাম</b> লিখুন:", {"inline_keyboard": [CANCEL]})
    elif st == "category":
        cats = db_get("categories") or {}
        names = [str(c.get("name", "")).strip() for c in cats.values() if isinstance(c, dict) and c.get("name")]
        s["cats"] = names
        if not names:
            s["step"] = "category_new"
            send(chat_id, "2️⃣ কোনো ক্যাটাগরি নেই। নতুন <b>ক্যাটাগরির নাম</b> লিখুন:", {"inline_keyboard": [CANCEL]})
            return
        rows = []
        for i, n in enumerate(names):
            if i % 2 == 0:
                rows.append([])
            rows[-1].append({"text": n, "callback_data": f"ap_cat:{i}"})
        rows.append(CANCEL)
        send(chat_id, "2️⃣ <b>ক্যাটাগরি</b> বাছুন:", {"inline_keyboard": rows})
    elif st == "logo":
        send(chat_id, "3️⃣ প্রোডাক্টের <b>ফটো</b> পাঠান (ফটো হিসেবে):", {"inline_keyboard": [CANCEL]})
    elif st == "price":
        send(chat_id, "4️⃣ <b>দাম</b> লিখুন (শুধু সংখ্যা, ফ্রি হলে 0):", {"inline_keyboard": [CANCEL]})
    elif st == "opt_ask":
        send(chat_id, "আরও তথ্য (ভার্সন, বিবরণ, ডেমো লিংক, ফিচার, ট্যাগ ইত্যাদি) দেবেন?",
             {"inline_keyboard": [[{"text": "✍️ হ্যাঁ, দেব", "callback_data": "ap_opt_yes"},
                                   {"text": "⏭ স্কিপ করুন", "callback_data": "ap_opt_no"}], CANCEL]})
    elif st in OPT_ORDER:
        prompts = {
            "version": "🔹 <b>ভার্সন</b> লিখুন (যেমন 1.0):",
            "shortDesc": "🔹 <b>সংক্ষিপ্ত বিবরণ</b> লিখুন (১-২ লাইন):",
            "description": "🔹 <b>পুরো বিবরণ</b> লিখুন:",
            "demoUrl": "🔹 <b>ডেমো লিংক</b> (https://...) লিখুন:",
            "features": "🔹 <b>ফিচার</b> লিখুন (প্রতি লাইনে একটা):",
            "technologies": "🔹 <b>টেকনোলজি</b> লিখুন (কমা দিয়ে আলাদা):",
            "tags": "🔹 <b>ট্যাগ</b> লিখুন (কমা দিয়ে আলাদা):",
        }
        send(chat_id, prompts[st], {"inline_keyboard": SKIP})
    elif st == "shots":
        send(chat_id, f"5️⃣ প্রোডাক্টের <b>রিভিউ স্ক্রিনশট</b> পাঠান।\n📸 ন্যূনতম <b>{MIN_SHOTS}টি</b> (সর্বোচ্চ {MAX_SHOTS}টি) "
                      f"একসাথে বা একটা একটা করে পাঠাতে পারেন।\n{MIN_SHOTS}টি হলে ✅ Done বাটন আসবে।",
             {"inline_keyboard": [CANCEL]})
    elif st == "file":
        send(chat_id, "6️⃣ এবার মূল <b>ফাইলটি</b> পাঠান (ZIP/PLP/যেকোনো ফাইল, ডকুমেন্ট বা File হিসেবে)।",
             {"inline_keyboard": [CANCEL]})
    elif st == "confirm":
        d = s["d"]
        send(chat_id,
             f"📝 <b>প্রোডাক্ট রিভিউ</b>\n\nনাম: <b>{esc(d['title'])}</b>\nক্যাটাগরি: {esc(d['category'])}\n"
             f"দাম: {d['price']}\nভার্সন: {esc(d['version'] or '1.0')}\nস্ক্রিনশট: {len(d['previewImages'])}টি\n"
             f"ফাইল: {esc((s['file'] or {}).get('name', '-'))}\n\nসব ঠিক থাকলে Save চাপুন।",
             {"inline_keyboard": [[{"text": "✅ Save Product", "callback_data": "ap_save"}], CANCEL]})


def next_after_opt(step):
    i = OPT_ORDER.index(step)
    return OPT_ORDER[i + 1] if i < len(OPT_ORDER) - 1 else "shots"


def save_product(uid, s):
    d, f = s["d"], s["file"]
    if not f:
        return None, "ফাইল পাওয়া যায়নি।"
    # 1) preferred: Mini App server creates product + file record (same code path as the server uses for everything else)
    st, j = node_post("/api/internal/bot-save-product", {
        "product": d, "uploadedBy": uid,
        "file": {"tgFileId": f["file_id"], "name": f["name"], "size": f["size"]}})
    if st == 200 and j and j.get("ok"):
        return j.get("productId"), None
    if st not in (None, 403, 404):
        log.warning("bot-save-product failed: %s %s", st, j)
        return None, (j or {}).get("error") or "সার্ভারে প্রোডাক্ট সেভ হয়নি। আবার চেষ্টা করুন।"
    # 2) fallback (old server without the endpoint): write straight to Firebase
    now = int(time.time() * 1000)
    rec_id = "zip_tgbot_" + secrets.token_hex(12)
    product = {
        "title": d["title"], "category": d["category"], "vipTierRequired": None, "price": d["price"],
        "version": d["version"] or "1.0", "shortDesc": d["shortDesc"], "description": d["description"],
        "logo": d["logo"], "previewImages": d["previewImages"], "demoUrl": d["demoUrl"],
        "deliveryMethod": "zip", "downloadUrl": "", "downloadFileId": rec_id, "downloadStoragePath": rec_id,
        "downloadFileName": f["name"], "downloadFileSize": f["size"], "downloadFileUploadedAt": now,
        "features": d["features"], "technologies": d["technologies"], "tags": d["tags"], "updatedAt": now,
    }
    pid = db_post("products", product)
    if not pid:
        return None, "ডাটাবেসে প্রোডাক্ট সেভ হয়নি। আবার চেষ্টা করুন।"
    rec = {"fileId": rec_id, "productId": pid, "storageName": f"tgbot_{rec_id}", "originalName": f["name"],
           "contentType": "application/zip", "size": f["size"], "sha256": "", "uploadedBy": uid,
           "uploadedAt": now, "isCurrent": True, "tgFileId": f["file_id"]}
    if not db_put(f"productFiles/{rec_id}", rec):
        db_delete(f"products/{pid}")
        return None, "ফাইলের তথ্য সেভ হয়নি। আবার চেষ্টা করুন।"
    refresh_storefront()
    return pid, None


def on_callback(cb):
    uid = str(cb["from"]["id"])
    chat_id = (cb.get("message") or {}).get("chat", {}).get("id")
    data = cb.get("data", "")
    api("answerCallbackQuery", callback_query_id=cb["id"])
    if not chat_id or not data.startswith("ap_") or uid not in ADMIN_IDS:
        return
    s = sessions.get(uid)
    if data == "ap_cancel":
        sessions.pop(uid, None)
        send(chat_id, "❌ প্রোডাক্ট যোগ করা বাতিল হয়েছে।", admin_kb())
        return
    if not s:
        send(chat_id, "সেশন শেষ, ➕ Add Product চেপে আবার শুরু করুন।", admin_kb())
        return
    st = s["step"]
    if data.startswith("ap_cat:") and st == "category":
        try:
            s["d"]["category"] = s["cats"][int(data[7:])]
        except Exception:
            return
        s["step"] = "logo"
        ask(chat_id, s)
    elif data == "ap_opt_yes" and st == "opt_ask":
        s["step"] = "version"
        ask(chat_id, s)
    elif data == "ap_opt_no" and st == "opt_ask":
        s["step"] = "shots"
        ask(chat_id, s)
    elif data == "ap_skip" and st in OPT_ORDER:
        s["step"] = next_after_opt(st)
        ask(chat_id, s)
    elif data == "ap_skipall" and st in OPT_ORDER:
        s["step"] = "shots"
        ask(chat_id, s)
    elif data == "ap_done" and st == "shots":
        n = len(s["d"]["previewImages"])
        if n < MIN_SHOTS:
            send(chat_id, f"⚠️ ন্যূনতম {MIN_SHOTS}টি স্ক্রিনশট লাগবে। এখন {n}টি আছে, আরও {MIN_SHOTS - n}টি পাঠান।")
            return
        s["step"] = "file"
        ask(chat_id, s)
    elif data == "ap_save" and st == "confirm":
        send(chat_id, "⏳ সেভ হচ্ছে...")
        pid, err = save_product(uid, s)
        if err:
            send(chat_id, f"❌ {esc(err)}", {"inline_keyboard": [[{"text": "🔁 আবার Save", "callback_data": "ap_save"}], CANCEL]})
            return
        title = s["d"]["title"]
        sessions.pop(uid, None)
        mk = {"inline_keyboard": [[{"text": "🚀 মিনি অ্যাপ খুলুন", "web_app": {"url": APP_URL}}]]} if APP_URL else admin_kb()
        send(chat_id, f"✅ প্রোডাক্ট যোগ হয়েছে: <b>{esc(title)}</b>\nমিনি অ্যাপে এখন দেখা যাবে।", mk)


def photo_id_of(msg):
    if msg.get("photo"):
        return msg["photo"][-1]["file_id"]
    doc = msg.get("document")
    if doc and str(doc.get("mime_type", "")).lower() in ("image/jpeg", "image/png", "image/webp"):
        return doc["file_id"]
    return ""


def on_message(msg):
    frm = msg.get("from")
    if not frm or msg.get("chat", {}).get("type") != "private":
        return
    uid, chat_id = str(frm["id"]), msg["chat"]["id"]
    text = (msg.get("text") or "").strip()
    is_admin = uid in ADMIN_IDS

    if text == "/start" or text.startswith("/start "):
        welcome = "✨ <b>Tech File Store</b>-এ স্বাগতম!\n\nনিচের বাটন থেকে মিনি অ্যাপ খুলুন। কেনা ফাইল সরাসরি এই ইনবক্সে চলে আসবে।"
        if is_admin:
            send(chat_id, welcome + "\n\n🛠 অ্যাডমিন: নতুন প্রোডাক্ট যোগ করতে <b>➕ Add Product</b> চাপুন।", admin_kb())
        else:
            send(chat_id, welcome, {"inline_keyboard": [[{"text": "🚀 মিনি অ্যাপ খুলুন", "web_app": {"url": APP_URL}}]]} if APP_URL else None)
        return
    if not is_admin:
        return
    if text in ("/cancel", "❌ Cancel"):
        sessions.pop(uid, None)
        send(chat_id, "❌ বাতিল করা হয়েছে।", admin_kb())
        return
    if text in ("/addproduct", "➕ Add Product"):
        s = new_session()
        sessions[uid] = s
        ask(chat_id, s)
        return

    s = sessions.get(uid)
    if not s:
        return
    if time.time() - s["ts"] > SESSION_TTL:
        sessions.pop(uid, None)
        send(chat_id, "⌛ সেশন শেষ। ➕ Add Product চেপে আবার শুরু করুন।", admin_kb())
        return
    s["ts"] = time.time()
    st, d = s["step"], s["d"]
    pid_ = photo_id_of(msg)

    if st == "title":
        if len(text) < 2:
            send(chat_id, "⚠️ নাম লিখুন (কমপক্ষে ২ অক্ষর)।")
            return
        d["title"] = text[:120]
        s["step"] = "category"
        ask(chat_id, s)
    elif st == "category_new":
        if not text:
            send(chat_id, "⚠️ ক্যাটাগরির নাম লিখুন।")
            return
        db_post("categories", {"name": text[:60], "icon": "tag"})
        d["category"] = text[:60]
        s["step"] = "logo"
        ask(chat_id, s)
    elif st == "logo":
        if not pid_:
            send(chat_id, "⚠️ একটা ফটো পাঠান (ফটো হিসেবে)।")
            return
        url = save_image(pid_, uid, "product_logo")
        if not url:
            send(chat_id, "❌ ফটো সেভ করা যায়নি। JPG/PNG/WEBP ফটো আবার পাঠান।")
            return
        d["logo"] = url
        s["step"] = "price"
        ask(chat_id, s)
    elif st == "price":
        try:
            n = float("".join(c for c in text if c.isdigit() or c == "."))
            assert n >= 0
        except Exception:
            send(chat_id, "⚠️ দাম সংখ্যায় লিখুন (ফ্রি হলে 0)।")
            return
        d["price"] = int(n) if n == int(n) else n
        s["step"] = "opt_ask"
        ask(chat_id, s)
    elif st in OPT_ORDER:
        if not text:
            send(chat_id, "⚠️ লেখা পাঠান, অথবা ⏭ স্কিপ চাপুন।")
            return
        if st == "version":
            d["version"] = text[:30]
        elif st == "shortDesc":
            d["shortDesc"] = text[:300]
        elif st == "description":
            d["description"] = text[:4000]
        elif st == "demoUrl":
            if not text.lower().startswith("https://"):
                send(chat_id, "⚠️ সঠিক https লিংক দিন, অথবা ⏭ স্কিপ চাপুন।")
                return
            d["demoUrl"] = text[:500]
        elif st == "features":
            d["features"] = [x.strip()[:160] for x in text.split("\n") if x.strip()][:30]
        elif st == "technologies":
            d["technologies"] = [x.strip()[:40] for x in text.split(",") if x.strip()][:30]
        elif st == "tags":
            d["tags"] = [x.strip()[:40] for x in text.split(",") if x.strip()][:30]
        s["step"] = next_after_opt(st)
        ask(chat_id, s)
    elif st == "shots":
        if not pid_:
            send(chat_id, "⚠️ স্ক্রিনশট ছবি হিসেবে পাঠান।")
            return
        if len(d["previewImages"]) >= MAX_SHOTS:
            send(chat_id, f"সর্বোচ্চ {MAX_SHOTS}টি স্ক্রিনশট নেওয়া হয়। ✅ Done চাপুন।",
                 {"inline_keyboard": [[{"text": "✅ Done", "callback_data": "ap_done"}]]})
            return
        url = save_image(pid_, uid, "product_preview")
        if not url:
            send(chat_id, "❌ একটা স্ক্রিনশট সেভ হয়নি, ওটা আবার পাঠান।")
            return
        d["previewImages"].append(url)
        summary_due.add((uid, chat_id))
    elif st == "file":
        doc = msg.get("document")
        if not doc or not doc.get("file_id"):
            send(chat_id, "⚠️ ফাইলটি <b>ডকুমেন্ট/File</b> হিসেবে পাঠান (Gallery ছবি/ভিডিও নয়)।")
            return
        s["file"] = {"file_id": doc["file_id"], "name": str(doc.get("file_name") or f"{d['title']}.zip")[:150],
                     "size": int(doc.get("file_size") or 0)}
        s["step"] = "confirm"
        ask(chat_id, s)


def flush_summaries():
    for uid, chat_id in list(summary_due):
        s = sessions.get(uid)
        if not s or s["step"] != "shots":
            continue
        n = len(s["d"]["previewImages"])
        if n >= MIN_SHOTS:
            send(chat_id, f"📸 {n}টি স্ক্রিনশট জমা হয়েছে। আরও পাঠাতে পারেন, অথবা ✅ Done চাপুন।",
                 {"inline_keyboard": [[{"text": "✅ Done", "callback_data": "ap_done"}], CANCEL]})
        else:
            send(chat_id, f"📸 {n}/{MIN_SHOTS} জমা হয়েছে। আরও {MIN_SHOTS - n}টি পাঠান।", {"inline_keyboard": [CANCEL]})
    summary_due.clear()


# ---------------- tiny health server (for Render web service / uptime ping) ----------------
class _H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Tech File Store bot is running")

    def log_message(self, *a):
        pass


def start_health():
    port = os.environ.get("PORT")
    if port:
        threading.Thread(target=lambda: HTTPServer(("0.0.0.0", int(port)), _H).serve_forever(), daemon=True).start()


def main():
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS is empty: nobody can add products!")
    start_health()
    api("deleteWebhook", drop_pending_updates=False)   # polling mode
    log.info("Bot started. Admins: %s", ",".join(sorted(ADMIN_IDS)))
    offset = None
    while True:
        # long polling: Telegram waits up to 50s, our HTTP timeout is 65s
        r = api("getUpdates", 65, offset=offset, allowed_updates=["message", "callback_query"], timeout=50)
        for u in (r.get("result") or []):
            offset = u["update_id"] + 1
            try:
                if "message" in u:
                    on_message(u["message"])
                elif "callback_query" in u:
                    on_callback(u["callback_query"])
            except Exception:
                log.exception("update failed")
        flush_summaries()
        if not r.get("ok"):
            time.sleep(3)


if __name__ == "__main__":
    main()
