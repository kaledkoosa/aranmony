import os
import asyncio
from contextlib import asynccontextmanager
import psycopg2
from psycopg2.pool import ThreadedConnectionPool
from fastapi import FastAPI, Form, UploadFile, File, HTTPException
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo, BufferedInputFile
import uvicorn

# --- إعدادات البيئة الحساسة (تُقرأ من Render فقط) ---
def get_required_env(key: str) -> str:
    val = os.getenv(key, "").strip()
    if not val:
        raise RuntimeError(f"❌ خطأ أمني: المتغير البيئي {key} غير مضبوط في إعدادات Render!")
    return val

BOT_TOKEN = get_required_env("BOT_TOKEN")
ADMIN_ID = int(get_required_env("ADMIN_ID"))
DATABASE_URL = get_required_env("DATABASE_URL")
DEPOSIT_TON_ADDRESS = get_required_env("DEPOSIT_TON_ADDRESS")
DEPOSIT_CWALLET_ID = get_required_env("DEPOSIT_CWALLET_ID")
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()

# --- إعدادات الأرباح والتسعير ---
AD_REWARD = 0.001             # مكافأة مشاهدة الإعلان
REFERRAL_BONUS = 0.01         # مكافأة الإحالة بعد 10 إعلانات
REFERRAL_ADS_REQ = 10         # عدد الإعلانات المطلوبة لتفعيل الإحالة

# تسعير المعلنين ومكافآت المنفذين
TG_PRICE_PER_USER = 0.003     # 0.30$ لكل 100 مشترك
TG_WORKER_REWARD = 0.002      # ربح المنفذ (والباقي 0.001$ صافي ربحك)

EXT_PRICE_PER_USER = 0.01     # 1.00$ لكل 100 منفذ
EXT_WORKER_REWARD = 0.005     # ربح المنفذ (والباقي 0.005$ صافي ربحك)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
pool = ThreadedConnectionPool(minconn=1, maxconn=10, dsn=DATABASE_URL)

def execute_query(query, params=(), fetchone=False, fetchall=False, commit=False):
    conn = pool.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute(query, params)
            res = None
            if fetchone:
                res = cur.fetchone()
            elif fetchall:
                res = cur.fetchall()
            if commit:
                conn.commit()
            return res
    finally:
        pool.putconn(conn)

def init_db():
    execute_query("""
    CREATE TABLE IF NOT EXISTS users (
        user_id BIGINT PRIMARY KEY,
        full_name TEXT DEFAULT 'مستخدم',
        balance DOUBLE PRECISION DEFAULT 0.0,
        ad_balance DOUBLE PRECISION DEFAULT 0.0,
        ads_watched INTEGER DEFAULT 0,
        referred_by BIGINT DEFAULT NULL,
        ref_rewarded BOOLEAN DEFAULT FALSE,
        referrals_count INTEGER DEFAULT 0,
        completed_tasks TEXT DEFAULT ''
    )
    """, commit=True)

    execute_query("ALTER TABLE users ADD COLUMN IF NOT EXISTS full_name TEXT DEFAULT 'مستخدم'", commit=True)

    execute_query("""
    CREATE TABLE IF NOT EXISTS tasks (
        id SERIAL PRIMARY KEY,
        creator_id BIGINT,
        task_type TEXT,
        title TEXT,
        reward DOUBLE PRECISION,
        link TEXT,
        channel_username TEXT DEFAULT '',
        remaining_qty INTEGER DEFAULT 1
    )
    """, commit=True)

    execute_query("""
    CREATE TABLE IF NOT EXISTS task_proofs (
        id SERIAL PRIMARY KEY,
        task_id INTEGER,
        user_id BIGINT,
        status TEXT DEFAULT 'pending'
    )
    """, commit=True)

    execute_query("""
    CREATE TABLE IF NOT EXISTS deposits (
        id SERIAL PRIMARY KEY,
        user_id BIGINT,
        method TEXT,
        amount DOUBLE PRECISION,
        tx_id TEXT UNIQUE,
        status TEXT DEFAULT 'pending'
    )
    """, commit=True)

    execute_query("""
    CREATE TABLE IF NOT EXISTS withdrawals (
        id SERIAL PRIMARY KEY,
        user_id BIGINT,
        method TEXT,
        address TEXT,
        amount DOUBLE PRECISION,
        status TEXT DEFAULT 'pending'
    )
    """, commit=True)

