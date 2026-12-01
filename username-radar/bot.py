import asyncio
import logging
import os
import re
import random
from statistics import median
import sqlite3
import time
from pathlib import Path

import httpx
from bs4 import BeautifulSoup
from telegram import InputMediaPhoto, InlineKeyboardButton as Button, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, NetworkError, Forbidden, TelegramError
from telegram.ext import Application, CallbackQueryHandler, MessageHandler, filters
from telethon import TelegramClient, errors, functions, utils
from telethon.sessions import StringSession

NAME = re.compile(r"[a-z][a-z0-9_]{3,30}[a-z0-9]")
MARKET = "https://fragment.com/"
HOME = "✦  РАДАР ИМЁН\n\nНажми «Долгий поиск», чтобы выбрать обычный или персональный режим."
logging.basicConfig(level=logging.WARNING)
logging.getLogger("telegram").setLevel(logging.CRITICAL)
logging.getLogger("httpx").setLevel(logging.WARNING)


ASSETS = Path(__file__).resolve().parent / "assets"
MENU_PHOTO = ASSETS / "menu.jpg"
FOUND_PHOTO = ASSETS / "found.jpg"


def menu(owner=True):
    if not owner:
        return InlineKeyboardMarkup([[Button("⌕ Долгий поиск", callback_data="deep")],
        [Button("♢ Уведомления о находках", callback_data="alerts")],
            [Button("✦ Английские слова", callback_data="words"), Button("✧ Наборы букв", callback_data="letters")],
            [Button("✧ Аукционы", callback_data="market"), Button("→ Fragment", url=MARKET)]])
    return InlineKeyboardMarkup([
        [Button("⌕ Долгий поиск", callback_data="deep")],
        [Button("♢ Уведомления о находках", callback_data="alerts")],
        [Button("✦ Английские слова", callback_data="words"), Button("✧ Наборы букв", callback_data="letters")],
        [Button("✧ Аукционы", callback_data="market"), Button("☆ Мой список", callback_data="list")],
        [Button("◎ Слежение", callback_data="status"), Button("→ Fragment", url=MARKET)],
    ])


WORDS = "amber aspen atlas azure birch bloom breeze brook cedar cloud comet coral crane crest delta dream drift ember fable fern flint flora frost glade gleam grove haven hazel ivory jade larch lilac lotus lumen lunar maple marsh mist moon night ocean olive onyx orbit pearl prism raven ridge river robin sable satin shade shore solar spark stone storm swift thorn tide trail veil velvet violet vista willow wisp".split()


TRANSLIT = str.maketrans(dict(zip(
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
    "a b v g d e yo zh z i y k l m n o p r s t u f kh ts ch sh shch _ y _ e yu ya".replace("_", "~").split()
)))
STYLES = {
    "bold": ("Брутальный", "iron steel fang grit forge storm", "stal grom volk klyk dym burya"),
    "brand": ("Для бренда", "lab club studio hub house shop", "dom mir marka klub lavka ceh"),
    "trend": ("Трендовый", "wave hype vibe loop drop flux", "vayb top ritm volna hit dvizh"),
    "beauty": ("Красивый", "aura pearl silk rose mist glow", "luna rosa shelk svet zarya iskra"),
    "space": ("Космический", "nova orbit astro lunar star comet", "kosmo orbita luna zvezda kometa mars"),
    "retro": ("Ретро", "pixel tape disco vinyl mono neon", "piksel lenta disk kino retro neon"),
}
LANGUAGES = {"ru": "Русский латиницей", "en": "Английский"}
TOPICS = {"ночной": "night", "город": "city", "космос": "space", "музыка": "music",
          "лес": "forest", "море": "sea", "игры": "games", "гонки": "racing", "кот": "cat"}


