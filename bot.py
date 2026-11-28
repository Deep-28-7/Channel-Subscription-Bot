"""
Telegram Paid Channel Subscription Bot
- Multi channel, multi plan (price + days)
- UPI QR per amount, screenshot -> admin approve/reject
- One-time invite link after approval
- Coupons (percent / flat), auto-expiry removal
- Full admin panel (/admin): channels, plans, coupons, UPI, texts
Run:  BOT_TOKEN=xxx ADMIN_IDS=12345,67890 DATABASE_URL=postgres://... CONTACT_USERNAME=@yourname python bot.py
"""
import io, os, time, html, sqlite3, logging
from urllib.parse import quote

import qrcode
from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup as Markup, Update
from telegram.ext import (Application, CommandHandler, CallbackQueryHandler,
                          MessageHandler, ContextTypes, filters)

BOT_TOKEN = os.getenv("BOT_TOKEN", "PUT_YOUR_BOT_TOKEN")
ADMINS = {int(x) for x in os.getenv("ADMIN_IDS", "123456789").split(",") if x.strip()}
DEFAULT_UPI = "acharjee-1@ptaxis"

logging.basicConfig(level=logging.INFO)
esc = html.escape

# ---------------------------------------------------------------- DB
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()   # Postgres URL (Render). Khali ho to local sqlite use hoga
DB_PATH = os.getenv("DB_PATH", "bot.db")
CONTACT = os.getenv("CONTACT_USERNAME", "").strip().lstrip("@")
PG = bool(DATABASE_URL)

if PG:
    import psycopg2
    from psycopg2.extras import RealDictCursor
    db = None
else:
    db = sqlite3.connect(DB_PATH, check_same_thread=False)
    db.row_factory = sqlite3.Row


def execute(sql, args=()):
    global db
    if not PG:
        return db.execute(sql, args)
    sql = sql.replace("?", "%s")
    for attempt in (1, 2):
        try:
            if db is None or db.closed:
                db = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)
                db.autocommit = True
            cur = db.cursor()
            cur.execute(sql, args)
            return cur
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            try:
                db.close()
            except Exception:
                pass
            if attempt == 2:
                raise