init_db()

# --- تشغيل البوت تلقائياً مع السيرفر ---
@asynccontextmanager
async def lifespan(app: FastAPI):
    await bot.delete_webhook(drop_pending_updates=True)
    polling_task = asyncio.create_task(dp.start_polling(bot))
    yield
    polling_task.cancel()
    await bot.session.close()

app = FastAPI(lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

# --- أوامر البوت ورسالة الترحيب ---
@dp.message(Command("start"))
async def start_cmd(message: types.Message):
    user_id = message.from_user.id
    first_name = message.from_user.first_name or "مستخدم"
    args = message.text.split()
    ref_id = int(args[1]) if len(args) > 1 and args[1].isdigit() and int(args[1]) != user_id else None

    existing = execute_query("SELECT user_id FROM users WHERE user_id = %s", (user_id,), fetchone=True)
    if not existing:
        execute_query(
            "INSERT INTO users (user_id, full_name, referred_by) VALUES (%s, %s, %s)",
            (user_id, first_name, ref_id),
            commit=True
        )
        if ref_id:
            execute_query("UPDATE users SET referrals_count = referrals_count + 1 WHERE user_id = %s", (ref_id,), commit=True)
    else:
        execute_query("UPDATE users SET full_name = %s WHERE user_id = %s", (first_name, user_id), commit=True)

    welcome_text = (
        f"👋 أهلاً بك يا **{first_name}** في منصة المهام والإعلانات!\n\n"
        f"💰 نفّذ المهام وشاهد الإعلانات لربح **USDT**\n"
        f"👥 اربح `{REFERRAL_BONUS}$` عن كل صديق يشاهد {REFERRAL_ADS_REQ} إعلانات\n"
        f"📢 روّج لقناتك (100 مشترك بـ 0.30$ فقط!)\n"
        f"⚡ سحب فوري على **Tonkeeper** أو **Cwallet ID** بدون رسوم!"
    )

    if WEBAPP_URL:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🚀 فتح التطبيق المصغر", web_app=WebAppInfo(url=WEBAPP_URL))
        ]])
        await message.answer(welcome_text, reply_markup=kb, parse_mode="Markdown")
    else:
        await message.answer(welcome_text, parse_mode="Markdown")