async def topic_roots(text, language):
    if language == "ru":
        normalized = text.lower().translate(TRANSLIT).replace("~", "")
    else:
        words = re.findall("[а-яё]+", text.lower())
        if all(word in TOPICS for word in words) and re.fullmatch(r"[а-яёА-ЯЁ ,.-]+", text):
            normalized = " ".join(TOPICS[word] for word in words)
        else:
            async with httpx.AsyncClient(timeout=8) as http:
                result = await http.get("https://api.mymemory.translated.net/get",
                                        params={"q": text, "langpair": "ru|en"})
                result.raise_for_status()
                payload = result.json()
                if str(payload.get("responseStatus")) != "200" or payload.get("quotaFinished"):
                    raise ValueError("Translation unavailable")
                normalized = payload["responseData"]["translatedText"].lower()
                if re.search("[а-яё]", normalized):
                    raise ValueError("Incomplete translation")
    words = re.findall("[a-z]+", normalized)
    return list(dict.fromkeys(w[:20] for w in words if w not in {"the", "a", "of", "and", "i", "v", "na"}))[:6]


def personal_names(profile):
    roots, language, style = profile
    accents = STYLES[style][1 if language == "en" else 2].split()
    bases = list(roots)
    if len(roots) > 1:
        bases.insert(0, "".join(roots[:3])[:24])
    variants = {name for root in bases for accent in accents
                for name in (root + accent, accent + root, root + "_" + accent, accent + "_" + root)
                if NAME.fullmatch(name)}
    options = sorted(variants)
    random.shuffle(options)
    return options


def personal_keyboard(settings):
    rows = [[Button(("✓ " if settings.get("lang") == key else "") + label,
                    callback_data="lang_" + key) for key, label in LANGUAGES.items()]]
    rows.append([Button("✎ Выбрать тему", callback_data="choose_topic")])
    styles = [Button(("✓ " if settings.get("style") == key else "") + values[0],
                     callback_data="style_" + key) for key, values in STYLES.items()]
    rows.extend(styles[i:i+2] for i in range(0, len(styles), 2))
    if all(settings.get(key) for key in ("lang", "text", "style")):
        rows.append([Button("⌕ Начать поиск", callback_data="run_personal")])
    rows.append([Button("← К режимам", callback_data="deep")])
    return InlineKeyboardMarkup(rows)


def candidate(mode, words):
    if mode == "letters":
        return "".join(random.choice("bcdfghjklmnprstvwz" if i % 2 == 0 else "aeiou")
                       for i in range(random.choice((5, 6, 7))))
    first = random.choice(words)
    if len(first) >= 5 and random.random() < 0.25:
        return first
    return first + random.choice(WORDS)


async def word_pool(app, http):
    if time.time() < app.bot_data.get("words_until", 0):
        return app.bot_data["words"]
    pool = WORDS.copy()
    try:
        response = await http.get("https://api.datamuse.com/words",
                                  params={"ml": random.choice(["forest", "light", "ocean", "night"]), "max": 100})
        response.raise_for_status()
        pool.extend(item["word"] for item in response.json()
                    if isinstance(item, dict) and re.fullmatch("[a-z]{3,8}", str(item.get("word", ""))))
    except (httpx.HTTPError, ValueError, TypeError):
        pass
    app.bot_data.update(words=pool, words_until=time.time() + 3600)
    return pool


CANDIDATE = "Telegram подтвердил доступность для профиля при проверке"
UNKNOWN = "проверка не удалась"


def bot_variants(name):
    name = name.lower()
    stem = name.removesuffix("bot").rstrip("_") if name.endswith("bot") else name
    return [variant for variant in (stem + "bot", stem + "_bot")
            if variant != name and NAME.fullmatch(variant)]


PUBLIC = "Публичный профиль и лот не найдены. Регистрация не подтверждена."


def fragment_hint(html, name):
    soup = BeautifulSoup(html, "html.parser")
    statuses = []
    for row in soup.select("tr"):
        link = row.select_one('a[href="/username/' + name + '"]')
        labels = row.select(".tm-value, .table-cell-value")
        exact = any(label.get_text(strip=True).lower() in (name, "@" + name) for label in labels)
        if not link and not exact:
            continue
        statuses.extend((node.get_text(strip=True).lower(), node.get("class", []))
                        for node in row.select('[class*="tm-status-"]') if node.get_text(strip=True))
    if statuses and all(value == "unavailable" and "tm-status-unavail" in classes
                        for value, classes in statuses):
        return PUBLIC
    return "имя на Fragment" if statuses else UNKNOWN


