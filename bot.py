"""
Telegram Paid Channel Subscription Bot  (MongoDB version)
- Multi channel, multi plan (price + days)
- UPI QR per amount, screenshot -> admin approve/reject
- One-time invite link after approval
- Coupons (percent / flat), auto-expiry removal
- Full admin panel (/admin): channels, plans, coupons, UPI, texts

ENV: BOT_TOKEN, ADMIN_IDS (comma), DATABASE_URL (MongoDB url), CONTACT_USERNAME, DB_NAME (optional)
"""
import io, os, time, html, logging, asyncio, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import quote

import qrcode
from pymongo import MongoClient, ReturnDocument
from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup as Markup, Update
from telegram.ext import (Application, CommandHandler, CallbackQueryHandler,
                          MessageHandler, ContextTypes, filters)

BOT_TOKEN = os.getenv("BOT_TOKEN", "PUT_YOUR_BOT_TOKEN")
ADMINS = {int(x) for x in os.getenv("ADMIN_IDS", "123456789").split(",") if x.strip()}
MONGO_URL = (os.getenv("DATABASE_URL") or os.getenv("MONGO_URL") or "").strip()
DB_NAME = os.getenv("DB_NAME", "subbot")
CONTACT = os.getenv("CONTACT_USERNAME", "").strip().lstrip("@")
DEFAULT_UPI = "acharjee-1@ptaxis"

logging.basicConfig(level=logging.INFO)
esc = html.escape

# ---------------------------------------------------------------- DB (MongoDB)
client = MongoClient(MONGO_URL, serverSelectionTimeoutMS=20000)
M = client[DB_NAME]
NOID = {"_id": 0}

DEFAULTS = {
    "upi": DEFAULT_UPI,
    "payee": "Premium Channels",
    "welcome": "👋 <b>Welcome!</b>\nNeeche saare premium channels ke price aur time diye hain. Channel chuno aur plan select karo.",
    "pay_note": "Upar QR scan karke ya UPI ID pe payment karo, phir payment ka <b>screenshot yahin bhejo</b>.",
    "success": "🎉 Payment approve ho gaya! Neeche aapka one-time join link hai.",
}


def next_id(name):
    r = M.counters.find_one_and_update({"_id": name}, {"$inc": {"n": 1}}, upsert=True,
                                       return_document=ReturnDocument.AFTER)
    return r["n"]


def get(key):
    d = M.settings.find_one({"_id": key})
    return d["value"] if d else DEFAULTS[key]


def put(key, val):
    M.settings.update_one({"_id": key}, {"$set": {"value": val}}, upsert=True)


def channels_all():
    return list(M.channels.find({}, NOID).sort("id", 1))


def channel(cid):
    return M.channels.find_one({"id": int(cid)}, NOID)


def plans_of(cid):
    return list(M.plans.find({"channel_id": int(cid)}, NOID).sort("days", 1))


def plan_info(pid):
    """plan + channel name + chat_id"""
    p = M.plans.find_one({"id": int(pid)}, NOID)
    if not p:
        return None
    c = channel(p["channel_id"]) or {}
    p["name"] = c.get("name", "?")
    p["chat_id"] = c.get("chat_id")
    return p


def contact_line():
    return f"\n\n📞 Koi problem ho to contact karo: @{CONTACT}" if CONTACT else ""


def contact_btn():
    return [Btn("📞 Contact / Support", url=f"https://t.me/{CONTACT}")] if CONTACT else None


def is_admin(uid):
    return uid in ADMINS


def plan_label(p):
    return f"{p['days']} Days – ₹{p['price']}"