# --- أزرار الأدمن للموافقة والرفض ---
@dp.callback_query(F.data.startswith("dep_"))
async def handle_deposit_cb(call: types.CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    _, action, dep_id = call.data.split("_")
    dep = execute_query("SELECT user_id, amount, status FROM deposits WHERE id = %s", (int(dep_id),), fetchone=True)
    if not dep or dep[2] != "pending":
        return await call.answer("تمت المعالجة مسبقاً!", show_alert=True)

    user_id, amount, _ = dep
    if action == "ok":
        execute_query("UPDATE deposits SET status = 'approved' WHERE id = %s", (int(dep_id),), commit=True)
        execute_query("UPDATE users SET ad_balance = ad_balance + %s WHERE user_id = %s", (amount, user_id), commit=True)
        await call.message.edit_text(call.message.text + "\n\n✅ **تم تأكيد الإيداع**", parse_mode="Markdown")
        await bot.send_message(user_id, f"✅ تم قبول إيداعك بقيمة **{amount}$** وإضافته لرصيد الترويج!")
    else:
        execute_query("UPDATE deposits SET status = 'rejected' WHERE id = %s", (int(dep_id),), commit=True)
        await call.message.edit_text(call.message.text + "\n\n❌ **تم رفض الإيداع**", parse_mode="Markdown")
        await bot.send_message(user_id, f"❌ تم رفض طلب الإيداع #{dep_id}.")

@dp.callback_query(F.data.startswith("proof_"))
async def handle_proof_cb(call: types.CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    _, action, proof_id = call.data.split("_")
    proof = execute_query("SELECT task_id, user_id, status FROM task_proofs WHERE id = %s", (int(proof_id),), fetchone=True)
    if not proof or proof[2] != "pending":
        return await call.answer("تمت المراجعة مسبقاً!", show_alert=True)

    task_id, user_id, _ = proof
    task = execute_query("SELECT reward, title FROM tasks WHERE id = %s", (task_id,), fetchone=True)
    if action == "ok" and task:
        reward, title = task
        execute_query("UPDATE task_proofs SET status = 'approved' WHERE id = %s", (int(proof_id),), commit=True)
        execute_query("UPDATE users SET balance = balance + %s WHERE user_id = %s", (reward, user_id), commit=True)
        await call.message.edit_caption(caption=call.message.caption + "\n\n✅ **تم القبول ومنح المكافأة**", parse_mode="Markdown")
        await bot.send_message(user_id, f"✅ تم قبول إثباتك في **{title}** وإضافة `{reward}$` لرصيدك!", parse_mode="Markdown")
    else:
        execute_query("UPDATE task_proofs SET status = 'rejected' WHERE id = %s", (int(proof_id),), commit=True)
        await call.message.edit_caption(caption=call.message.caption + "\n\n❌ **تم رفض الإثبات**", parse_mode="Markdown")
        await bot.send_message(user_id, f"❌ تم رفض لقطة الشاشة للمهمة #{task_id}.")

@dp.callback_query(F.data.startswith("wd_"))
async def handle_withdraw_cb(call: types.CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    _, action, wd_id = call.data.split("_")
    wd = execute_query("SELECT user_id, amount, status FROM withdrawals WHERE id = %s", (int(wd_id),), fetchone=True)
    if not wd or wd[2] != "pending":
        return await call.answer("تمت المعالجة مسبقاً!", show_alert=True)

    user_id, amount, _ = wd
    if action == "ok":
        execute_query("UPDATE withdrawals SET status = 'approved' WHERE id = %s", (int(wd_id),), commit=True)
        await call.message.edit_text(call.message.text + "\n\n✅ **تم التحويل**", parse_mode="Markdown")
        await bot.send_message(user_id, f"✅ تم إرسال سحبك بقيمة **{amount}$** بنجاح!")
    else:
        execute_query("UPDATE withdrawals SET status = 'rejected' WHERE id = %s", (int(wd_id),), commit=True)
        execute_query("UPDATE users SET balance = balance + %s WHERE user_id = %s", (amount, user_id), commit=True)
        await call.message.edit_text(call.message.text + "\n\n❌ **تم الرفض وإعادة الرصيد**", parse_mode="Markdown")
        await bot.send_message(user_id, f"❌ تم رفض السحب وأُعيد مبلغ **{amount}$** لرصيدك.")
# --- نقاط اتصال التطبيق المصغر (API) ---
@app.get("/")
async def serve_frontend():
    return FileResponse("index.html")

@app.get("/api/init/{user_id}")
async def init_user(user_id: int, name: str = "مستخدم"):
    execute_query(
        "INSERT INTO users (user_id, full_name) VALUES (%s, %s) ON CONFLICT (user_id) DO UPDATE SET full_name = EXCLUDED.full_name",
        (user_id, name), commit=True
    )
    user = execute_query(
        "SELECT balance, ad_balance, ads_watched, referrals_count, completed_tasks FROM users WHERE user_id = %s",
        (user_id,), fetchone=True
    )
    balance, ad_balance, ads_watched, ref_count, completed_str = user
    completed_ids = [int(x) for x in completed_str.split(",") if x]

    bot_info = await bot.get_me()
    ref_link = f"https://t.me{bot_info.username}?start={user_id}"

    ref_rows = execute_query(
        "SELECT full_name, ads_watched, ref_rewarded FROM users WHERE referred_by = %s ORDER BY ads_watched DESC LIMIT 50",
        (user_id,), fetchall=True
    )
    referrals_list = [
        {"name": r[0] or "مستخدم", "ads": r[1], "rewarded": r[2]}
        for r in ref_rows
    ]

    rows = execute_query(
        "SELECT id, task_type, title, reward, link, remaining_qty FROM tasks WHERE remaining_qty > 0 ORDER BY id DESC",
        fetchall=True
    )
    tasks = [
        {"id": r[0], "type": r[1], "title": r[2], "reward": r[3], "link": r[4], "qty": r[5], "done": r[0] in completed_ids}
        for r in rows
    ]

    return {
        "balance": round(balance, 4),
        "ad_balance": round(ad_balance, 4),
        "ads_watched": ads_watched,
        "ad_reward": AD_REWARD,
        "ref_count": ref_count,
        "ref_link": ref_link,
        "referrals_list": referrals_list,
        "bot_username": bot_info.username,
        "ton_address": DEPOSIT_TON_ADDRESS,
        "cwallet_id": DEPOSIT_CWALLET_ID,
        "tasks": tasks
    }

@app.post("/api/watch_ad")
async def watch_ad(user_id: int = Form(...)):
    user = execute_query(
        "SELECT balance, ads_watched, referred_by, ref_rewarded FROM users WHERE user_id = %s",
        (user_id,), fetchone=True
    )
    if not user:
        raise HTTPException(status_code=404, detail="المستخدم غير موجود")

    balance, ads_watched, referred_by, ref_rewarded = user
    new_ads = ads_watched + 1
    new_balance = round(balance + AD_REWARD, 4)

    if new_ads >= REFERRAL_ADS_REQ and referred_by and not ref_rewarded:
        execute_query(
            "UPDATE users SET ads_watched = %s, balance = %s, ref_rewarded = TRUE WHERE user_id = %s",
            (new_ads, new_balance, user_id), commit=True
        )
        execute_query(
            "UPDATE users SET balance = balance + %s WHERE user_id = %s",
            (REFERRAL_BONUS, referred_by), commit=True
        )
        try:
            await bot.send_message(
                referred_by,
                f"🎉 أكمل صديقك المدعو مشاهدة {REFERRAL_ADS_REQ} إعلانات!\nتمت إضافة **{REFERRAL_BONUS}$** لرصيدك.",
                parse_mode="Markdown"
            )
        except Exception:
            pass
    else:
        execute_query(
            "UPDATE users SET ads_watched = %s, balance = %s WHERE user_id = %s",
            (new_ads, new_balance, user_id), commit=True
        )

    return {"new_balance": new_balance, "ads_watched": new_ads}

@app.post("/api/create_task")
async def create_task(
    user_id: int = Form(...),
    task_type: str = Form(...),
    title: str = Form(...),
    qty: int = Form(...),
    link: str = Form(...),
    channel_username: str = Form("")
):
    if qty < 10:
        raise HTTPException(status_code=400, detail="الحد الأدنى للطلب هو 10 منفذين.")

    if task_type == "telegram":
        unit_price = TG_PRICE_PER_USER
        worker_reward = TG_WORKER_REWARD
    else:
        unit_price = EXT_PRICE_PER_USER
        worker_reward = EXT_WORKER_REWARD

    total_cost = round(unit_price * qty, 4)
    user = execute_query("SELECT ad_balance FROM users WHERE user_id = %s", (user_id,), fetchone=True)
    if not user or user[0] < total_cost:
        raise HTTPException(status_code=400, detail=f"رصيد الترويج غير كافٍ! التكلفة: {total_cost}$")

    clean_channel = ""
    if task_type == "telegram":
        clean_channel = channel_username.strip()
        if not clean_channel.startswith("@"):
            clean_channel = "@" + clean_channel
        try:
            bot_info = await bot.get_me()
            member = await bot.get_chat_member(chat_id=clean_channel, user_id=bot_info.id)
            if member.status not in ["administrator", "creator"]:
                raise HTTPException(status_code=400, detail="⚠️ يجب إضافة البوت كمشرف (Admin) في قناتك أولاً ليتم التحقق تلقائياً!")
        except HTTPException as he:
            raise he
        except Exception:
            raise HTTPException(status_code=400, detail="⚠️ تعذر الوصول للقناة! تأكد من رفع البوت مشرفاً وصحة المعرّف.")

    execute_query("UPDATE users SET ad_balance = ad_balance - %s WHERE user_id = %s", (total_cost, user_id), commit=True)
    execute_query(
        "INSERT INTO tasks (creator_id, task_type, title, reward, link, channel_username, remaining_qty) VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (user_id, task_type, title.strip(), worker_reward, link.strip(), clean_channel, qty),
        commit=True
    )
    return {"status": "ok"}

@app.post("/api/verify_tg_task")
async def verify_tg_task(user_id: int = Form(...), task_id: int = Form(...)):
    user = execute_query("SELECT balance, completed_tasks FROM users WHERE user_id = %s", (user_id,), fetchone=True)
    task = execute_query("SELECT reward, channel_username, remaining_qty FROM tasks WHERE id = %s", (task_id,), fetchone=True)

    if not user or not task or task[2] <= 0:
        raise HTTPException(status_code=400, detail="المهمة غير متاحة أو انتهى العدد المطلوب.")

    completed_list = [x for x in user[1].split(",") if x]
    if str(task_id) in completed_list:
        raise HTTPException(status_code=400, detail="أنجزت هذه المهمة مسبقاً!")

    reward, channel_username, _ = task
    try:
        member = await bot.get_chat_member(chat_id=channel_username, user_id=user_id)
        if member.status in ["left", "kicked"]:
            raise HTTPException(status_code=400, detail="يرجى الاشتراك في القناة أولاً ثم الضغط على تحقق!")
    except HTTPException as he:
        raise he
    except Exception:
        raise HTTPException(status_code=400, detail="تعذر التحقق من الاشتراك حالياً.")

    completed_list.append(str(task_id))
    new_balance = round(user[0] + reward, 4)
    execute_query("UPDATE users SET balance = %s, completed_tasks = %s WHERE user_id = %s", (new_balance, ",".join(completed_list), user_id), commit=True)
    execute_query("UPDATE tasks SET remaining_qty = remaining_qty - 1 WHERE id = %s", (task_id,), commit=True)
    return {"status": "ok", "new_balance": new_balance}

@app.post("/api/submit_screenshot")
async def submit_screenshot(user_id: int = Form(...), task_id: int = Form(...), file: UploadFile = File(...)):
    user = execute_query("SELECT completed_tasks FROM users WHERE user_id = %s", (user_id,), fetchone=True)
    task = execute_query("SELECT title, reward, remaining_qty FROM tasks WHERE id = %s", (task_id,), fetchone=True)

    if not user or not task or task[2] <= 0:
        raise HTTPException(status_code=400, detail="المهمة غير متاحة حالياً.")

    completed_list = [x for x in user[0].split(",") if x]
    if str(task_id) in completed_list:
        raise HTTPException(status_code=400, detail="أرسلت إثبات هذه المهمة مسبقاً!")

    img_bytes = await file.read()
    completed_list.append(str(task_id))
    execute_query("UPDATE users SET completed_tasks = %s WHERE user_id = %s", (",".join(completed_list), user_id), commit=True)
    execute_query("UPDATE tasks SET remaining_qty = remaining_qty - 1 WHERE id = %s", (task_id,), commit=True)

    proof = execute_query(
        "INSERT INTO task_proofs (task_id, user_id) VALUES (%s, %s) RETURNING id",
        (task_id, user_id), fetchone=True, commit=True
    )
    proof_id = proof[0]

    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ قبول ومنح المكافأة", callback_data=f"proof_ok_{proof_id}"),
        InlineKeyboardButton(text="❌ رفض الإثبات", callback_data=f"proof_no_{proof_id}")
    ]])
    photo = BufferedInputFile(img_bytes, filename=file.filename or "proof.jpg")
    await bot.send_photo(
        chat_id=ADMIN_ID,
        photo=photo,
        caption=f"📸 **إثبات مهمة خارجية #{proof_id}**\n📌 المهمة: {task[0]}\n👤 المستخدم: `{user_id}`\n💵 المكافأة: `{task[1]}$`",
        reply_markup=kb,
        parse_mode="Markdown"
    )
    return {"status": "ok"}