async def public_search(http, name):
    try:
        for handle in [name, *bot_variants(name)]:
            page = await http.get("https://t.me/" + handle, headers={"Accept-Language": "en"})
            page.raise_for_status()
            soup = BeautifulSoup(page.text, "html.parser")
            if soup.select_one(".tgme_page_title"):
                return "есть публичный профиль"
            desc = soup.select_one(".tgme_page_description")
            if not desc or not re.search(r"you can contact\s+@" + re.escape(handle) + r"\b",
                                         desc.get_text(" ", strip=True), re.I):
                return UNKNOWN
        page = await http.get(MARKET, params={"query": name})
        page.raise_for_status()
        return fragment_hint(page.text, name)
    except httpx.HTTPError:
        return UNKNOWN


async def availability(app, name, http=None, requester=None):
    client = app.bot_data.get("client")
    if not client:
        if http is not None:
            return await public_search(http, name)
        async with httpx.AsyncClient(timeout=5) as public_http:
            return await public_search(public_http, name)
    if time.monotonic() < app.bot_data.get("retry_after", 0):
        return UNKNOWN
    try:
        for variant in bot_variants(name):
            try:
                resolved = await client(functions.contacts.ResolveUsernameRequest(variant))
            except errors.UsernameNotOccupiedError:
                continue
            if any(getattr(user, "bot", False) and user.id == getattr(resolved.peer, "user_id", None)
                   for user in resolved.users):
                return "существует бот @" + variant
        available = await client(functions.account.CheckUsernameRequest(name))
        if available is not True:
            return "занято"
        if 5 <= len(name) <= 7 and (name in WORDS or name in app.bot_data.get("words", ())):
            await notify_find(app, name, requester)
        return CANDIDATE
    except (errors.UsernameOccupiedError, errors.UsernameInvalidError, errors.UsernamePurchaseAvailableError):
        return "недоступно для регистрации"
    except errors.FloodWaitError as exc:
        app.bot_data["retry_after"] = time.monotonic() + exc.seconds + 1
    except (errors.RPCError, OSError, asyncio.TimeoutError):
        pass
    return UNKNOWN


async def notify_find(app, name, requester):
    conn = db(app)
    recipients = {row[0] for row in conn.execute("select chat from alert_subscribers")}
    if requester is not None:
        recipients.add(requester)
    for chat in recipients:
        # Reserve before awaiting so concurrent checks cannot deliver twice.
        if not conn.execute("insert or ignore into alert_sent values (?,?,?)", (chat, name, time.time())).rowcount:
            continue
        try:
            await app.bot.send_photo(chat, FOUND_PHOTO, caption=f"♢ @{name} · короткое английское слово\n{await valuation(app, name)}\nTelegram подтвердил доступность для профиля. Имя пока не закреплено.")
        except Forbidden:
            conn.execute("delete from alert_subscribers where chat=?", (chat,))
        except TelegramError as exc:
            conn.execute("delete from alert_sent where chat=? and name=?", (chat, name))
            logging.warning("Find notification failed (%s)", type(exc).__name__)


async def monitor_finds(app):
    names = []
    while True:
        conn = db(app)
        conn.execute("delete from alert_sent where sent < ?", (time.time() - 86400,))
        if conn.execute("select 1 from alert_subscribers limit 1").fetchone():
            if not names:
                names = [w for w in WORDS if 5 <= len(w) <= 7]
                random.shuffle(names)
            await availability(app, names.pop())
        await asyncio.sleep(max(60, app.bot_data.get("retry_after", 0) - time.monotonic()))


DEEP_BATCH = 24


def result_keyboard():
    return InlineKeyboardMarkup([[Button("✧ Ещё варианты", callback_data="more")],
                                 [Button("Идеи для ручной проверки", callback_data="ideas")],
                                 [Button("✎ Выбрать тему", callback_data="choose_topic")],
                                 [Button("← В меню", callback_data="home")]])


