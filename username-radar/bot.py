import asyncio
import hmac
import logging
import os
import re
import sqlite3
import time
from pathlib import Path

import httpx
from bs4 import BeautifulSoup
from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, MessageHandler, filters
from telethon import TelegramClient, errors, functions, utils
from telethon.sessions import StringSession

NAME = re.compile(r"[a-z][a-z0-9_]{3,30}[a-z0-9]")
MARKET = "https://fragment.com/"
HOME = "✦  РАДАР ИМЁН\n\nПосмотри аукционы или отправь @имя, чтобы следить за ним."
logging.basicConfig(level=logging.WARNING)
logging.getLogger("telegram").setLevel(logging.CRITICAL)
logging.getLogger("httpx").setLevel(logging.WARNING)


def menu():
    return InlineKeyboardMarkup([
        [Button("✧ Аукционы", callback_data="market"), Button("☆ Мой список", callback_data="list")],
        [Button("◎ Слежение", callback_data="status"), Button("→ Fragment", url=MARKET)],
    ])


def parse_market(html):
    soup = BeautifulSoup(html, "html.parser")
    lots = {}
    for row in soup.select("tr"):
        link = row.select_one('a[href^="/username/"]')
        price = row.select_one(".table-cell-value.tm-value.icon-ton, .icon-ton")
        if not link or not price:
            continue
        name = link["href"].split("/")[-1]
        value = price.get_text(strip=True).replace(",", "").replace(" ", "").replace("\xa0", "")
        if re.fullmatch(r"[a-zA-Z0-9_]{1,32}", name) and re.fullmatch(r"\d+(?:\.\d+)?", value):
            lots[name] = float(value)
    return sorted(lots.items(), key=lambda item: -item[1])[:8]


async def market():
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            page = await client.get(MARKET, params={"filter": "auction", "sort": "price_desc"})
            page.raise_for_status()
        lots = parse_market(page.text)
    except httpx.HTTPError:
        lots = []
    if not lots:
        return "◇ Fragment сейчас не вернул список лотов. Открой площадку кнопкой ниже.", menu()
    lines = ["✦  АУКЦИОНЫ", "Имена с верхней части списка по цене", ""]
    buttons = []
    for name, price in lots:
        lines.append(f"◇ @{name}  ·  {price:,.9f}".rstrip("0").rstrip(".") + " TON")
        buttons.append([Button(f"↗ @{name}", url=MARKET + "username/" + name)])
    return "\n".join(lines), InlineKeyboardMarkup(buttons + [[Button("← В меню", callback_data="home")]])


def db(app):
    return app.bot_data["db"]


async def handle(update: Update, context):
    app = context.application
    chat = update.effective_chat
    if chat and chat.type == "private" and not app.bot_data["owner"]:
        command = (update.effective_message.text or "").split()
        code = os.getenv("PAIR_CODE")
        if len(command) == 2 and command[0] == "/start" and code and hmac.compare_digest(command[1].encode(), code.encode()):
            app.bot_data["owner"] = update.effective_user.id
            db(app).execute("insert or replace into owner values (1,?)", (update.effective_user.id,))
    if not chat or chat.type != "private" or update.effective_user.id != app.bot_data["owner"]:
        if update.callback_query:
            await update.callback_query.answer()
        return
    query = update.callback_query
    if query:
        await query.answer()
    action = query.data if query else (update.effective_message.text or "").strip()
    conn = db(app)
    keyboard = menu()
    if action in ("market", "/market"):
        message, keyboard = await market()
    elif action in ("list", "/list"):
        names = conn.execute("select name,state from watch order by name").fetchall()
        message = "☆  МОЙ СПИСОК\n\n" + ("\n".join(f"@{n}  ·  {s}" for n,s in names) or "Пока пусто. Отправь @имя.")
        if names:
            message += "\n\nУбрать имя — /remove имя"
    elif action in ("status", "arm", "off"):
        if action == "off":
            conn.execute("update settings set armed=0")
        elif action == "arm" and app.bot_data.get("client"):
            conn.execute("update settings set armed=1")
        armed = conn.execute("select armed from settings").fetchone()[0]
        ready = bool(app.bot_data.get("client"))
        message = "◎  СЛЕЖЕНИЕ\n\n" + ("Проверка списка включена." if ready else "Для проверки имён подключи аккаунт и канал в настройках запуска.")
        if ready:
            message += "\nЗахват " + ("включён." if armed else "выключен.") + "\nПервое свободное имя из списка будет назначено каналу после включения захвата."
            keyboard = InlineKeyboardMarkup([[Button("Выключить захват" if armed else "Включить захват", callback_data="off" if armed else "arm")], [Button("← В меню", callback_data="home")]])
    elif action.startswith(("/remove ", "/watch ", "@")):
        name = action.split()[-1].lstrip("@").lower()
        if not NAME.fullmatch(name):
            message = "Для базового имени нужно 5–32 латинских символа. Начни с буквы. Внутри допустимы цифры и подчёркивания."
        elif action.startswith("/remove "):
            removed = conn.execute("delete from watch where name=?", (name,)).rowcount
            message = f"✓ @{name} убрано." if removed else "Этого имени нет в списке."
        elif conn.execute("select 1 from watch where name=?", (name,)).fetchone():
            message = f"☆ @{name} уже в списке."
        elif conn.execute("select count(*) from watch").fetchone()[0] >= 32:
            message = "Список заполнен. Удали одно из 32 имён командой /remove имя."
        else:
            conn.execute("insert into watch(name) values (?)", (name,))
            message = f"☆ @{name} добавлено в список."
    else:
        message = HOME
    await update.effective_message.reply_text(message, reply_markup=keyboard)


