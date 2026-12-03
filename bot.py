"""
Telegram Paid Channel Subscription Bot  (MongoDB, UPI QR)  - Banking Titanss flow
Home -> Buy Plans -> Channel -> Plan -> Checkout (QR) -> Payment Done (screenshot) -> Admin approve -> one-time link
Admin panel (/admin): channels (rename/description), plans (name/days/price), coupons,
UPI, brand, texts, banners (photo/GIF per screen)

ENV: BOT_TOKEN, ADMIN_IDS (comma), DATABASE_URL (MongoDB url), CONTACT_USERNAME, DB_NAME (optional)
"""
import io, os, re, time, html, logging, asyncio, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import quote

import qrcode
from pymongo import MongoClient, ReturnDocument
from telegram import (InlineKeyboardButton as Btn, InlineKeyboardMarkup as Markup, Update,
                      InputMediaPhoto, InputMediaAnimation, InputMediaVideo)
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import (Application, CommandHandler, CallbackQueryHandler,
                          MessageHandler, TypeHandler, ContextTypes, filters)

BOT_TOKEN = os.getenv("BOT_TOKEN", "PUT_YOUR_BOT_TOKEN")
ADMINS = {int(x) for x in os.getenv("ADMIN_IDS", "123456789").split(",") if x.strip()}
MONGO_URL = (os.getenv("DATABASE_URL") or os.getenv("MONGO_URL") or "").strip()
DB_NAME = os.getenv("DB_NAME", "subbot")
CONTACT = os.getenv("CONTACT_USERNAME", "").strip().lstrip("@")
DEFAULT_UPI = "acharjee-1@ptaxis"
LIFETIME_DAYS = 3650

logging.basicConfig(level=logging.INFO)
esc = html.escape

# ---------------------------------------------------------------- DB (MongoDB)
client = MongoClient(MONGO_URL, serverSelectionTimeoutMS=20000)
M = client[DB_NAME]
NOID = {"_id": 0}

DEFAULTS = {
    "upi": DEFAULT_UPI,
    "payee": "Banking Titanss",
    "brand": "BANKING TITANSS",
    "welcome": "<i>Choose an option below.</i>",
    "pay_note": "Payment ka successful screenshot save karo, is chat me wapas aao aur "
                "<b>Payment Done · Upload Screenshot</b> dabao. UTR / transaction ID saaf dikhna chahiye.",
    "success": "🎉 Payment approve ho gaya! Neeche aapka one-time join link hai.",
}
BANNER_KEYS = [("all", "🌐 All screens (default)"), ("home", "🏠 Home / My Plans / History"),
               ("channels", "📺 Channel list"), ("plans", "💎 Channel plans"), ("plan", "🎫 Plan page")]
HTML_KEYS = ("welcome", "pay_note", "success")


def next_id(name):
    r = M.counters.find_one_and_update({"_id": name}, {"$inc": {"n": 1}}, upsert=True,
                                       return_document=ReturnDocument.AFTER)
    return r["n"]


def get(key):
    d = M.settings.find_one({"_id": key})
    return d["value"] if d else DEFAULTS[key]


def put(key, val):
    M.settings.update_one({"_id": key}, {"$set": {"value": val}}, upsert=True)


def get_banner(key):
    d = M.settings.find_one({"_id": "banner_" + key})
    return d["value"] if d else None


def channels_all():
    return list(M.channels.find({}, NOID).sort("id", 1))


def channel(cid):
    return M.channels.find_one({"id": int(cid)}, NOID)


def plans_of(cid):
    return list(M.plans.find({"channel_id": int(cid)}, NOID).sort("days", 1))


def plan_info(pid):
    p = M.plans.find_one({"id": int(pid)}, NOID)
    if not p:
        return None
    c = channel(p["channel_id"]) or {}
    p["name"] = c.get("name", "?")
    p["desc"] = c.get("desc", "")
    p["chat_id"] = c.get("chat_id")
    return p


def plan_title(p):
    return p.get("label") or ("Lifetime Validity" if p["days"] >= LIFETIME_DAYS else f"{p['days']} Days")