async def valuation(app, name):
    dictionary = set(WORDS) | set(app.bot_data.get("words", ()))
    def features(handle):
        return (handle in dictionary, handle.isalpha(), "_" in handle)

    score = 100 + max(0, 500 - 50 * (len(name) - 5))
    score += 300 * (name in dictionary) + 100 * name.isalpha()
    if time.monotonic() >= app.bot_data.get("sales_until", 0):
        sales = []
        try:
            async with httpx.AsyncClient(timeout=4) as http:
                response = await http.get(MARKET, params={"filter": "sold"})
                response.raise_for_status()
                sales = parse_market(response.text, sold_only=True)
        except httpx.HTTPError:
            pass
        app.bot_data.update(sales=sales, sales_until=time.monotonic() + (600 if sales else 60))
    prices = [price for other, price in app.bot_data["sales"] if other != name and price > 0
              and len(other) == len(name) and features(name) == features(other)]
    price_line = (f"≈ {median(prices):,.2f} GRAM · медиана {len(prices)} продаж"
                  if len(prices) >= 3 else "GRAM · мало данных о продажах")
    return f"Эло {min(1000, score)}/1000 · {price_line}"


async def next_result(app, draft):
    while draft["candidates"]:
        name = draft["candidates"].pop(0)
        hint = await availability(app, name)
        if hint in (PUBLIC, CANDIDATE):
            break
    else:
        return None
    return f"✦ Кандидат  ·  @{name}\n{await valuation(app, name)}\n\n{hint}"


async def deep_names(app, http, profile, finder="rare"):
    if finder == "classic" and not profile:
        words = await word_pool(app, http)
        options = {}
        for index in range(DEEP_BATCH * 2):
            kind = "words" if index % 2 == 0 else "letters"
            options[candidate(kind, words)] = None
        return list(options)
    if profile and profile[1] == "ru":
        return personal_names(profile)
    if profile:
        roots, _, style = profile
        accents = STYLES[style][1].split()
        words = list(roots)
        try:
            result = await http.get("https://api.datamuse.com/words",
                                    params={"ml": " ".join(roots), "topics": ",".join(accents), "max": 100})
            result.raise_for_status()
            words.extend(item["word"] for item in result.json()
                         if isinstance(item, dict) and isinstance(item.get("word"), str))
        except (httpx.HTTPError, ValueError, TypeError):
            pass
    else:
        words = await word_pool(app, http)
    options = list(dict.fromkeys(word for word in words if re.fullmatch("[a-z]{5,32}", word)))
    random.shuffle(options)
    return options


async def deep_search(app, status, draft, profile=None, finder="rare"):
    checked = 0
    matches = []
    unavailable = 0
    try:
        async with httpx.AsyncClient(timeout=5) as http:
            options = await deep_names(app, http, profile, finder)
            seen = draft.setdefault("recent_names", {})
            options.sort(key=lambda name: name in seen)
            batch = options[:DEEP_BATCH]
            total = len(batch)
            if not batch:
                draft["candidates"] = []
                await status.edit_text("По этой теме не нашлось слов подходящей длины. Попробуй другую тему.",
                                       reply_markup=result_keyboard())
                return
            for name in batch:
                seen[name] = None
                if len(seen) > 512:
                    del seen[next(iter(seen))]
                hint = await availability(app, name, http, requester=status.chat_id)
                checked += 1
                if hint in (PUBLIC, CANDIDATE):
                    matches.append(name)
                elif hint == "проверка не удалась":
                    unavailable += 1
                if checked in (8, 16):
                    await status.edit_text(f"⌕ Ищу имена… Проверено {checked} из {total}.")
                if checked < total:
                    await asyncio.sleep(2)
        draft["candidates"] = sorted(matches, key=len)
        if matches:
            message = await next_result(app, draft)
        elif unavailable == checked:
            message = "Telegram не подтвердил доступность имён. Попробуй ещё раз позже."
        else:
            message = f"Проверено {checked}. Подходящих кандидатов в подборке не найдено."
            if unavailable:
                message += f" Без результата проверки: {unavailable}."
        if matches and message:
            await status.edit_media(InputMediaPhoto(FOUND_PHOTO.read_bytes(), filename=FOUND_PHOTO.name, caption=message), reply_markup=result_keyboard())
        else:
            await status.edit_text(message or "После повторной проверки кандидатов не осталось.", reply_markup=result_keyboard())
    except Exception as exc:
        logging.warning("Long search failed (%s)", type(exc).__name__)
        await status.edit_text("Поиск прервался. Нажми кнопку, чтобы повторить.", reply_markup=result_keyboard())