@app.post("/api/deposit")
async def create_deposit(user_id: int = Form(...), method: str = Form(...), amount: float = Form(...), tx_id: str = Form(...)):
    if amount < 0.3:
        raise HTTPException(status_code=400, detail="الحد الأدنى للإيداع 0.30$")

    clean_tx = tx_id.strip()
    exists = execute_query("SELECT id FROM deposits WHERE tx_id = %s", (clean_tx,), fetchone=True)
    if exists:
        raise HTTPException(status_code=400, detail="رقم العملية (TxID) مستخدم مسبقاً!")

    dep = execute_query(
        "INSERT INTO deposits (user_id, method, amount, tx_id) VALUES (%s, %s, %s, %s) RETURNING id",
        (user_id, method, amount, clean_tx), fetchone=True, commit=True
    )
    dep_id = dep[0]

    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ تأكيد الإيداع", callback_data=f"dep_ok_{dep_id}"),
        InlineKeyboardButton(text="❌ رفض", callback_data=f"dep_no_{dep_id}")
    ]])
    await bot.send_message(
        chat_id=ADMIN_ID,
        text=f"💳 **طلب إيداع ترويج #{dep_id}**\n👤 المستخدم: `{user_id}`\n🌐 الطريقة: `{method}`\n💵 المبلغ: `{amount}$`\n🧾 العملية: `{clean_tx}`",
        reply_markup=kb,
        parse_mode="Markdown"
    )
    return {"status": "ok"}