def plan_dur(p):
    return "Lifetime" if p["days"] >= LIFETIME_DAYS else f"{p['days']} days"


def contact_line():
    return f"\n\n📞 Koi problem ho to contact karo: @{CONTACT}" if CONTACT else ""


def is_admin(uid):
    return uid in ADMINS


def fmt_date(ts):
    return time.strftime("%d %b %Y", time.localtime(ts))


def brand():
    return esc(get("brand"))


# ---------------------------------------------------------------- rendering helpers
async def show(update, text, kb=None):
    """plain text screen (admin panel)"""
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


def media_obj(kind, media, caption):
    cls = {"photo": InputMediaPhoto, "anim": InputMediaAnimation, "video": InputMediaVideo}[kind]
    return cls(media, caption=caption, parse_mode="HTML")


async def send_new(bot, chat_id, text, markup, bn):
    if bn:
        kind, m = bn
        try:
            if hasattr(m, "seek"):
                m.seek(0)
            fn = {"photo": bot.send_photo, "anim": bot.send_animation, "video": bot.send_video}[kind]
            await fn(chat_id, m, caption=text, parse_mode="HTML", reply_markup=markup)
            return
        except Exception as e:
            logging.warning("media send failed: %s", e)
    await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)


async def render(update, context, text, kb, key=None, media=None):
    """User screen: banner (photo/GIF) + caption + buttons. Same message edit hota hai (KIYO jaisa)."""
    markup = Markup(kb) if kb else None
    bn = media
    if bn is None and key:
        b = get_banner(key) or get_banner("all")
        if b:
            bn = (b["type"], b["file_id"])
    if bn and len(text) > 1024:
        bn = None
    qy = update.callback_query
    chat_id = update.effective_chat.id
    if qy:
        msg = qy.message
        has_media = bool(msg.photo or msg.animation or msg.video)
        try:
            if bn and has_media:
                if hasattr(bn[1], "seek"):
                    bn[1].seek(0)
                await qy.edit_message_media(media_obj(bn[0], bn[1], text), reply_markup=markup)
                return
            if not bn and not has_media:
                await qy.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
                return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return
            logging.info("edit failed, resend: %s", e)
        try:
            await msg.delete()
        except Exception:
            pass
    await send_new(context.bot, chat_id, text, markup, bn)


def make_qr(amount, note):
    uri = (f"upi://pay?pa={quote(get('upi'), safe='@')}&pn={quote(get('payee'))}"
           f"&am={amount}&cu=INR&tn={quote(note)}")
    img = qrcode.make(uri)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


def check_coupon(code, channel_id=None):
    c = M.coupons.find_one({"code": code.strip().upper()}, NOID)
    if not c:
        return None, "❌ Coupon galat hai."
    if c["max_uses"] and c["used"] >= c["max_uses"]:
        return None, "❌ Is coupon ki limit khatam ho gayi."
    cc = c.get("channel_id")                      # None = sab channels pe valid
    if cc and channel_id is not None and int(cc) != int(channel_id):
        ch = channel(cc)
        return None, f"❌ Ye coupon sirf '{ch['name'] if ch else 'dusre channel'}' pe chalega."
    return c, None


def all_user_ids():
    """Jisne bhi bot start kiya (users) + purane subscribers/payers jo users collection me nahi hain."""
    blocked = {d["_id"] for d in M.users.find({"blocked": True}, {"_id": 1})}
    ids = {d["_id"] for d in M.users.find({}, {"_id": 1})}
    for col in (M.subs, M.payments, M.pending):
        ids.update(col.distinct("user_id"))
    return list(ids - blocked)


def final_price(price, c):
    if not c:
        return price
    if c["kind"] == "percent":
        price = price - price * c["value"] / 100
    else:
        price = price - c["value"]
    return max(1, round(price))


def calc(context, pid):
    p = plan_info(pid)
    ud = context.user_data
    order = ud.get("order")
    if not order or order["plan"] != pid:
        order = ud["order"] = {"plan": pid, "coupon": None}
    coupon = None
    if order["coupon"]:
        coupon, _ = check_coupon(order["coupon"], p["channel_id"] if p else None)
    return p, coupon, final_price(p["price"], coupon) if p else 0