async def discover(app, mode, requester=None):
    async with httpx.AsyncClient(timeout=5) as http:
        words = await word_pool(app, http) if mode == "words" else WORDS
        names = []
        while len(names) < 6:
            kind = ("words" if len(names) % 2 == 0 else "letters") if mode == "mixed" else mode
            name = candidate(kind, words)
            if name not in names:
                names.append(name)
        hints = await asyncio.gather(*(availability(app, name, http) for name in names)) if not app.bot_data.get("client") else [await availability(app, name) for name in names]
    rows = [(n, h) for n, h in zip(names, hints) if h in (PUBLIC, CANDIDATE)]
    lines = ["✦  ПОДБОР ИМЁН", ""]
    for name, hint in rows:
        lines.append(f"@{name} · {await valuation(app, name)}")
    if rows:
        lines.append(rows[0][1])
    if not rows:
        lines.append("Подтверждённых кандидатов нет: имя занято, есть на Fragment или проверка недоступна.")
    lines.extend(["", "Окончательную доступность для регистрации проверяет Telegram.",
                  "Отправь @имя, чтобы добавить его в список."])
    return "\n".join(lines), menu(), bool(rows)


def parse_market(html, sold_only=False):
    soup = BeautifulSoup(html, "html.parser")
    lots = {}
    for row in soup.select("tr"):
        link = row.select_one('a[href^="/username/"]')
        if sold_only and not any(node.get_text(strip=True).lower() == "sold"
                                 for node in row.select('[class*="tm-status-"]')):
            continue
        price = row.select_one(".tm-value.icon-ton, .tm-value.icon-gram, .icon-gram, .icon-ton")
        if not link or not price:
            continue
        name = link["href"].split("/")[-1]
        value = price.get_text(strip=True).replace(",", "").replace(" ", "").replace("\xa0", "")
        if re.fullmatch(r"[a-zA-Z0-9_]{1,32}", name) and re.fullmatch(r"\d+(?:\.\d+)?", value):
            lots[name] = float(value)
    return sorted(lots.items(), key=lambda item: -item[1])


async def market():
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            page = await client.get(MARKET, params={"filter": "auction", "sort": "price_desc"})
            page.raise_for_status()
        lots = parse_market(page.text)[:8]
    except httpx.HTTPError:
        lots = []
    if not lots:
        return "◇ Fragment сейчас не вернул список лотов. Открой площадку кнопкой ниже.", menu()
    lines = ["✦  АУКЦИОНЫ", "Имена с верхней части списка по цене", ""]
    buttons = []
    for name, price in lots:
        lines.append(f"◇ @{name}  ·  {price:,.9f}".rstrip("0").rstrip(".") + " GRAM")
        buttons.append([Button(f"↗ @{name}", url=MARKET + "username/" + name)])
    return "\n".join(lines), InlineKeyboardMarkup(buttons + [[Button("← В меню", callback_data="home")]])


def db(app):
    return app.bot_data["db"]