async def scan(app):
    client = app.bot_data["client"]
    channel = app.bot_data["channel"]
    conn = db(app)
    while True:
        delay = 30
        row = conn.execute("select name,state from watch where state != 'получено' order by checked,name limit 1").fetchone()
        if row:
            name, old = row
            conn.execute("update watch set checked=? where name=?", (time.time(), name))
            try:
                try:
                    free = await client(functions.channels.CheckUsernameRequest(channel, name))
                    state = "свободно" if free else "занято"
                    if free and conn.execute("select armed from settings").fetchone()[0]:
                        current = (await client(functions.channels.GetChannelsRequest([channel]))).chats[0]
                        if current.username or getattr(current, "usernames", None):
                            state = "у канала уже есть имя"
                            conn.execute("update settings set armed=0")
                        else:
                            # Disarm before the network write, including an ambiguous timeout.
                            conn.execute("update settings set armed=0")
                            await client(functions.channels.UpdateUsernameRequest(channel, name))
                            state = "получено"
                except errors.UsernameOccupiedError:
                    state = "занято"
                except errors.UsernamePurchaseAvailableError:
                    state = "доступно через Fragment"
                except errors.UsernameInvalidError:
                    state = "недопустимо"
                if state != old:
                    conn.execute("update watch set state=? where name=?", (state, name))
                    await app.bot.send_message(app.bot_data["owner"], f"✦ @{name}  ·  {state}", reply_markup=menu())
            except errors.FloodWaitError as exc:
                delay = max(delay, exc.seconds + 1)
            except Exception as exc:
                logging.warning("Check failed (%s)", type(exc).__name__)
                conn.execute("update watch set state=? where name=? and state != ?", ("ошибка проверки", name, "получено"))
        await asyncio.sleep(delay)


async def start(app):
    store = Path(os.getenv("DATA_DIR") or os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or "data")
    store.mkdir(exist_ok=True, parents=True)
    conn = sqlite3.connect(store / "radar.sqlite", isolation_level=None)
    conn.executescript("""
        create table if not exists watch(name text primary key,state text default 'в очереди', checked real default 0);
        create table if not exists owner(slot integer primary key, user_id integer);
        create table if not exists settings(armed integer);
        insert into settings select 0 where not exists(select 1 from settings);
    """)
    saved = conn.execute("select user_id from owner where slot=1").fetchone()
    app.bot_data.update(owner=int(os.getenv("OWNER_ID") or (saved[0] if saved else 0)), db=conn)
    if os.getenv("TG_SESSION"):
        client = TelegramClient(StringSession(os.environ["TG_SESSION"]), int(os.environ["API_ID"]), os.environ["API_HASH"], flood_sleep_threshold=0)
        await client.connect()
        if not await client.is_user_authorized():
            raise RuntimeError("User session requires authorization")
        target = int(os.environ["CHANNEL_ID"])
        async for dialog in client.iter_dialogs():
            if dialog.is_channel and utils.get_peer_id(dialog.entity) == target:
                app.bot_data.update(client=client, channel=dialog.input_entity)
                break
        else:
            raise RuntimeError("Configured channel missing from dialogs")
        app.bot_data["task"] = asyncio.create_task(scan(app))


async def stop(app):
    if task := app.bot_data.get("task"):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await app.bot_data["client"].disconnect()
    db(app).close()


if __name__ == "__main__":
    app = Application.builder().token(os.environ["BOT_TOKEN"]).post_init(start).post_shutdown(stop).build()
    app.add_handler(CallbackQueryHandler(handle))
    app.add_handler(MessageHandler(filters.TEXT, handle))
    updates = ["message", "callback_query"]
    if public_url := os.getenv("RENDER_EXTERNAL_URL"):
        app.run_webhook(
            listen="0.0.0.0",
            port=int(os.getenv("PORT", "10000")),
            url_path="telegram",
            webhook_url=public_url.rstrip("/") + "/telegram",
            secret_token=os.environ["WEBHOOK_SECRET"],
            allowed_updates=updates,
        )
    else:
        app.run_polling(allowed_updates=updates)