def fmt_date(ts):
    return time.strftime("%d %b %Y", time.localtime(ts))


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
    c = M.coupons.find_one({"code": code.strip().upper()}, NOID)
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
    chs = channels_all()
    if not chs:
        return await show(update, "Abhi koi channel available nahi hai.")
    text = get("welcome") + "\n\n"
    for c in chs:
        text += f"📺 <b>{esc(c['name'])}</b>\n"
        for p in plans_of(c["id"]):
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
        lines = []
        for r in M.subs.find({"user_id": qy.from_user.id}, NOID):
            c = channel(r["channel_id"])
            if c:
                lines.append(f"• {esc(c['name'])} – {fmt_date(r['expires'])} tak")
        text = "📋 <b>Aapki subscriptions</b>\n\n" + ("\n".join(lines) if lines else "Abhi koi active subscription nahi.")
        return await show(update, text, [[Btn("⬅️ Back", callback_data="home")]])

    if cmd == "ch":
        c = channel(d[1])
        if not c:
            return await home(update, context)
        kb = [[Btn(plan_label(p), callback_data=f"pl:{p['id']}")] for p in plans_of(d[1])]
        kb.append([Btn("⬅️ Back", callback_data="home")])
        return await show(update, f"📺 <b>{esc(c['name'])}</b>\nPlan chuno:", kb)

    if cmd in ("pl", "cp", "pay"):
        pid = int(d[1])
        p = plan_info(pid)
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
            text = f"📺 <b>{esc(p['name'])}</b>\n⏳ {p['days']} Days\n💰 Price: ₹{p['price']}"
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
        p = plan_info(pid)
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
            cid = next_id("channels")
            M.channels.insert_one({"id": cid, "chat_id": chat_id, "name": chat.title})
            return await m.reply_text(f"✅ Channel add: {chat.title}\nAb plan add karo.",
                                      reply_markup=Markup([[Btn("➕ Plan add", callback_data=f"a:addpl:{cid}")]]))
        if mode.startswith("addpl:"):
            cid = int(mode.split(":")[1])
            days, price = txt.split()
            M.plans.insert_one({"id": next_id("plans"), "channel_id": cid, "days": int(days), "price": int(price)})
            return await update.message.reply_text("✅ Plan add ho gaya.", reply_markup=Markup(
                [[Btn("➕ Ek aur plan", callback_data=f"a:addpl:{cid}")],
                 [Btn("⬅️ Admin Panel", callback_data="a:home")]]))
        if mode.startswith("pr:"):
            M.plans.update_one({"id": int(mode.split(":")[1])}, {"$set": {"price": int(txt)}})
            return await update.message.reply_text("✅ Price update ho gaya.", reply_markup=back)
        if mode == "addcp":
            parts = txt.split()
            code, val = parts[0].upper(), parts[1]
            kind = "percent" if val.endswith("%") else "flat"
            max_uses = int(parts[2]) if len(parts) > 2 else 0
            M.coupons.replace_one({"code": code}, {"code": code, "kind": kind, "value": int(val.rstrip("%")),
                                                   "max_uses": max_uses, "used": 0}, upsert=True)
            return await update.message.reply_text(f"✅ Coupon {code} ban gaya.", reply_markup=back)
        if mode.startswith("set:"):
            key = mode.split(":")[1]
            put(key, update.message.text_html if key in ("welcome", "pay_note", "success") else txt)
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
    pid = next_id("payments")
    M.payments.insert_one({"id": pid, "user_id": u.id, "username": u.username or "", "plan_id": pay["plan"],
                           "amount": pay["amount"], "coupon": pay["coupon"], "file_id": file_id,
                           "ftype": ftype, "status": "pending", "created": int(time.time())})
    ud.pop("paying", None)
    ud.pop("order", None)
    p = plan_info(pay["plan"])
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
    await m.reply_text("✅ Screenshot mil gaya! Admin check karke approve karega, aapko yahin notification aayega."
                       + contact_line())