async def handle(update: Update, context):
    app = context.application
    chat = update.effective_chat
    if not chat or chat.type != "private":
        return
    query = update.callback_query
    if query:
        try:
            await query.answer()
        except BadRequest as exc:
            if not any(reason in str(exc).lower() for reason in ("query is too old", "query id is invalid", "query_id_invalid")):
                raise
            logging.info("Expired button acknowledgement; continuing action")
        except NetworkError:
            logging.warning("Button acknowledgement unavailable; continuing action")
    action = query.data if query else (update.effective_message.text or "").strip()
    owner = update.effective_user.id == app.bot_data["owner"]
    if not owner and (action in ("arm", "off", "status", "/pause", "/resume", "list", "/list")
                      or action.startswith(("/watch ", "/remove ", "@"))):
        await update.effective_message.reply_text("Этот раздел управляет каналом владельца. Для поиска нажми «Долгий поиск».",
                                                reply_markup=menu(False))
        return
    conn = db(app)
    if action in ("alerts", "alerts_on", "alerts_off"):
        if action == "alerts_on":
            conn.execute("insert or ignore into alert_subscribers values (?)", (chat.id,))
        elif action == "alerts_off":
            conn.execute("delete from alert_subscribers where chat=?", (chat.id,))
        enabled = conn.execute("select 1 from alert_subscribers where chat=?", (chat.id,)).fetchone()
        message = "♢ Уведомления " + ("включены." if enabled else "выключены.")
        message += "\nСледим за английскими словами из 5–7 букв. Сигнал приходит при подтверждении доступности Telegram."
        if not app.bot_data.get("client"):
            message += "\nСейчас доступна только публичная проверка. Подтверждённых сигналов пока не будет."
        await update.effective_message.reply_text(message, reply_markup=InlineKeyboardMarkup([
            [Button("Выключить" if enabled else "Включить", callback_data="alerts_off" if enabled else "alerts_on")],
            [Button("← В меню", callback_data="home")]]))
        return
    keyboard = menu()
    photo = None
    draft = context.user_data
    settings = draft.setdefault("preferences", {})
    if draft.pop("await_topic", False) and not query and not action.startswith(("/", "@")):
        if not re.search("[а-яё]", action.lower()) or len(action) > 120:
            draft["await_topic"] = True
            await update.effective_message.reply_text("Напиши тему по-русски, до 120 символов.")
            return
        settings["text"] = action
        action = "personal"
    if action in ("deep", "/deep"):
        await update.effective_message.reply_text("⌕ Долгий поиск · выбери режим", reply_markup=InlineKeyboardMarkup([
            [Button("Обычный поиск", callback_data="normal"), Button("Персональный поиск", callback_data="personal")],
            [Button("← В меню", callback_data="home")]]))
        return
    if action == "choose_topic":
        draft["await_topic"] = True
        await update.effective_message.reply_text("Напиши тему ника по-русски. Например: ночной город.",
            reply_markup=InlineKeyboardMarkup([[Button("← К настройкам", callback_data="personal")]]))
        return
    if action.startswith("lang_") and action[5:] in LANGUAGES:
        settings["lang"] = action[5:]
        action = "personal"
    if action.startswith("style_") and action[6:] in STYLES:
        settings["style"] = action[6:]
        action = "personal"
    if action == "run_personal" and not all(settings.get(k) for k in ("lang", "style", "text")):
        action = "personal"
    if action in ("personal", "/personal", "topic_lang"):
        label = "✦ Персональный поиск\nВыбери язык ника, тему и стиль."
        if settings.get("text"):
            label += "\nТема · " + settings["text"]
        if settings.get("lang") == "en":
            label += "\nДля перевода произвольной темы используется MyMemory."
        await update.effective_message.reply_text(label, reply_markup=personal_keyboard(settings))
        return
    if action in ("normal", "/normal"):
        await update.effective_message.reply_text(
            "Выбери искателя. Обычный чередует сочетания букв и английские слова. Редкий проверяет ники из одного английского слова.",
            reply_markup=InlineKeyboardMarkup([
                [Button("⌕ Обычный ищик", callback_data="classic"), Button("♢ Редкий ищик", callback_data="rare")],
                [Button("← К режимам", callback_data="deep")]]))
        return
    if action in ("classic", "rare", "run_personal", "words", "/words", "letters", "/letters", "/find"):
        draft["ideas_mode"] = action
    if action == "ideas":
        mode = draft.get("ideas_mode", "normal")
        profile = None
        if mode == "run_personal" and all(settings.get(k) for k in ("lang", "style", "text")):
            try:
                roots = await topic_roots(settings["text"], settings["lang"])
            except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
                roots = []
            if not roots:
                await update.effective_message.reply_text("Не удалось подготовить тему.", reply_markup=personal_keyboard(settings))
                return
            profile = (roots, settings["lang"], settings["style"])
        async with httpx.AsyncClient(timeout=5) as http:
            ideas = ([candidate("letters", WORDS) for _ in range(5)] if mode in ("letters", "/letters")
                     else (await deep_names(app, http, profile, mode))[:5])
        await update.effective_message.reply_text("Идеи · доступность не проверена\n\n" + "\n".join(ideas)
            + "\n\nПроверь имя в Telegram в настройках профиля.", reply_markup=menu(owner))
        return
    if action in ("classic", "rare", "more", "run_personal"):
        task = draft.get("deep_task")
        if task and not task.done():
            await update.effective_message.reply_text("⌕ Поиск уже идёт. Результат появится в сообщении со счётчиком.")
        elif action == "more" and draft.get("candidates"):
            message = await next_result(app, draft)
            if message:
                await update.effective_message.reply_photo(FOUND_PHOTO, caption=message, reply_markup=result_keyboard())
            else:
                await update.effective_message.reply_text("После повторной проверки кандидатов не осталось.", reply_markup=result_keyboard())
        else:
            if action == "run_personal":
                try:
                    roots = await topic_roots(settings["text"], settings["lang"])
                except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
                    roots = []
                if not roots:
                    await update.effective_message.reply_text("Не удалось подготовить тему. Измени её или повтори поиск.",
                                                             reply_markup=personal_keyboard(settings))
                    return
                profile = (roots, settings["lang"], settings["style"])
            else:
                profile = draft.get("last_profile") if action == "more" else None
            finder = draft.get("last_finder", "rare") if action == "more" else action
            draft["last_finder"] = finder
            draft["last_profile"] = profile
            draft["candidates"] = []
            detail = f" · {' '.join(profile[0])} · {STYLES[profile[2]][0]}" if profile else ""
            status = await update.effective_message.reply_text(f"⌕ Ищу имена{detail}…")
            draft["deep_task"] = app.create_task(deep_search(app, status, draft, profile, finder), update=update)
        return
    if action in ("words", "/words", "letters", "/letters", "/find"):
        message, keyboard, found = await discover(app, "letters" if "letters" in action else "words", requester=chat.id)
        photo = FOUND_PHOTO if found else None
    elif action in ("/pause", "/resume"):
        conn.execute("update discovery set enabled=?", (int(action == "/resume"),))
        message = "Автоподбор включён." if action == "/resume" else "Автоподбор приостановлен."
    elif action in ("market", "/market"):
        message, keyboard = await market()
    elif action in ("list", "/list"):
        names = conn.execute("select name,state from watch order by name").fetchall()
        message = "☆  МОЙ СПИСОК\n\n" + ("\n".join(f"@{n}  ·  {s}" for n,s in names) or "Пока пусто. Отправь @имя.")
        if names:
            message += "\n\nУбрать имя — /remove имя"
    elif action in ("status", "arm", "off"):
        if action == "off":
            conn.execute("update settings set armed=0")
        elif action == "arm" and app.bot_data.get("channel"):
            conn.execute("update settings set armed=1")
        armed = conn.execute("select armed from settings").fetchone()[0]
        ready = bool(app.bot_data.get("channel"))
        message = "◎  СЛЕЖЕНИЕ\n\n" + ("Проверка списка включена." if ready else "Для проверки имён подключи аккаунт и канал в настройках запуска.")
        if ready:
            message += "\nЗахват " + ("включён." if armed else "выключен.") + "\nПроверяю список и новые сочетания автоматически. При включённом захвате первое свободное имя назначу каналу."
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
        photo = MENU_PHOTO
    if not owner and keyboard == menu():
        keyboard = menu(False)
    if photo:
        try:
            await update.effective_message.reply_photo(photo, caption=message, reply_markup=keyboard)
        except (BadRequest, NetworkError, OSError) as exc:
            logging.warning("Photo reply failed (%s); sending text", type(exc).__name__)
            await update.effective_message.reply_text(message, reply_markup=keyboard)
        if message == HOME:
            logging.warning("Home menu accepted by Telegram")
    else:
        await update.effective_message.reply_text(message, reply_markup=keyboard)