# ---------------------------------------------------------------- user screens
def home_kb():
    kb = [[Btn("💎 Buy Plans", callback_data="buy"), Btn("🎫 My Plans", callback_data="my")],
          [Btn("🧾 Payment History", callback_data="hist")]]
    if CONTACT:
        kb.append([Btn("💬 Help & Support", url=f"https://t.me/{CONTACT}")])
    return kb


async def home(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("await", None)
    text = f"✦ <b>{brand()}</b>\nMembership\n\n{get('welcome')}"
    await render(update, context, text, home_kb(), key="home")


async def buy_screen(update, context):
    chs = channels_all()
    if not chs:
        return await render(update, context, "Abhi koi channel available nahi hai.",
                            [[Btn("‹ Main menu", callback_data="home")]], key="channels")
    text = (f"<b>{brand()} COLLECTION</b>\n📺 <b>Choose a channel</b>\n\n"
            f"<i>Select a channel to see its plans.</i>")
    kb = [[Btn(c["name"], callback_data=f"ch:{c['id']}")] for c in chs]
    kb.append([Btn("‹ Main menu", callback_data="home")])
    await render(update, context, text, kb, key="channels")


async def channel_screen(update, context, cid):
    c = channel(cid)
    if not c:
        return await buy_screen(update, context)
    text = f"💎 <b>Channel plans</b>\n\n📺 <b>{esc(c['name'])}</b>\n"
    if c.get("desc"):
        text += f"\n{c['desc']}\n"
    text += "\n<i>Select a plan below.</i>"
    plans = plans_of(cid)
    kb = [[Btn(f"🎫 {plan_title(p)} · ₹{p['price']} · {plan_dur(p)}", callback_data=f"pl:{p['id']}")] for p in plans]
    kb.append([Btn("‹ Channels", callback_data="buy")])
    kb.append([Btn("‹ Main menu", callback_data="home")])
    await render(update, context, text, kb, key="plans")


async def plan_screen(update, context, pid):
    p, coupon, amount = calc(context, pid)
    if not p:
        return await buy_screen(update, context)
    text = (f"🎫 <b>MEMBERSHIP PASS</b>\n\n<b>{esc(plan_title(p))}</b>\n📺 {esc(p['name'])}\n"
            f"🏷 ₹{p['price']}  ·  ⏳ {plan_dur(p)}")
    if coupon:
        text += f"\n🎟 Coupon <b>{esc(coupon['code'])}</b> lagaya → <b>₹{amount}</b>"
    if p.get("desc"):
        text += f"\n\n📺 <b>About this channel</b>\n{p['desc']}"
    kb = [[Btn(f"💳 Buy Now · ₹{amount}", callback_data=f"pay:{pid}")],
          [Btn("🎟 Coupon lagao", callback_data=f"cp:{pid}")],
          [Btn("‹ Channel Plans", callback_data=f"ch:{p['channel_id']}")]]
    await render(update, context, text, kb, key="plan")


async def checkout_screen(update, context, pid):
    p, coupon, amount = calc(context, pid)
    if not p:
        return await buy_screen(update, context)
    uid = update.effective_user.id
    M.pending.replace_one({"user_id": uid}, {
        "user_id": uid, "plan": pid, "amount": amount, "coupon": coupon["code"] if coupon else None,
        "title": f"{p['name']} · {plan_title(p)}", "created": int(time.time())}, upsert=True)
    text = (f"💳 <b>CHECKOUT</b>\n<b>Pay and send your reference</b>\n\n"
            f"Pay exactly <b>₹{amount}</b> – QR scan karo ya UPI ID pe bhejo:\n"
            f"<code>{esc(get('upi'))}</code>\n\n{get('pay_note')}{contact_line()}")
    kb = [[Btn("📎 Payment Done · Upload Screenshot", callback_data="done")],
          [Btn("‹ Main menu", callback_data="home")]]
    await render(update, context, text, kb, media=("photo", make_qr(amount, f"Sub{pid}")))


async def my_screen(update, context):
    now = int(time.time())
    lines = []
    for r in M.subs.find({"user_id": update.effective_user.id}, NOID):
        c = channel(r["channel_id"])
        if c and r["expires"] > now:
            until = "Lifetime" if r["expires"] - now > (LIFETIME_DAYS - 400) * 86400 else f"{fmt_date(r['expires'])} tak"
            lines.append(f"📺 <b>{esc(c['name'])}</b>\n     ⏳ {until}")
    text = "🎫 <b>My Plans</b>\n\n" + ("\n\n".join(lines) if lines else "Abhi koi active plan nahi hai.")
    await render(update, context, text, [[Btn("💎 Buy Plans", callback_data="buy")],
                                         [Btn("‹ Main menu", callback_data="home")]], key="home")


async def hist_screen(update, context):
    icon = {"pending": "⏳", "approved": "✅", "rejected": "❌"}
    rows = list(M.payments.find({"user_id": update.effective_user.id}, NOID).sort("id", -1).limit(10))
    lines = [f"{icon.get(r['status'], '•')} <b>#{r['id']}</b> · {esc(r.get('title', 'Plan'))} · ₹{r['amount']}\n"
             f"     {fmt_date(r['created'])} · {r['status']}" for r in rows]
    text = "🧾 <b>Payment History</b>\n\n" + ("\n\n".join(lines) if lines else "Abhi koi payment nahi hai.")
    await render(update, context, text, [[Btn("‹ Main menu", callback_data="home")]], key="home")


async def user_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    await qy.answer()
    d = qy.data.split(":")
    cmd = d[0]
    if cmd == "home":
        return await home(update, context)
    if cmd == "buy":
        return await buy_screen(update, context)
    if cmd == "my":
        return await my_screen(update, context)
    if cmd == "hist":
        return await hist_screen(update, context)
    if cmd == "ch":
        return await channel_screen(update, context, int(d[1]))
    if cmd == "pl":
        return await plan_screen(update, context, int(d[1]))
    if cmd == "pay":
        return await checkout_screen(update, context, int(d[1]))
    if cmd == "cp":
        context.user_data["order"] = {"plan": int(d[1]), "coupon": None}
        context.user_data["await"] = "coupon"
        return await qy.message.reply_text("🎟 Apna coupon code bhejo:")
    if cmd == "done":
        if not M.pending.find_one({"user_id": qy.from_user.id}):
            return await qy.message.reply_text("Order nahi mila. /start karke dobara plan chuno.")
        return await qy.message.reply_text(
            "📎 Ab payment ka <b>screenshot</b> yahin bhejo.\nUTR / transaction ID saaf dikhna chahiye.",
            parse_mode="HTML")


# ---------------------------------------------------------------- text input (user coupon + admin inputs)
async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    mode = ud.get("await")
    uid = update.effective_user.id
    txt = (update.message.text or "").strip()
    if not mode:
        return await home(update, context)

    if mode == "coupon":
        ud.pop("await")
        pl = plan_info(ud["order"]["plan"])
        c, err = check_coupon(txt, pl["channel_id"] if pl else None)
        if err:
            return await update.message.reply_text(err)
        ud["order"]["coupon"] = c["code"]
        await update.message.reply_text("✅ Coupon lag gaya!")
        return await plan_screen(update, context, ud["order"]["plan"])

    if not is_admin(uid):
        return
    ud.pop("await")
    back = Markup([[Btn("⬅️ Admin Panel", callback_data="a:home")]])
    try:
        if mode == "addch":
            m = update.message
            fo = getattr(m, "forward_origin", None)
            chat_id = fo.chat.id if fo is not None and getattr(fo, "chat", None) else int(txt)
            chat = await context.bot.get_chat(chat_id)
            cid = next_id("channels")
            M.channels.insert_one({"id": cid, "chat_id": chat_id, "name": chat.title, "desc": ""})
            return await m.reply_text(f"✅ Channel add: {chat.title}\nAb plan add karo.",
                                      reply_markup=Markup([[Btn("➕ Plan add", callback_data=f"a:addpl:{cid}")]]))
        if mode.startswith("addpl:"):
            cid = int(mode.split(":")[1])
            mt = re.match(r"^\D*?(\d+)\D*?(\d+)\s*(.*)$", txt, re.S)
            days, price, label = int(mt.group(1)), int(mt.group(2)), mt.group(3).strip(" ()-·,.")
            M.plans.insert_one({"id": next_id("plans"), "channel_id": cid, "days": days, "price": price,
                                "label": label})
            return await update.message.reply_text("✅ Plan add ho gaya.", reply_markup=Markup(
                [[Btn("➕ Ek aur plan", callback_data=f"a:addpl:{cid}")],
                 [Btn("⬅️ Admin Panel", callback_data="a:home")]]))
        if mode.startswith("pr:"):
            M.plans.update_one({"id": int(mode.split(":")[1])}, {"$set": {"price": int(re.findall(r"\d+", txt)[0])}})
            return await update.message.reply_text("✅ Price update ho gaya.", reply_markup=back)
        if mode.startswith("pn:"):
            M.plans.update_one({"id": int(mode.split(":")[1])}, {"$set": {"label": txt}})
            return await update.message.reply_text("✅ Plan ka naam update ho gaya.", reply_markup=back)
        if mode.startswith("chn:"):
            M.channels.update_one({"id": int(mode.split(":")[1])}, {"$set": {"name": txt}})
            return await update.message.reply_text("✅ Channel ka naam update ho gaya.", reply_markup=back)
        if mode.startswith("chd:"):
            M.channels.update_one({"id": int(mode.split(":")[1])}, {"$set": {"desc": update.message.text_html}})
            return await update.message.reply_text("✅ Description save ho gaya.", reply_markup=back)
        if mode == "addcp":
            parts = txt.split()
            code, val = parts[0].upper(), parts[1]
            kind = "percent" if val.endswith("%") else "flat"
            max_uses = int(parts[2]) if len(parts) > 2 else 0
            ud["newcp"] = {"code": code, "kind": kind, "value": int(val.rstrip("%")),
                           "max_uses": max_uses, "used": 0}
            kb = [[Btn("🌐 Sab channels", callback_data="a:cpch:0")]]
            kb += [[Btn(f"📺 {c['name']}", callback_data=f"a:cpch:{c['id']}")] for c in channels_all()]
            return await update.message.reply_text(f"🎟 <b>{esc(code)}</b> kis channel pe chalega?",
                                                   parse_mode="HTML", reply_markup=Markup(kb))
        if mode.startswith("set:"):
            key = mode.split(":")[1]
            put(key, update.message.text_html if key in HTML_KEYS else txt)
            return await update.message.reply_text("✅ Save ho gaya.", reply_markup=back)
    except Exception as e:
        await update.message.reply_text(f"❌ Format galat hai ya error: {e}", reply_markup=back)


# ---------------------------------------------------------------- media input (payment screenshot / admin banner)
async def media_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    m = update.message
    u = update.effective_user
    mode = ud.get("await") or ""

    if is_admin(u.id) and mode == "addch":          # forwarded photo/video post se channel add
        return await text_handler(update, context)

    if is_admin(u.id) and mode.startswith("banner:"):
        key = mode.split(":")[1]
        if m.animation:
            kind, fid = "anim", m.animation.file_id
        elif m.photo:
            kind, fid = "photo", m.photo[-1].file_id
        elif m.video:
            kind, fid = "video", m.video.file_id
        else:
            return await m.reply_text("Photo ya GIF bhejo.")
        M.settings.update_one({"_id": "banner_" + key}, {"$set": {"value": {"file_id": fid, "type": kind}}}, upsert=True)
        ud.pop("await", None)
        return await m.reply_text("✅ Banner set ho gaya.", reply_markup=Markup([[Btn("🖼 Banners", callback_data="a:bn")]]))

    # ---- payment screenshot
    pay = M.pending.find_one({"user_id": u.id}, NOID)
    if m.photo:
        file_id, ftype = m.photo[-1].file_id, "photo"
    elif m.document and (m.document.mime_type or "").startswith("image"):
        file_id, ftype = m.document.file_id, "doc"
    else:
        return
    if not pay:
        return await m.reply_text("Pehle /start karke plan select karo aur pay karo.")
    pid = next_id("payments")
    M.payments.insert_one({"id": pid, "user_id": u.id, "username": u.username or "", "plan_id": pay["plan"],
                           "amount": pay["amount"], "coupon": pay["coupon"], "title": pay["title"],
                           "file_id": file_id, "ftype": ftype, "status": "pending", "created": int(time.time())})
    M.pending.delete_one({"user_id": u.id})
    ud.pop("order", None)
    caption = (f"💰 <b>New Payment #{pid}</b>\n👤 {esc(u.full_name)} "
               f"{'(@' + u.username + ')' if u.username else ''} <code>{u.id}</code>\n"
               f"📺 {esc(pay['title'])}\n💵 ₹{pay['amount']}"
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
            valid = "Lifetime" if plan["days"] >= LIFETIME_DAYS else fmt_date(expires)
            await context.bot.send_message(
                p["user_id"],
                f"{get('success')}\n\n📺 <b>{esc(plan['name'])}</b>\n🔗 {link.invite_link}\n\n"
                f"⚠️ Ye link sirf <b>1 baar</b> aur 24 ghante tak chalega.\n"
                f"⏳ Valid till: {valid}" + contact_line(),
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
          [Btn("🖼 Banners (photo/GIF)", callback_data="a:bn")],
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
                                  "<b>admin</b> banao (invite users + ban users permission ke saath).")

    if cmd == "chs":
        kb = [[Btn(f"📺 {c['name']}", callback_data=f"a:ch:{c['id']}")] for c in channels_all()]
        kb.append(back)
        return await show(update, "Channel chuno:", kb)

    if cmd == "ch":
        c = channel(d[2])
        kb = [[Btn("✏️ Naam", callback_data=f"a:chn:{d[2]}"), Btn("📝 Description", callback_data=f"a:chd:{d[2]}")]]
        for p in plans_of(d[2]):
            kb.append([Btn(f"🎫 {plan_title(p)} · ₹{p['price']} · {plan_dur(p)}", callback_data="a:noop")])
            kb.append([Btn("✏️ Price", callback_data=f"a:pr:{p['id']}"),
                       Btn("🏷 Naam", callback_data=f"a:pn:{p['id']}"),
                       Btn("🗑", callback_data=f"a:delpl:{p['id']}:{d[2]}")])
        kb.append([Btn("➕ Plan add", callback_data=f"a:addpl:{d[2]}")])
        kb.append([Btn("🗑 Channel delete", callback_data=f"a:delch:{d[2]}")])
        kb.append([Btn("⬅️ Back", callback_data="a:chs")])
        desc = c.get("desc") or "(description nahi hai)"
        return await show(update, f"📺 <b>{esc(c['name'])}</b>\n\n{desc}", kb)

    if cmd == "chn":
        ud["await"] = f"chn:{d[2]}"
        return await show(update, "Channel ka naya naam bhejo (emoji bhi laga sakte ho):")

    if cmd == "chd":
        ud["await"] = f"chd:{d[2]}"
        return await show(update, "Channel ka <b>description</b> bhejo (jo plan page par dikhega). "
                                  "Bold/italic/quote formatting chalegi.\nExample: Batch included 🔻🔻")

    if cmd == "addpl":
        ud["await"] = f"addpl:{d[2]}"
        return await show(update, "Plan bhejo: <code>days price naam</code>\n\n"
                                  "• <code>30 99 1 Month</code>\n• <code>3650 150 Lifetime Validity</code>\n\n"
                                  "Lifetime ke liye days = 3650. Naam optional hai.")

    if cmd == "pr":
        ud["await"] = f"pr:{d[2]}"
        return await show(update, "Naya price bhejo (sirf number):")

    if cmd == "pn":
        ud["await"] = f"pn:{d[2]}"
        return await show(update, "Plan ka naya naam bhejo (jaise <code>1 Month</code>):")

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
            chn = channel(c["channel_id"]) if c.get("channel_id") else None
            scope = f"📺 {esc(chn['name'])}" if chn else "🌐 sab channels"
            text += f"• <code>{esc(c['code'])}</code> – {val} off ({c['used']}/{lim} used) · {scope}\n"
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
                                  "• 10 log ke liye: <code>SAVE20 20% 10</code>\n\nPhir aap channel chunoge (ek channel ya sab).")

    if cmd == "cpch":
        cp = ud.pop("newcp", None)
        if not cp:
            return await show(update, "Session expire ho gaya, coupon dobara add karo.",
                              [[Btn("🎟 Coupons", callback_data="a:cps")]])
        cid = int(d[2])
        cp["channel_id"] = cid or None
        M.coupons.replace_one({"code": cp["code"]}, cp, upsert=True)
        chn = channel(cid) if cid else None
        scope = f"sirf <b>{esc(chn['name'])}</b>" if chn else "<b>sab channels</b>"
        return await show(update, f"✅ Coupon <code>{esc(cp['code'])}</code> ban gaya – {scope} pe valid.",
                          [[Btn("🎟 Coupons", callback_data="a:cps")], back])

    if cmd == "delcp":
        M.coupons.delete_one({"code": d[2]})
        return await show(update, "🗑 Coupon delete ho gaya.", [[Btn("⬅️ Back", callback_data="a:cps")]])

    if cmd == "bn":
        if len(d) == 2:
            kb = [[Btn(f"{'✅' if get_banner(k) else '➖'} {label}", callback_data=f"a:bn:{k}")] for k, label in BANNER_KEYS]
            kb.append(back)
            return await show(update, "🖼 <b>Banners</b>\nKis screen ka banner set karna hai?\n"
                                      "(✅ = set hai). Har screen ka alag photo/GIF laga sakte ho; "
                                      "jo set nahi hoga uspe 'All screens' wala dikhega.", kb)
        key = d[2]
        ud["await"] = f"banner:{key}"
        return await show(update, "Ab <b>photo ya GIF</b> bhejo.",
                          [[Btn("🗑 Banner hatao", callback_data=f"a:bnx:{key}")], [Btn("⬅️ Back", callback_data="a:bn")]])

    if cmd == "bnx":
        M.settings.delete_one({"_id": "banner_" + d[2]})
        return await show(update, "🗑 Banner hata diya.", [[Btn("⬅️ Back", callback_data="a:bn")]])

    if cmd == "set":
        kb = [[Btn("💳 UPI ID", callback_data="a:set:upi")],
              [Btn("🏷 Payee name (UPI)", callback_data="a:set:payee")],
              [Btn("✦ Brand name", callback_data="a:set:brand")],
              [Btn("👋 Home text", callback_data="a:set:welcome")],
              [Btn("📝 Checkout note", callback_data="a:set:pay_note")],
              [Btn("🎉 Success message", callback_data="a:set:success")], back]
        text = (f"⚙️ <b>Settings</b>\n\nUPI: <code>{esc(get('upi'))}</code>\nPayee: {esc(get('payee'))}\n"
                f"Brand: {esc(get('brand'))}")
        if len(d) == 2:
            return await show(update, text, kb)
        key = d[2]
        ud["await"] = f"set:{key}"
        return await show(update, f"Naya <b>{key}</b> bhejo:\n\nAbhi:\n{esc(str(get(key)))}")

    if cmd == "stats":
        users = len(M.subs.distinct("user_id"))
        agg = list(M.payments.aggregate([{"$match": {"status": "approved"}},
                                         {"$group": {"_id": None, "t": {"$sum": "$amount"}}}]))
        rev = agg[0]["t"] if agg else 0
        pend = M.payments.count_documents({"status": "pending"})
        return await show(update, f"👥 Bot users: {len(all_user_ids())}\n📊 Active subscribers: {users}\n💰 Total revenue: ₹{rev}\n⏳ Pending: {pend}", [back])


# ---------------------------------------------------------------- users tracking + /broadcast
async def track_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u, ch = update.effective_user, update.effective_chat
    if u and not u.is_bot and ch and ch.type == "private":
        M.users.update_one({"_id": u.id},
                           {"$set": {"name": u.full_name, "username": u.username or "", "blocked": False},
                            "$setOnInsert": {"joined": int(time.time())}}, upsert=True)


async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/broadcast <text>   ya   kisi bhi message (photo/video/text) ko reply karke /broadcast"""
    if not is_admin(update.effective_user.id):
        return
    m = update.message
    r = m.reply_to_message
    if r:
        bc = {"kind": "copy", "chat": r.chat_id, "mid": r.message_id}
        await context.bot.copy_message(m.chat_id, r.chat_id, r.message_id)
    else:
        text = re.sub(r"^/broadcast(@\w+)?\s*", "", m.text_html or "", count=1).strip()
        if not text:
            return await m.reply_text("Usage:\n<code>/broadcast aapka message</code>\n\nYa kisi bhi message "
                                      "(photo/video/text) ko <b>reply</b> karke <code>/broadcast</code> likho.",
                                      parse_mode="HTML")
        bc = {"kind": "text", "text": text}
        await m.reply_text(text, parse_mode="HTML")
    context.user_data["bc"] = bc
    await m.reply_text(f"👆 Ye preview hai. <b>{len(all_user_ids())}</b> users ko bhejna hai?", parse_mode="HTML",
                       reply_markup=Markup([[Btn("✅ Send", callback_data="bc:yes"),
                                             Btn("❌ Cancel", callback_data="bc:no")]]))


async def broadcast_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not is_admin(qy.from_user.id):
        return await qy.answer("Only admin", show_alert=True)
    bc = context.user_data.pop("bc", None)
    await qy.answer()
    if qy.data == "bc:no" or not bc:
        return await qy.edit_message_text("❌ Broadcast cancel." if qy.data == "bc:no"
                                          else "Session expire ho gaya, /broadcast dobara do.")
    await qy.edit_message_text("📤 Broadcast shuru ho gaya. Khatam hone par report aayegi.")
    context.application.create_task(run_broadcast(context.bot, qy.from_user.id, bc))


async def run_broadcast(bot, admin_id, bc):
    ids = all_user_ids()
    ok = fail = blocked = 0
    for uid in ids:
        for attempt in (1, 2):
            try:
                if bc["kind"] == "copy":
                    await bot.copy_message(uid, bc["chat"], bc["mid"])
                else:
                    await bot.send_message(uid, bc["text"], parse_mode="HTML")
                ok += 1
            except RetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
                if attempt == 1:
                    continue
                fail += 1
            except Forbidden:
                M.users.update_one({"_id": uid}, {"$set": {"blocked": True}}, upsert=True)
                blocked += 1
            except Exception as e:
                logging.warning("broadcast fail %s: %s", uid, e)
                fail += 1
            break
        await asyncio.sleep(0.05)               # ~20 msg/sec, Telegram limit se neeche
    await bot.send_message(admin_id, f"📢 <b>Broadcast complete</b>\n\n✅ Delivered: {ok}\n"
                                     f"🚫 Bot block kiya: {blocked}\n⚠️ Failed: {fail}\n👥 Total: {len(ids)}",
                           parse_mode="HTML")


# ---------------------------------------------------------------- main
def start_health_server():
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
    app.add_handler(TypeHandler(Update, track_user), group=-1)
    app.add_handler(CommandHandler("start", home))
    app.add_handler(CommandHandler("broadcast", broadcast_cmd))
    app.add_handler(CallbackQueryHandler(broadcast_cb, pattern=r"^bc:"))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CallbackQueryHandler(admin_cb, pattern=r"^a:"))
    app.add_handler(CallbackQueryHandler(decide, pattern=r"^(ok|no):"))
    app.add_handler(CallbackQueryHandler(user_cb, pattern=r"^(home|buy|my|hist|ch|pl|cp|pay|done)"))
    app.add_handler(MessageHandler(filters.PHOTO | filters.ANIMATION | filters.VIDEO | filters.Document.IMAGE,
                                   media_handler))
    app.add_handler(MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.FORWARDED, text_handler))
    app.job_queue.run_repeating(expire_job, interval=3600, first=30)
    app.run_polling()


if __name__ == "__main__":
    main()