@app.post("/api/withdraw")
async def request_withdraw(user_id: int = Form(...), method: str = Form(...), address: str = Form(...), amount: float = Form(...)):
    min_wd = 0.1 if method == "Cwallet" else 1.0
    if amount < min_wd:
        raise HTTPException(status_code=400, detail=f"الحد الأدنى للسحب عبر {method} هو {min_wd}$")

    user = execute_query("SELECT balance FROM users WHERE user_id = %s", (user_id,), fetchone=True)
    if not user or user[0] < amount:
        raise HTTPException(status_code=400, detail="رصيدك القابل للسحب غير كافٍ!")

    execute_query("UPDATE users SET balance = balance - %s WHERE user_id = %s", (amount, user_id), commit=True)
    wd = execute_query(
        "INSERT INTO withdrawals (user_id, method, address, amount) VALUES (%s, %s, %s, %s) RETURNING id",
        (user_id, method, address.strip(), amount), fetchone=True, commit=True
    )
    wd_id = wd[0]

    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ تم التحويل", callback_data=f"wd_ok_{wd_id}"),
        InlineKeyboardButton(text="❌ رفض وإعادة الرصيد", callback_data=f"wd_no_{wd_id}")
    ]])
    await bot.send_message(
        chat_id=ADMIN_ID,
        text=f"💸 **طلب سحب #{wd_id}**\n👤 المستخدم: `{user_id}`\n🏦 الوسيلة: `{method}`\n📍 العنوان/ID: `{address}`\n💵 المبلغ: `{amount}$`",
        reply_markup=kb,
        parse_mode="Markdown"
    )
    return {"status": "ok"}

if __name__ == "__main__":
    port = int(os.getenv("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