async def public_scan(app):
    while True:
        conn = db(app)
        if conn.execute("select enabled from discovery").fetchone()[0] and app.bot_data["owner"]:
            try:
                async with httpx.AsyncClient(timeout=6) as http:
                    mode = random.choice(("words", "letters"))
                    words = await word_pool(app, http) if mode == "words" else WORDS
                    for _ in range(3):
                        name = candidate(mode, words)
                        if await availability(app, name) == CANDIDATE:
                            await app.bot.send_photo(app.bot_data["owner"], FOUND_PHOTO,
                                caption=f"✦ Новый кандидат  ·  @{name}\n{await valuation(app, name)}\nTelegram подтвердил доступность для профиля в момент проверки. Имя не забронировано.\n\n/pause — приостановить, /resume — продолжить.",
                                reply_markup=menu())
                            break
            except Exception as exc:
                logging.warning("Discovery failed (%s)", type(exc).__name__)
        await asyncio.sleep(1800)


async def scan(app):
    client = app.bot_data["client"]
    channel = app.bot_data["channel"]
    conn = db(app)
    auto_turn = False
    while True:
        delay = 30
        row = conn.execute("select name,state from watch where state != 'получено' order by checked,name limit 1").fetchone()
        auto_turn = not auto_turn
        generated = (auto_turn or not row) and bool(conn.execute("select enabled from discovery").fetchone()[0])
        if generated:
            mode = random.choice(("words", "letters"))
            row = (candidate(mode, app.bot_data.get("words", WORDS)), "")
        if row:
            name, old = row
            conn.execute("update watch set checked=? where name=?", (time.time(), name))
            try:
                try:
                    free = await client(functions.channels.CheckUsernameRequest(channel, name))
                    state = "свободно для канала" if free else "занято"
                    if free:
                        for variant in bot_variants(name):
                            try:
                                resolved = await client(functions.contacts.ResolveUsernameRequest(variant))
                            except errors.UsernameNotOccupiedError:
                                continue
                            if any(getattr(user, "bot", False) and user.id == getattr(resolved.peer, "user_id", None)
                                   for user in resolved.users):
                                state = "существует бот @" + variant
                                free = False
                                break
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
                if generated and state in ("свободно для канала", "получено"):
                    conn.execute("insert or ignore into watch(name,state,checked) values (?,?,?)", (name, state, time.time()))
                if state != old and (not generated or state in ("свободно для канала", "получено", "у канала уже есть имя")):
                    conn.execute("update watch set state=? where name=?", (state, name))
                    caption = f"✦ @{name}  ·  {state}"
                    if state in ("свободно для канала", "получено"):
                        await app.bot.send_photo(app.bot_data["owner"], FOUND_PHOTO, caption=caption + "\n" + await valuation(app, name), reply_markup=menu())
                    else:
                        await app.bot.send_message(app.bot_data["owner"], caption, reply_markup=menu())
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
        create table if not exists alert_subscribers(chat integer primary key);
        create table if not exists alert_sent(chat integer,name text,sent real,primary key(chat,name));
        create table if not exists watch(name text primary key,state text default 'в очереди', checked real default 0);
        create table if not exists owner(slot integer primary key, user_id integer);
        create table if not exists discovery(enabled integer);
        insert into discovery select 1 where not exists(select 1 from discovery);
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
        app.bot_data["client"] = client
        app.bot_data["monitor"] = asyncio.create_task(monitor_finds(app))
        if not os.getenv("CHANNEL_ID"):
            app.bot_data["task"] = asyncio.create_task(public_scan(app))
            return
        target = int(os.environ["CHANNEL_ID"])
        async for dialog in client.iter_dialogs():
            if dialog.is_channel and utils.get_peer_id(dialog.entity) == target:
                app.bot_data.update(client=client, channel=dialog.input_entity)
                break
        else:
            raise RuntimeError("Configured channel missing from dialogs")
        app.bot_data["task"] = asyncio.create_task(scan(app))



async def stop(app):
    if task := app.bot_data.get("monitor"):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    if task := app.bot_data.get("task"):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if app.bot_data.get("client"):
            await app.bot_data["client"].disconnect()
    db(app).close()


async def report_error(update, context):
    logging.error("Telegram update failed (%s)", type(context.error).__name__)


if __name__ == "__main__":
    app = Application.builder().token(os.environ["BOT_TOKEN"]).post_init(start).post_shutdown(stop).build()
    app.add_error_handler(report_error)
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