PK = "SERIAL PRIMARY KEY" if PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS channels(id {PK}, chat_id BIGINT, name TEXT);
CREATE TABLE IF NOT EXISTS plans(id {PK}, channel_id INTEGER, days INTEGER, price INTEGER);
CREATE TABLE IF NOT EXISTS coupons(code TEXT PRIMARY KEY, kind TEXT, value INTEGER, max_uses INTEGER, used INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS payments(id {PK}, user_id BIGINT, username TEXT, plan_id INTEGER,
    amount INTEGER, coupon TEXT, file_id TEXT, ftype TEXT, status TEXT DEFAULT 'pending', created BIGINT);
CREATE TABLE IF NOT EXISTS subs(user_id BIGINT, channel_id INTEGER, expires BIGINT, PRIMARY KEY(user_id, channel_id));
"""
for _stmt in SCHEMA.split(";"):
    if _stmt.strip():
        execute(_stmt)
if not PG:
    db.commit()

DEFAULTS = {
    "upi": DEFAULT_UPI,
    "payee": "Premium Channels",
    "welcome": "👋 <b>Welcome!</b>\nNeeche saare premium channels ke price aur time diye hain. Channel chuno aur plan select karo.",
    "pay_note": "Upar QR scan karke ya UPI ID pe payment karo, phir payment ka <b>screenshot yahin bhejo</b>.",
    "success": "🎉 Payment approve ho gaya! Neeche aapka one-time join link hai.",
}


def run(sql, args=()):
    if PG and sql.lstrip().upper().startswith("INSERT INTO") and "ON CONFLICT" not in sql.upper():
        return execute(sql + " RETURNING id", args).fetchone()["id"]
    cur = execute(sql, args)
    if not PG:
        db.commit()
        return cur.lastrowid


def q(sql, args=(), one=False):
    cur = execute(sql, args)
    return cur.fetchone() if one else cur.fetchall()


def contact_line():
    return f"\n\n📞 Koi problem ho to contact karo: @{CONTACT}" if CONTACT else ""


def contact_btn():
    return [Btn("📞 Contact / Support", url=f"https://t.me/{CONTACT}")] if CONTACT else None


def get(key):
    r = q("SELECT value FROM settings WHERE key=?", (key,), one=True)
    return r["value"] if r else DEFAULTS[key]


def put(key, val):
    run("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, val))


def is_admin(uid):
    return uid in ADMINS


def plan_label(p):
    return f"{p['days']} Days – ₹{p['price']}"


# ---------------------------------------------------------------- helpers
async def show(update, text, kb=None):
    markup = Markup(kb) if kb else None
    qy = update.callback_query
    if qy:
        try:
            await qy.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
            return
        except Exception:
            await qy.message.reply_text(text, reply_markup=markup, parse_mode="HTML")
    else:
        await update.effective_message.reply_text(text, reply_markup=markup, parse_mode="HTML")


def make_qr(amount, note):
    uri = (f"upi://pay?pa={quote(get('upi'), safe='@')}&pn={quote(get('payee'))}"
           f"&am={amount}&cu=INR&tn={quote(note)}")
    img = qrcode.make(uri)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


def check_coupon(code):
    c = q("SELECT * FROM coupons WHERE code=?", (code.upper(),), one=True)
    if not c:
        return None, "❌ Coupon galat hai."
    if c["max_uses"] and c["used"] >= c["max_uses"]:
        return None, "❌ Is coupon ki limit khatam ho gayi."
    return c, None


def final_price(price, c):
    if not c:
        return price
    if c["kind"] == "percent":
        price = price - price * c["value"] / 100
    else:
        price = price - c["value"]
    return max(1, round(price))


# ---------------------------------------------------------------- user side
async def home(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("await", None)
    chs = q("SELECT * FROM channels ORDER BY id")
    if not chs:
        return await show(update, "Abhi koi channel available nahi hai.")
    text = get("welcome") + "\n\n"
    for c in chs:
        text += f"📺 <b>{esc(c['name'])}</b>\n"
        for p in q("SELECT * FROM plans WHERE channel_id=? ORDER BY days", (c["id"],)):
            text += f"   • {plan_label(p)}\n"
        text += "\n"
    text += contact_line()
    kb = [[Btn(f"📺 {c['name']}", callback_data=f"ch:{c['id']}")] for c in chs]
    kb.append([Btn("📋 My Subscriptions", callback_data="my")])
    if contact_btn():
        kb.append(contact_btn())
    await show(update, text, kb)


async def user_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    await qy.answer()
    d = qy.data.split(":")
    cmd = d[0]
    ud = context.user_data

    if cmd == "home":
        return await home(update, context)

    if cmd == "my":
        rows = q("SELECT s.expires, c.name FROM subs s JOIN channels c ON c.id=s.channel_id WHERE s.user_id=?",
                 (qy.from_user.id,))
        text = "📋 <b>Aapki subscriptions</b>\n\n"
        text += "\n".join(f"• {esc(r['name'])} – {time.strftime('%d %b %Y', time.localtime(r['expires']))} tak"
                          for r in rows) if rows else "Abhi koi active subscription nahi."
        return await show(update, text, [[Btn("⬅️ Back", callback_data="home")]])

    if cmd == "ch":
        c = q("SELECT * FROM channels WHERE id=?", (d[1],), one=True)
        plans = q("SELECT * FROM plans WHERE channel_id=? ORDER BY days", (d[1],))
        kb = [[Btn(plan_label(p), callback_data=f"pl:{p['id']}")] for p in plans]
        kb.append([Btn("⬅️ Back", callback_data="home")])
        return await show(update, f"📺 <b>{esc(c['name'])}</b>\nPlan chuno:", kb)

    if cmd in ("pl", "cp", "pay"):
        pid = int(d[1])
        p = q("SELECT p.*, c.name FROM plans p JOIN channels c ON c.id=p.channel_id WHERE p.id=?", (pid,), one=True)
        if not p:
            return await show(update, "Plan nahi mila.")
        order = ud.get("order")
        if not order or order["plan"] != pid:
            order = ud["order"] = {"plan": pid, "coupon": None}
        coupon = None
        if order["coupon"]:
            coupon, _ = check_coupon(order["coupon"])
        amount = final_price(p["price"], coupon)

        if cmd == "cp":
            ud["await"] = "coupon"
            return await show(update, "🎟 Apna coupon code bhejo:")

        if cmd == "pl":
            text = (f"📺 <b>{esc(p['name'])}</b>\n⏳ {p['days']} Days\n💰 Price: ₹{p['price']}")
            if coupon:
                text += f"\n🎟 Coupon <b>{esc(coupon['code'])}</b> lagaya\n✅ Final: <b>₹{amount}</b>"
            kb = [[Btn("🎟 Coupon lagao", callback_data=f"cp:{pid}")],
                  [Btn(f"💳 Pay ₹{amount}", callback_data=f"pay:{pid}")],
                  [Btn("⬅️ Back", callback_data=f"ch:{p['channel_id']}")]]
            return await show(update, text, kb)

        if cmd == "pay":
            ud["paying"] = {"plan": pid, "amount": amount, "coupon": coupon["code"] if coupon else None}
            caption = (f"💳 <b>₹{amount}</b> pay karo – {esc(p['name'])} ({p['days']} Days)\n\n"
                       f"UPI ID: <code>{esc(get('upi'))}</code>\n\n{get('pay_note')}{contact_line()}")
            await qy.message.reply_photo(make_qr(amount, f"Sub{pid}"), caption=caption, parse_mode="HTML",
                                         reply_markup=Markup([[Btn("❌ Cancel", callback_data="home")]]))


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    mode = ud.get("await")
    uid = update.effective_user.id
    txt = (update.message.text or "").strip()
    if not mode:
        return await home(update, context)

    # ---- user: coupon
    if mode == "coupon":
        ud.pop("await")
        c, err = check_coupon(txt)
        if err:
            return await update.message.reply_text(err)
        ud["order"]["coupon"] = c["code"]
        pid = ud["order"]["plan"]
        p = q("SELECT * FROM plans WHERE id=?", (pid,), one=True)
        amount = final_price(p["price"], c)
        return await update.message.reply_text(
            f"✅ Coupon lag gaya! Final price: ₹{amount}",
            reply_markup=Markup([[Btn(f"💳 Pay ₹{amount}", callback_data=f"pay:{pid}")]]))

    # ---- admin inputs
    if not is_admin(uid):
        return
    ud.pop("await")
    back = Markup([[Btn("⬅️ Admin Panel", callback_data="a:home")]])
    try:
        if mode == "addch":
            m = update.message
            fo = getattr(m, "forward_origin", None)
            if fo is not None and getattr(fo, "chat", None):
                chat_id = fo.chat.id
            else:
                chat_id = int(txt)
            chat = await context.bot.get_chat(chat_id)
            cid = run("INSERT INTO channels(chat_id,name) VALUES(?,?)", (chat_id, chat.title))
            return await m.reply_text(f"✅ Channel add: {chat.title}\nAb plan add karo.",
                                      reply_markup=Markup([[Btn("➕ Plan add", callback_data=f"a:addpl:{cid}")]]))
        if mode.startswith("addpl:"):
            days, price = txt.split()
            run("INSERT INTO plans(channel_id,days,price) VALUES(?,?,?)", (mode.split(":")[1], int(days), int(price)))
            return await update.message.reply_text("✅ Plan add ho gaya.", reply_markup=Markup(
                [[Btn("➕ Ek aur plan", callback_data=f"a:addpl:{mode.split(':')[1]}")],
                 [Btn("⬅️ Admin Panel", callback_data="a:home")]]))
        if mode.startswith("pr:"):
            run("UPDATE plans SET price=? WHERE id=?", (int(txt), mode.split(":")[1]))
            return await update.message.reply_text("✅ Price update ho gaya.", reply_markup=back)
        if mode == "addcp":
            parts = txt.split()
            code, val = parts[0].upper(), parts[1]
            kind = "percent" if val.endswith("%") else "flat"
            max_uses = int(parts[2]) if len(parts) > 2 else 0
            run("INSERT INTO coupons(code,kind,value,max_uses,used) VALUES(?,?,?,?,0) ON CONFLICT(code) DO UPDATE SET "
                "kind=excluded.kind, value=excluded.value, max_uses=excluded.max_uses, used=0",
                (code, kind, int(val.rstrip("%")), max_uses))
            return await update.message.reply_text(f"✅ Coupon {code} ban gaya.", reply_markup=back)
        if mode.startswith("set:"):
            put(mode.split(":")[1], update.message.text_html if mode.split(":")[1] in ("welcome", "pay_note", "success") else txt)
            return await update.message.reply_text("✅ Save ho gaya.", reply_markup=back)
    except Exception as e:
        await update.message.reply_text(f"❌ Format galat hai ya error: {e}", reply_markup=back)


async def photo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    pay = ud.get("paying")
    m = update.message
    if not pay:
        return await m.reply_text("Pehle /start karke plan select karo aur pay karo.")
    if m.photo:
        file_id, ftype = m.photo[-1].file_id, "photo"
    elif m.document and (m.document.mime_type or "").startswith("image"):
        file_id, ftype = m.document.file_id, "doc"
    else:
        return
    u = update.effective_user
    pid = run("INSERT INTO payments(user_id,username,plan_id,amount,coupon,file_id,ftype,created) VALUES(?,?,?,?,?,?,?,?)",
              (u.id, u.username or "", pay["plan"], pay["amount"], pay["coupon"], file_id, ftype, int(time.time())))
    ud.pop("paying", None)
    ud.pop("order", None)
    p = q("SELECT p.*, c.name FROM plans p JOIN channels c ON c.id=p.channel_id WHERE p.id=?", (pay["plan"],), one=True)
    caption = (f"💰 <b>New Payment #{pid}</b>\n👤 {esc(u.full_name)} "
               f"{'(@' + u.username + ')' if u.username else ''} <code>{u.id}</code>\n"
               f"📺 {esc(p['name'])} – {p['days']} Days\n💵 ₹{pay['amount']}"
               + (f"\n🎟 {esc(pay['coupon'])}" if pay["coupon"] else ""))
    kb = Markup([[Btn("✅ Approve", callback_data=f"ok:{pid}"), Btn("❌ Reject", callback_data=f"no:{pid}")]])
    for a in ADMINS:
        try:
            if ftype == "photo":
                await context.bot.send_photo(a, file_id, caption=caption, parse_mode="HTML", reply_markup=kb)
            else:
                await context.bot.send_document(a, file_id, caption=caption, parse_mode="HTML", reply_markup=kb)
        except Exception as e:
            logging.warning("admin notify failed %s: %s", a, e)
    await m.reply_text("✅ Screenshot mil gaya! Admin check karke approve karega, aapko yahin notification aayega." + contact_line())


# ---------------------------------------------------------------- approve / reject
async def decide(update: Update, context: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not is_admin(qy.from_user.id):
        return await qy.answer("Only admin", show_alert=True)
    action, pid = qy.data.split(":")
    p = q("SELECT * FROM payments WHERE id=?", (pid,), one=True)
    if not p or p["status"] != "pending":
        return await qy.answer("Already processed", show_alert=True)
    plan = q("SELECT p.*, c.name, c.chat_id FROM plans p JOIN channels c ON c.id=p.channel_id WHERE p.id=?",
             (p["plan_id"],), one=True)
    await qy.answer()

    if action == "no":
        run("UPDATE payments SET status='rejected' WHERE id=?", (pid,))
        await context.bot.send_message(
            p["user_id"], f"❌ Aapka payment #{pid} <b>approve nahi hua</b>.\nAgar payment ho chuka hai to sahi screenshot ke saath dobara try karo." + contact_line(),
            parse_mode="HTML")
        status = "❌ REJECTED"
    else:
        now = int(time.time())
        cur = q("SELECT expires FROM subs WHERE user_id=? AND channel_id=?", (p["user_id"], plan["channel_id"]), one=True)
        start = cur["expires"] if cur and cur["expires"] > now else now
        expires = start + plan["days"] * 86400
        run("INSERT INTO subs(user_id,channel_id,expires) VALUES(?,?,?) ON CONFLICT(user_id,channel_id) "
            "DO UPDATE SET expires=excluded.expires", (p["user_id"], plan["channel_id"], expires))
        run("UPDATE payments SET status='approved' WHERE id=?", (pid,))
        if p["coupon"]:
            run("UPDATE coupons SET used=used+1 WHERE code=?", (p["coupon"],))
        try:
            await context.bot.unban_chat_member(plan["chat_id"], p["user_id"], only_if_banned=True)
            link = await context.bot.create_chat_invite_link(plan["chat_id"], member_limit=1,
                                                             expire_date=now + 86400)
            await context.bot.send_message(
                p["user_id"],
                f"{get('success')}\n\n📺 <b>{esc(plan['name'])}</b>\n🔗 {link.invite_link}\n\n"
                f"⚠️ Ye link sirf <b>1 baar</b> aur 24 ghante tak chalega.\n"
                f"⏳ Valid till: {time.strftime('%d %b %Y', time.localtime(expires))}" + contact_line(),
                parse_mode="HTML")
            status = "✅ APPROVED"
        except Exception as e:
            status = f"✅ Approved but link error: {e} (bot channel me admin hai?)"

    try:
        await qy.edit_message_caption(caption=(qy.message.caption_html or "") + f"\n\n<b>{status}</b>",
                                      parse_mode="HTML", reply_markup=None)
    except Exception:
        pass


# ---------------------------------------------------------------- expiry job
async def expire_job(context: ContextTypes.DEFAULT_TYPE):
    now = int(time.time())
    rows = q("SELECT s.*, c.chat_id, c.name FROM subs s JOIN channels c ON c.id=s.channel_id WHERE s.expires<?", (now,))
    for r in rows:
        try:
            await context.bot.ban_chat_member(r["chat_id"], r["user_id"])
            await context.bot.unban_chat_member(r["chat_id"], r["user_id"], only_if_banned=True)
        except Exception as e:
            logging.warning("remove failed: %s", e)
        run("DELETE FROM subs WHERE user_id=? AND channel_id=?", (r["user_id"], r["channel_id"]))
        try:
            await context.bot.send_message(
                r["user_id"], f"⏰ <b>{esc(r['name'])}</b> ki subscription khatam ho gayi. Renew ke liye /start dabao." + contact_line(),
                parse_mode="HTML")
        except Exception:
            pass


# ---------------------------------------------------------------- admin panel
async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await admin_home(update, context)


async def admin_home(update, context):
    context.user_data.pop("await", None)
    kb = [[Btn("📺 Channels & Plans", callback_data="a:chs")],
          [Btn("➕ Channel add", callback_data="a:addch")],
          [Btn("🎟 Coupons", callback_data="a:cps")],
          [Btn("⚙️ Settings / Design", callback_data="a:set")],
          [Btn("📊 Stats", callback_data="a:stats")]]
    await show(update, "🛠 <b>Admin Panel</b>", kb)


async def admin_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not is_admin(qy.from_user.id):
        return await qy.answer("Only admin", show_alert=True)
    await qy.answer()
    d = qy.data.split(":")
    cmd = d[1]
    ud = context.user_data
    ud.pop("await", None)
    back = [Btn("⬅️ Admin Panel", callback_data="a:home")]

    if cmd == "home":
        return await admin_home(update, context)

    if cmd == "addch":
        ud["await"] = "addch"
        return await show(update, "Channel ka <b>chat id</b> bhejo (jaise <code>-1001234567890</code>) "
                                  "ya channel ka koi message <b>forward</b> karo.\n\n⚠️ Pehle bot ko us channel me "
                                  "<b>admin</b> banao (invite users permission ke saath).")

    if cmd == "chs":
        kb = [[Btn(f"📺 {c['name']}", callback_data=f"a:ch:{c['id']}")] for c in q("SELECT * FROM channels")]
        kb.append(back)
        return await show(update, "Channel chuno:", kb)

    if cmd == "ch":
        c = q("SELECT * FROM channels WHERE id=?", (d[2],), one=True)
        kb = []
        for p in q("SELECT * FROM plans WHERE channel_id=? ORDER BY days", (d[2],)):
            kb.append([Btn(plan_label(p), callback_data="a:noop"),
                       Btn("✏️ Price", callback_data=f"a:pr:{p['id']}"),
                       Btn("🗑", callback_data=f"a:delpl:{p['id']}:{d[2]}")])
        kb.append([Btn("➕ Plan add", callback_data=f"a:addpl:{d[2]}")])
        kb.append([Btn("🗑 Channel delete", callback_data=f"a:delch:{d[2]}")])
        kb.append([Btn("⬅️ Back", callback_data="a:chs")])
        return await show(update, f"📺 <b>{esc(c['name'])}</b>", kb)

    if cmd == "addpl":
        ud["await"] = f"addpl:{d[2]}"
        return await show(update, "Plan bhejo format me: <code>days price</code>\nExample: <code>30 99</code> "
                                  "(30 din ka ₹99)\nLifetime ke liye days = 3650")

    if cmd == "pr":
        ud["await"] = f"pr:{d[2]}"
        return await show(update, "Naya price bhejo (sirf number):")

    if cmd == "delpl":
        run("DELETE FROM plans WHERE id=?", (d[2],))
        return await show(update, "🗑 Plan delete ho gaya.", [[Btn("⬅️ Back", callback_data=f"a:ch:{d[3]}")]])

    if cmd == "delch":
        run("DELETE FROM plans WHERE channel_id=?", (d[2],))
        run("DELETE FROM channels WHERE id=?", (d[2],))
        return await show(update, "🗑 Channel delete ho gaya.", [back])

    if cmd == "cps":
        rows = q("SELECT * FROM coupons")
        text = "🎟 <b>Coupons</b>\n\n"
        kb = []
        for c in rows:
            val = f"{c['value']}%" if c["kind"] == "percent" else f"₹{c['value']}"
            lim = c["max_uses"] or "∞"
            text += f"• <code>{esc(c['code'])}</code> – {val} off ({c['used']}/{lim} used)\n"
            kb.append([Btn(f"🗑 {c['code']}", callback_data=f"a:delcp:{c['code']}")])
        if not rows:
            text += "Koi coupon nahi.\n"
        kb.append([Btn("➕ Coupon add", callback_data="a:addcp")])
        kb.append(back)
        return await show(update, text, kb)

    if cmd == "addcp":
        ud["await"] = "addcp"
        return await show(update, "Coupon format: <code>CODE VALUE [LIMIT]</code>\n"
                                  "• 20% off: <code>SAVE20 20%</code>\n• ₹50 off: <code>FLAT50 50</code>\n"
                                  "• 10 log ke liye: <code>SAVE20 20% 10</code>")

    if cmd == "delcp":
        run("DELETE FROM coupons WHERE code=?", (d[2],))
        return await show(update, "🗑 Coupon delete ho gaya.", [[Btn("⬅️ Back", callback_data="a:cps")]])

    if cmd == "set":
        kb = [[Btn("💳 UPI ID", callback_data="a:set:upi")],
              [Btn("🏷 Payee name", callback_data="a:set:payee")],
              [Btn("👋 Welcome message", callback_data="a:set:welcome")],
              [Btn("📝 Payment note (QR ke neeche)", callback_data="a:set:pay_note")],
              [Btn("🎉 Success message", callback_data="a:set:success")], back]
        text = (f"⚙️ <b>Settings</b>\n\nUPI: <code>{esc(get('upi'))}</code>\nPayee: {esc(get('payee'))}")
        if len(d) == 2:
            return await show(update, text, kb)
        key = d[2]
        ud["await"] = f"set:{key}"
        return await show(update, f"Naya <b>{key}</b> bhejo (HTML formatting bold/italic chalega):\n\nAbhi:\n{get(key)}")

    if cmd == "stats":
        users = q("SELECT COUNT(DISTINCT user_id) n FROM subs", one=True)["n"]
        rev = q("SELECT COALESCE(SUM(amount),0) n FROM payments WHERE status='approved'", one=True)["n"]
        pend = q("SELECT COUNT(*) n FROM payments WHERE status='pending'", one=True)["n"]
        return await show(update, f"📊 Active subscribers: {users}\n💰 Total revenue: ₹{rev}\n⏳ Pending: {pend}", [back])


# ---------------------------------------------------------------- main
def main():
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", home))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CallbackQueryHandler(admin_cb, pattern=r"^a:"))
    app.add_handler(CallbackQueryHandler(decide, pattern=r"^(ok|no):"))
    app.add_handler(CallbackQueryHandler(user_cb, pattern=r"^(home|my|ch|pl|cp|pay)"))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, photo_handler))
    app.add_handler(MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.FORWARDED, text_handler))
    app.job_queue.run_repeating(expire_job, interval=3600, first=30)
    app.run_polling()


if __name__ == "__main__":
    main()