# ---------------------------------------------------------------- approve / reject
async def decide(update: Update, context: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not is_admin(qy.from_user.id):
        return await qy.answer("Only admin", show_alert=True)
    action, pid = qy.data.split(":")
    pid = int(pid)
    new_status = "approved" if action == "ok" else "rejected"
    # atomic: sirf pending payment hi process hoga (double click safe)
    p = M.payments.find_one_and_update({"id": pid, "status": "pending"}, {"$set": {"status": new_status}},
                                       projection=NOID, return_document=ReturnDocument.BEFORE)
    if not p:
        return await qy.answer("Already processed", show_alert=True)
    await qy.answer()

    if action == "no":
        await context.bot.send_message(
            p["user_id"], f"❌ Aapka payment #{pid} <b>approve nahi hua</b>.\n"
                          f"Agar payment ho chuka hai to sahi screenshot ke saath dobara try karo." + contact_line(),
            parse_mode="HTML")
        status = "❌ REJECTED"
    else:
        plan = plan_info(p["plan_id"])
        now = int(time.time())
        cur = M.subs.find_one({"user_id": p["user_id"], "channel_id": plan["channel_id"]})
        start = cur["expires"] if cur and cur["expires"] > now else now
        expires = start + plan["days"] * 86400
        M.subs.update_one({"user_id": p["user_id"], "channel_id": plan["channel_id"]},
                          {"$set": {"expires": expires}}, upsert=True)
        if p["coupon"]:
            M.coupons.update_one({"code": p["coupon"]}, {"$inc": {"used": 1}})
        try:
            await context.bot.unban_chat_member(plan["chat_id"], p["user_id"], only_if_banned=True)
            link = await context.bot.create_chat_invite_link(plan["chat_id"], member_limit=1,
                                                             expire_date=now + 86400)
            await context.bot.send_message(
                p["user_id"],
                f"{get('success')}\n\n📺 <b>{esc(plan['name'])}</b>\n🔗 {link.invite_link}\n\n"
                f"⚠️ Ye link sirf <b>1 baar</b> aur 24 ghante tak chalega.\n"
                f"⏳ Valid till: {fmt_date(expires)}" + contact_line(),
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
    for r in list(M.subs.find({"expires": {"$lt": now}}, NOID)):
        c = channel(r["channel_id"])
        if c:
            try:
                await context.bot.ban_chat_member(c["chat_id"], r["user_id"])
                await context.bot.unban_chat_member(c["chat_id"], r["user_id"], only_if_banned=True)
            except Exception as e:
                logging.warning("remove failed: %s", e)
        M.subs.delete_one({"user_id": r["user_id"], "channel_id": r["channel_id"]})
        if c:
            try:
                await context.bot.send_message(
                    r["user_id"], f"⏰ <b>{esc(c['name'])}</b> ki subscription khatam ho gayi. "
                                  f"Renew ke liye /start dabao." + contact_line(), parse_mode="HTML")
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
        kb = [[Btn(f"📺 {c['name']}", callback_data=f"a:ch:{c['id']}")] for c in channels_all()]
        kb.append(back)
        return await show(update, "Channel chuno:", kb)

    if cmd == "ch":
        c = channel(d[2])
        kb = []
        for p in plans_of(d[2]):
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
        M.plans.delete_one({"id": int(d[2])})
        return await show(update, "🗑 Plan delete ho gaya.", [[Btn("⬅️ Back", callback_data=f"a:ch:{d[3]}")]])

    if cmd == "delch":
        M.plans.delete_many({"channel_id": int(d[2])})
        M.channels.delete_one({"id": int(d[2])})
        return await show(update, "🗑 Channel delete ho gaya.", [back])

    if cmd == "cps":
        rows = list(M.coupons.find({}, NOID))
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
        M.coupons.delete_one({"code": d[2]})
        return await show(update, "🗑 Coupon delete ho gaya.", [[Btn("⬅️ Back", callback_data="a:cps")]])

    if cmd == "set":
        kb = [[Btn("💳 UPI ID", callback_data="a:set:upi")],
              [Btn("🏷 Payee name", callback_data="a:set:payee")],
              [Btn("👋 Welcome message", callback_data="a:set:welcome")],
              [Btn("📝 Payment note (QR ke neeche)", callback_data="a:set:pay_note")],
              [Btn("🎉 Success message", callback_data="a:set:success")], back]
        text = f"⚙️ <b>Settings</b>\n\nUPI: <code>{esc(get('upi'))}</code>\nPayee: {esc(get('payee'))}"
        if len(d) == 2:
            return await show(update, text, kb)
        key = d[2]
        ud["await"] = f"set:{key}"
        return await show(update, f"Naya <b>{key}</b> bhejo (HTML formatting bold/italic chalega):\n\nAbhi:\n{get(key)}")

    if cmd == "stats":
        users = len(M.subs.distinct("user_id"))
        agg = list(M.payments.aggregate([{"$match": {"status": "approved"}},
                                         {"$group": {"_id": None, "t": {"$sum": "$amount"}}}]))
        rev = agg[0]["t"] if agg else 0
        pend = M.payments.count_documents({"status": "pending"})
        return await show(update, f"📊 Active subscribers: {users}\n💰 Total revenue: ₹{rev}\n⏳ Pending: {pend}", [back])


# ---------------------------------------------------------------- main
def start_health_server():
    """Render Web Service ko port chahiye. PORT env ho to chhota HTTP server chalu karo."""
    port = os.getenv("PORT")
    if not port:
        return

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def do_HEAD(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    threading.Thread(target=HTTPServer(("0.0.0.0", int(port)), H).serve_forever, daemon=True).start()


def main():
    try:
        asyncio.get_event_loop()
    except RuntimeError:                      # Python 3.14 fix
        asyncio.set_event_loop(asyncio.new_event_loop())
    start_health_server()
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
