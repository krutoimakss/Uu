import os, re, asyncio, random, sqlite3
from telegram import Update, InlineKeyboardButton as B, InlineKeyboardMarkup as K
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, MessageHandler, filters
from telethon import TelegramClient, functions, errors
from telethon.sessions import StringSession

db=sqlite3.connect(os.getenv("DB_PATH","hunter.db"))
db.execute("CREATE TABLE IF NOT EXISTS watch(name TEXT PRIMARY KEY, status TEXT DEFAULT 'unknown', favorite INTEGER DEFAULT 0)")
db.commit()
owner=int(os.environ["OWNER_ID"])
client=TelegramClient(StringSession(os.environ["TG_SESSION"]),int(os.environ["API_ID"]),os.environ["API_HASH"])
lock=asyncio.Lock()
active=False
def score(n):
    return min(5,max(1, 7-len(n)+(1 if n.isalpha() else 0)+(1 if len(set(n))<=3 else 0)))
def menu():
    return K([[B("⌕ Начать поиск",callback_data="start"),B("■ Остановить",callback_data="stop")],[B("◆ Найденные",callback_data="found"),B("★ Избранное",callback_data="fav")],[B("▥ Статистика",callback_data="stats"),B("♛ Оценка имени",callback_data="help")],[B("↗ Fragment",url="https://fragment.com")]])
async def home(u,c):
    if u.effective_user.id!=owner:return
    await u.effective_message.reply_text("♛ USERNAME HUNTER\n━━━━━━━━━━━━━━━━\n「 Охотник за редкими именами 」\n◈ /add имя — добавить в поиск\n◈ /fav имя — избранное\n◈ /generate — варианты имён",reply_markup=menu())
async def add(u,c):
    if u.effective_user.id!=owner:return
    names=[n.lower().lstrip("@") for n in c.args if re.fullmatch(r"@?[a-zA-Z][a-zA-Z0-9_]{3,31}",n)]
    for n in names:db.execute("INSERT OR IGNORE INTO watch(name) VALUES (?)",(n,))
    db.commit()
    await u.message.reply_text(f"✓ Принято: {len(names)}",reply_markup=menu())
async def fav(u,c):
    if u.effective_user.id!=owner:return
    for n in c.args:
        n=n.lower().lstrip("@")
        if re.fullmatch(r"[a-z][a-z0-9_]{3,31}",n):
            db.execute("INSERT INTO watch(name,favorite) VALUES (?,1) ON CONFLICT(name) DO UPDATE SET favorite=1",(n,))
    db.commit()
    await u.message.reply_text("★ Избранное обновлено",reply_markup=menu())
async def generate(u,c):
    if u.effective_user.id!=owner:return
    names=list(dict.fromkeys("".join(random.choice("bcdfghjklmnprstvz" if i%2==0 else "aeiou") for i in range(5)) for _ in range(12)))
    await u.message.reply_text("✦ Кандидаты (не проверены)\n"+"\n".join("@"+n+"  "+"★"*score(n) for n in names)+"\n\n/add "+" ".join(names))
async def callback(u,c):
    global active
    q=u.callback_query
    if u.effective_user.id!=owner:await q.answer();return
    await q.answer()
    a=q.data
    if a in ("start","stop"):
        active=a=="start"
        t="✓ Поиск включён" if active else "■ Поиск остановлен"
    elif a in ("found","fav"):
        rows=db.execute("SELECT name,status FROM watch WHERE "+("status='available'" if a=="found" else "favorite=1")+" LIMIT 50").fetchall()
        t="\n".join("◈ @"+n+" — "+s for n,s in rows) or "◇ Список пуст"
    elif a=="stats":
        t="▥ Статистика\n"+"\n".join(f"{s}: {k}" for s,k in db.execute("SELECT status,count(*) FROM watch GROUP BY status"))
    else:t="♛ Оценка: отправь @username. Звёзды — эвристика, не цена TON."
    await q.message.reply_text(t,reply_markup=menu())
async def evaluate(u,c):
    if u.effective_user.id!=owner:return
    n=u.message.text.strip().lower().lstrip("@")
    if re.fullmatch(r"[a-z][a-z0-9_]{3,31}",n):
        await u.message.reply_text(f"♛ @{n}\n◈ Длина: {len(n)}\n◈ Редкость: "+"★"*score(n)+"☆"*(5-score(n))+"\n◇ Цена TON не определена",reply_markup=K([[B("↗ Fragment",url="https://fragment.com/username/"+n)]]))
async def scan(app):
    while True:
        if active:
            rows=db.execute("SELECT name,status FROM watch ORDER BY name").fetchall()
            for n,old in rows:
                if not active:break
                try:
                    async with lock:
                        ok=await client(functions.account.CheckUsernameRequest(n))
                    s="available" if ok else "unavailable"
                except errors.UsernamePurchaseAvailableError:s="fragment"
                except (errors.UsernameInvalidError,errors.UsernameOccupiedError):s="unavailable"
                except errors.FloodWaitError as e:
                    await asyncio.sleep(e.seconds+5);continue
                except Exception:
                    await asyncio.sleep(60);continue
                db.execute("UPDATE watch SET status=? WHERE name=?",(s,n));db.commit()
                if s=="available" and old!=s:
                    await app.bot.send_message(owner,f"♛ ЮЗЕРНЕЙМ НАЙДЕН!\n━━━━━━━━━━━━━━━━\n◈ @{n}\n◈ Доступен на момент проверки\n◈ Редкость: "+"★"*score(n),reply_markup=K([[B("↗ Telegram",url="https://t.me/"+n),B("↗ Fragment",url="https://fragment.com/username/"+n)]]))
                await asyncio.sleep(15)
        await asyncio.sleep(60)
async def init(app):
    await client.connect()
    if not await client.is_user_authorized():raise RuntimeError("TG_SESSION is not authorized")
    app.bot_data["scanner"]=asyncio.create_task(scan(app))
async def shutdown(app):
    task=app.bot_data.get("scanner")
    if task:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
    await client.disconnect()
if __name__=="__main__":
    app=Application.builder().token(os.environ["BOT_TOKEN"]).post_init(init).post_shutdown(shutdown).build()
    for cmd,fn in [("start",home),("add",add),("fav",fav),("generate",generate)]:app.add_handler(CommandHandler(cmd,fn))
    app.add_handler(CallbackQueryHandler(callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,evaluate))
    app.run_polling()
