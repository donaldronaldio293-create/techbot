import asyncio
import html
import logging
import os
import re
from pathlib import Path
from urllib.parse import quote

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from openai import AsyncOpenAI
from ddgs import DDGS

logging.basicConfig(level=logging.INFO)

# ---- .env ----
env_path = Path(__file__).parent / ".env"
if env_path.exists():
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())

TOKEN = os.getenv("BOT_TOKEN")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")

if not TOKEN or not DEEPSEEK_API_KEY:
    raise RuntimeError("Задай BOT_TOKEN и DEEPSEEK_API_KEY в переменных окружения")

bot = Bot(token=TOKEN)
dp = Dispatcher()

ai_client = AsyncOpenAI(
    api_key=DEEPSEEK_API_KEY,
    base_url="https://api.deepseek.com",
)

TELEGRAM_LIMIT = 4096
search_tasks: dict[int, asyncio.Task] = {}

NO_PREFS_WORDS = {"нет", "не важно", "неважно", "-", "без разницы", "любые", "любой"}
GAMING_WORDS = {"игр", "игров", "фпс", "fps", "гейм", "геймплей", "киберспорт", "шутер", "cs", "dota"}

PROMO_TEXT = (
    "\n\n— — —\n"
    "🤖 <b>Наши другие боты:</b>\n"
    "• <a href=\"https://t.me/FromPinterestSave_bot\">@FromPinterestSave_bot</a> — скачивание с Pinterest\n"
    "• <a href=\"https://t.me/SaveAsTT_bot\">@SaveAsTT_bot</a> — скачивание видео из TikTok\n"
    "• <a href=\"https://t.me/SaveAsVkMusic_bot\">@SaveAsVkMusic_bot</a> — музыка из VK"
)

PROMO_START = (
    "\n\n🤖 <b>Наши другие боты:</b>\n"
    "• <a href=\"https://t.me/FromPinterestSave_bot\">@FromPinterestSave_bot</a>\n"
    "• <a href=\"https://t.me/SaveAsTT_bot\">@SaveAsTT_bot</a>\n"
    "• <a href=\"https://t.me/SaveAsVkMusic_bot\">@SaveAsVkMusic_bot</a>"
)


class SearchStates(StatesGroup):
    choosing_category = State()
    choosing_budget = State()
    choosing_preferences = State()
    choosing_store = State()


def get_stores_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="DNS", callback_data="store_dns"),
            InlineKeyboardButton(text="Ozon", callback_data="store_ozon")
        ],
        [
            InlineKeyboardButton(text="Яндекс Маркет", callback_data="store_ym"),
            InlineKeyboardButton(text="Неважно (везде)", callback_data="store_any")
        ]
    ])


def split_text(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    if len(text) <= limit:
        return [text]
    parts, current = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            parts.append(current)
            current = line
        else:
            current = candidate
    if current:
        parts.append(current)
    return parts


def clean_preferences(prefs: str) -> str:
    p = (prefs or "").strip()
    if p.lower() in NO_PREFS_WORDS:
        return ""
    return p


def is_gaming_request(category: str, preferences: str) -> bool:
    text = f"{category} {preferences}".lower()
    return any(w in text for w in GAMING_WORDS)


def normalize_preferences(category: str, preferences: str) -> str:
    p = (preferences or "").lower()
    cat = category.lower()
    parts = []

    if "наушник" in cat:
        if any(w in p for w in ["кейс", "кейсе", "футляр", "зарядк", "tws"]):
            parts.append("TWS наушники вкладыши с зарядным кейсом")
        elif "беспроводн" in p:
            parts.append("беспроводные наушники")

    if "видеокарт" in cat or "gpu" in cat:
        if "nvidia" in p or "нвидиа" in p:
            parts.append("GeForce RTX")
        elif "amd" in p or "радеон" in p or "radeon" in p:
            parts.append("Radeon RX")
        if "игров" in p or "фпс" in p or "fps" in p:
            parts.append("игровая")

    if "смартфон" in cat or "телефон" in cat:
        if "samsung" in p or "самсунг" in p:
            parts.append("Samsung")
        if "iphone" in p or "айфон" in p:
            parts.append("iPhone")

    if "ноутбук" in cat or "пк" in cat or "комп" in cat:
        if "игров" in p or "фпс" in p or "fps" in p:
            parts.append("игровой")

    if "телевизор" in cat or "тв" in cat:
        if "samsung" in p or "самсунг" in p:
            parts.append("Samsung")
        if "lg" in p:
            parts.append("LG")

    if not parts:
        stop = {"хороший", "хорошая", "хорошее", "для", "и", "с", "на", "в", "до", "рублей", "руб"}
        words = [w.strip(",.!?") for w in (preferences or "").split() if w.lower() not in stop]
        return " ".join(words[:3])

    return " ".join(parts)


def parse_price(price_str: str | None) -> int | None:
    if not price_str:
        return None
    digits = re.sub(r"[^\d]", "", price_str)
    return int(digits) if digits else None


def min_allowed_price(budget: int) -> int:
    return int(budget * 0.5) if budget >= 3000 else 0


def extract_price_from_chunk(chunk: str) -> str | None:
    m = re.search(r'(\d[\d\s\u00a0]{2,})\s*₽', chunk)
    if m:
        return m.group(1).replace("\u00a0", "").replace(" ", "") + " ₽"
    m = re.search(r'"price"\s*:\s*"?(\d{3,})"?', chunk, re.IGNORECASE)
    if m:
        return m.group(1) + " ₽"
    m = re.search(r'data-price\s*=\s*["\']?(\d{3,})', chunk, re.IGNORECASE)
    if m:
        return m.group(1) + " ₽"
    return None


async def fetch_product_price_and_stock(url: str) -> tuple[str | None, bool]:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Accept-Language": "ru-RU,ru;q=0.9",
    }
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            r = await client.get(url, headers=headers)
        if r.status_code != 200:
            return None, False
        text = r.text
        low = text.lower()

        in_stock = not ("нет в наличии" in low or "товар недоступен" in low
                        or "сообщить о поступлении" in low)

        m = re.search(r'itemprop=["\']price["\'][^>]*content=["\'](\d+)["\']', text)
        if not m:
            m = re.search(r'content=["\'](\d+)["\'][^>]*itemprop=["\']price["\']', text)
        if m:
            return m.group(1) + " ₽", in_stock

        m = re.search(r'"price"\s*:\s*"?(\d{3,})"?', text, re.IGNORECASE)
        if m:
            return m.group(1) + " ₽", in_stock

        m = re.search(r'data-price\s*=\s*["\']?(\d{3,})', text, re.IGNORECASE)
        if m:
            return m.group(1) + " ₽", in_stock

        m = re.search(r'(\d[\d\s\u00a0]{2,})\s*₽', text)
        if m:
            return m.group(1).replace("\u00a0", "").replace(" ", "") + " ₽", in_stock

        return None, in_stock
    except Exception as e:
        logging.warning("fetch_product_price_and_stock ошибка %s: %s", url, e)
        return None, False


async def dns_search_products(query: str, budget: int, max_items: int = 6) -> list[dict]:
    url = f"https://www.dns-shop.ru/search/?q={quote(query)}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Accept-Language": "ru-RU,ru;q=0.9",
    }
    min_price = min_allowed_price(budget)

    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            r = await client.get(url, headers=headers)
        if r.status_code != 200:
            logging.warning("DNS status %s", r.status_code)
            return []

        text = r.text
        candidates = []
        seen = set()
        for m in re.finditer(r'href="(/product/[^"]+)"', text):
            href = "https://www.dns-shop.ru" + m.group(1)
            if href in seen:
                continue
            seen.add(href)
            chunk = text[m.end():m.end() + 1200]
            tm = re.search(r'<span[^>]*class="[^"]*product-card__name[^"]*"[^>]*>([^<]+)</span>', chunk)
            title = tm.group(1).strip() if tm else "Товар DNS"
            if title == "Товар DNS":
                tm2 = re.search(r'<a[^>]+title="([^"]+)"', chunk)
                if tm2:
                    title = tm2.group(1).strip()
            candidates.append({"title": title, "url": href})
            if len(candidates) >= max_items * 2:
                break

        if not candidates:
            logging.info("DNS parser: query=%r no product links", query)
            return []

        tasks = [fetch_product_price_and_stock(c["url"]) for c in candidates]
        results = await asyncio.gather(*tasks)

        items = []
        for c, (price_str, in_stock) in zip(candidates, results):
            if not in_stock:
                continue
            price_val = parse_price(price_str)
            if price_val is None or price_val > budget or price_val < min_price:
                continue
            items.append({"title": c["title"], "url": c["url"], "price": price_str})
            if len(items) >= max_items:
                break

        logging.info("DNS parser: query=%r candidates=%d found=%d", query, len(candidates), len(items))
        return items
    except Exception as e:
        logging.warning("DNS парсинг ошибка: %s", e)
        return []


async def ddg_search_products(category: str, preferences: str, budget: int, site: str, max_items: int = 8) -> list[dict]:
    base = f"{category} {preferences}".strip()
    min_price = min_allowed_price(budget)

    queries = []
    if site:
        queries.append(f"{base} до {budget} рублей купить site:{site}")
        queries.append(f"{base} цена site:{site}")
    else:
        queries.append(f"{base} до {budget} рублей купить dns-shop.ru")
        queries.append(f"{base} до {budget} рублей купить ozon.ru")
        queries.append(f"{base} до {budget} рублей market.yandex.ru")

    seen = set()
    items = []

    def _search(q):
        with DDGS() as ddgs:
            return list(ddgs.text(q, max_results=10))

    for q in queries:
        try:
            results = await asyncio.to_thread(_search, q)
        except Exception as e:
            logging.warning("DDG ошибка (%s): %s", q, e)
            continue
        for r in results:
            href = r.get("href", "")
            if not href or href in seen:
                continue
            seen.add(href)
            low = href.lower()
            if "/product" not in low and "/goods/" not in low and "product--" not in low:
                continue

            title = r.get("title", "")
            body = (r.get("body", "") or "")
            pm = re.search(r'(\d[\d\s\u00a0]{3,})\s*(?:₽|руб)', body)
            if not pm:
                continue
            price_str = pm.group(1).replace("\u00a0", "").replace(" ", "") + " ₽"
            price_val = parse_price(price_str)
            if price_val is None or price_val > budget or price_val < min_price:
                continue

            items.append({"title": title, "url": href, "price": price_str})
            if len(items) >= max_items:
                break
        if len(items) >= max_items:
            break

    logging.info("DDG parser: site=%r found=%d", site, len(items))
    return items


async def web_search_products(category: str, preferences: str, budget: int, store_code: str) -> tuple[str, bool]:
    site = {
        "dns": "dns-shop.ru",
        "ozon": "ozon.ru",
        "ym": "market.yandex.ru",
        "any": "",
    }.get(store_code, "")

    items = []

    if store_code in ("dns", "any"):
        q = f"{category} {preferences}".strip()
        dns_items = await dns_search_products(q, budget)
        if dns_items:
            for it in dns_items:
                items.append(
                    f"- {it['title']}\n  URL: {it['url']}\n  Цена: {it['price']}\n  Наличие: в наличии"
                )

    if not items:
        ddg_items = await ddg_search_products(category, preferences, budget, site)
        for it in ddg_items:
            items.append(
                f"- {it['title']}\n  URL: {it['url']}\n  Цена: {it['price']}\n  Наличие: уточняй по ссылке"
            )

    if not items:
        return "", False

    return "\n".join(items[:10]), True


def ensure_model_links(text: str, store_code: str) -> str:
    store_urls = {
        "dns": "https://www.dns-shop.ru/search/?q={q}",
        "ozon": "https://www.ozon.ru/search/?text={q}",
        "ym": "https://market.yandex.ru/search?text={q}",
        "any": "https://www.dns-shop.ru/search/?q={q}",
    }

    lines = text.split("\n")
    result = []
    i = 0
    while i < len(lines):
        line = lines[i]
        result.append(line)

        m = re.match(r'^\s*<b>\s*\d+\.\s*(.+?)</b>\s*$', line)
        if m:
            title = re.sub(r'<[^>]+>', '', m.group(1)).strip()
            lookahead = "\n".join(lines[i + 1:i + 5]) if i + 1 < len(lines) else ""
            if "href=" not in lookahead and title:
                q_enc = quote(title)
                if store_code == "any":
                    link = (
                        f'<a href="{store_urls["dns"].format(q=q_enc)}">DNS</a> · '
                        f'<a href="{store_urls["ozon"].format(q=q_enc)}">Ozon</a> · '
                        f'<a href="{store_urls["ym"].format(q=q_enc)}">Маркет</a>'
                    )
                else:
                    link = f'<a href="{store_urls[store_code].format(q=q_enc)}">🔍 Найти модель</a>'
                result.append(link)
        i += 1

    return "\n".join(result)


async def search_best_tech(user_data: dict, store_code: str) -> list[str]:
    category = user_data.get("category", "").strip()
    budget = user_data.get("budget", 0)
    preferences = clean_preferences(user_data.get("preferences", ""))

    store_names = {
        "dns": "DNS",
        "ozon": "Ozon",
        "ym": "Яндекс Маркет",
        "any": "любой магазин"
    }
    chosen_store = store_names.get(store_code, "любой магазин")

    search_prefs = normalize_preferences(category, preferences)
    gaming = is_gaming_request(category, preferences)

    search_context, has_items = await web_search_products(category, search_prefs, budget, store_code)

    fps_instruction = ""
    if gaming:
        fps_instruction = (
            "\nFPS-БЛОК (ОБЯЗАТЕЛЬНО, сразу после описания каждой модели):\n"
            "<code>1080p: CS2 ~220 | Cyberpunk 2077 ~55 | GTA V ~100</code>\n"
            "Значения реалистичные. Для RTX 4060: CS2 ~220, Cyberpunk ~55-60, GTA V ~100.\n"
            "Фразы вида «100+ FPS на высоких» ЗАПРЕЩЕНЫ. Пиши только конкретные цифры по играм.\n"
        )

    if not has_items:
        q = f"{category} {search_prefs if search_prefs else ''}".strip()
        q_enc = quote(q)
        min_seg = int(budget * 0.7)

        dns_all = f"https://www.dns-shop.ru/search/?q={q_enc}"
        ozon_all = f"https://www.ozon.ru/search/?text={q_enc}&sorting=price_desc"
        ym_all = f"https://market.yandex.ru/search?text={q_enc}&how=aprice"

        fallback_prompt = f"""
Ты — эксперт по технике. Подбери 3–4 ЛУЧШИЕ модели категории «{category}»
в ценовом сегменте от {min_seg} до {budget} ₽.
Пожелания: {preferences if preferences else "нет"}.
Магазин: {chosen_store}.

ПРАВИЛА:
1. Только реальные конкретные модели, которые реально стоят в сегменте {min_seg}–{budget} ₽ на рынке РФ.
   Не предлагай ультрабюджетные модели намного дешевле {min_seg} ₽
   и не предлагай топовые модели дороже {budget} ₽.
2. НЕ пиши цены — перечисли модели и коротко (1 предложение), почему подходит.
3. НЕ пиши «в наличии».
4. У КАЖДОЙ модели ОБЯЗАТЕЛЬНО должна быть своя ссылка на поиск по её ТОЧНОМУ названию.
   Ссылки формируй так (подставь точное название модели, заменив пробелы на %20):
   DNS: https://www.dns-shop.ru/search/?q=НАЗВАНИЕ%20МОДЕЛИ
   Ozon: https://www.ozon.ru/search/?text=НАЗВАНИЕ%20МОДЕЛИ
   Яндекс Маркет: https://market.yandex.ru/search?text=НАЗВАНИЕ%20МОДЕЛИ
5. Формат (строго HTML):
<b>1. Модель</b>
<i>Одно предложение, почему подходит.</i>
<a href="https://www.dns-shop.ru/search/?q=МОДЕЛЬ">🔍 Найти в DNS</a> · <a href="https://www.ozon.ru/search/?text=МОДЕЛЬ">🔍 Найти в Ozon</a>
{fps_instruction}
6. В конце — одна строка: «Цены и наличие смотри по ссылкам выше».
"""
        try:
            response = await ai_client.chat.completions.create(
                model="deepseek-chat",
                messages=[
                    {"role": "system", "content": f"Ты называешь реальные модели в сегменте {min_seg}–{budget} ₽ и даёшь ссылку на каждую модель. HTML."},
                    {"role": "user", "content": fallback_prompt}
                ],
                temperature=0.3,
                max_tokens=1400,
            )
            models_text = (response.choices[0].message.content or "").strip()
        except Exception as e:
            models_text = f"⚠️ Ошибка при подборе: {html.escape(str(e))}"

        models_text = ensure_model_links(models_text, store_code)

        links = (
            f"\n\n🔗 <b>Посмотреть все варианты с ценами:</b>\n"
            f"• <a href=\"{dns_all}\">DNS — {html.escape(category)} до {budget} ₽</a>\n"
            f"• <a href=\"{ozon_all}\">Ozon — {html.escape(category)} до {budget} ₽</a>\n"
            f"• <a href=\"{ym_all}\">Яндекс Маркет — {html.escape(category)} до {budget} ₽</a>"
        )

        full = (
            f"<b>Точные цены в поиске не нашлись — вот модели под бюджет до {budget} ₽.</b>\n\n"
            f"{models_text}"
            f"{links}"
            f"{PROMO_TEXT}"
        )
        return split_text(full, TELEGRAM_LIMIT)

    prompt = f"""
Ты — эксперт по технике. Выбери 3–4 ЛУЧШИХ товара строго из результатов поиска ниже.

Категория: {category}
Бюджет: до {budget} ₽ (ЖЁСТКИЙ ЛИМИТ)
Пожелания: {preferences if preferences else "нет"}
Магазин: {chosen_store}

Результаты поиска:
{search_context}

ФОРМ-ФАКТОР (КРИТИЧНО):
Если просят «в кейсе» / «TWS» / «вкладыши» — только TWS-наушники с кейсом.

ПРАВИЛА:
1. ЦЕНА: бери ТОЛЬКО из результатов поиска. Если у товара в результатах НЕТ цены —
   НЕ предлагай этот товар вообще.
2. Бюджет до {budget} ₽ — ЖЁСТКИЙ. Если в результатах цена выше {budget} ₽ —
   НЕ предлагай этот товар.
3. Наличие: если в результатах указано «в наличии» — пиши «Наличие: в наличии»;
   если «уточняй по ссылке» — пиши «Наличие: уточняй по ссылке».
4. Ссылка — ТОЛЬКО из результатов (карточка товара /product/...).
5. НЕ выдавай заголовок категории за товар.
6. Формат (строго HTML):
<b>1. Конкретная модель</b>
<blockquote>Цена: <b>38 990 ₽</b> · {chosen_store}</blockquote>
<i>Одно предложение, почему подходит.</i>
<a href="ССЫЛКА">👉 Открыть товар</a>
<i>Наличие: ...</i>
{fps_instruction}
7. Без вступлений. В конце — одна строка итога.
8. Только HTML (<b>, <i>, <a href="...">, <blockquote>, <code>). Никакого Markdown.
"""

    try:
        response = await ai_client.chat.completions.create(
            model="deepseek-chat",
            messages=[
                {"role": "system", "content": f"Ты строго соблюдаешь бюджет до {budget} ₽ и берёшь цены только из результатов. Ничего не выдумываешь. HTML."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.2,
            max_tokens=1800,
        )
        text = (response.choices[0].message.content or "").strip()
        if not text:
            text = "Не удалось получить ответ от модели."
    except Exception as e:
        msg = str(e)
        if "402" in msg or "insufficient" in msg.lower():
            text = "⚠️ Недостаточно средств на балансе DeepSeek."
        elif "401" in msg or "unauthorized" in msg.lower():
            text = "⚠️ Проблема с API-ключом."
        elif "429" in msg or "rate limit" in msg.lower():
            text = "⚠️ Лимит запросов, попробуй позже."
        else:
            logging.exception("Ошибка DeepSeek")
            text = f"⚠️ Ошибка поиска: {html.escape(str(e))}"

    text_with_promo = text + PROMO_TEXT
    return split_text(text_with_promo, TELEGRAM_LIMIT)


async def check_deepseek_status() -> str:
    try:
        resp = await ai_client.chat.completions.create(
            model="deepseek-chat",
            messages=[{"role": "user", "content": "ping"}],
            max_tokens=5,
            temperature=0.0,
        )
        _ = resp.choices[0].message.content
        return "✅ DeepSeek доступен, лимиты в порядке."
    except Exception as e:
        msg = str(e)
        if "401" in msg or "invalid" in msg.lower():
            return "⚠️ Неверный API-ключ DeepSeek (401)."
        if "402" in msg or "insufficient" in msg.lower():
            return "⚠️ Недостаточно средств на балансе DeepSeek (402)."
        if "429" in msg or "rate limit" in msg.lower():
            return "⚠️ Лимит DeepSeek исчерпан (429). Попробуй позже."
        logging.exception("Ошибка проверки DeepSeek")
        return f"⚠️ Ошибка проверки DeepSeek: {html.escape(str(e))}"


@dp.message(CommandStart())
async def cmd_start(message: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔍 Подобрать технику", callback_data="start_search")]
    ])
    await message.answer(
        "Привет! Я бот, который найдёт лучшую технику по бюджету и пожеланиям.\n\n"
        "Нажми кнопку ниже, чтобы начать подбор, или используй /help."
        f"{PROMO_START}",
        reply_markup=kb,
        parse_mode="HTML"
    )


@dp.message(Command("help"))
async def cmd_help(message: Message):
    text = (
        "📋 <b>Что я умею:</b>\n"
        "• Подбирать технику по бюджету и задачам\n"
        "• Учитывать бренд и пожелания\n"
        "• Для игровых — показывать ориентировочный FPS в играх\n"
        "• Строго соблюдать бюджет\n\n"
        "Команды:\n"
        "/search — начать подбор техники\n"
        "/cancel — отменить текущий поиск\n"
        "/check — проверить доступность ИИ"
        f"{PROMO_TEXT}"
    )
    await message.answer(text, parse_mode="HTML")


@dp.message(Command("check"))
async def cmd_check(message: Message):
    await message.answer("🔎 Проверяю доступность DeepSeek...")
    status = await check_deepseek_status()
    await message.answer(status, parse_mode="HTML")


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    user_id = message.from_user.id
    task = search_tasks.pop(user_id, None)
    if task and not task.done():
        task.cancel()
        await state.clear()
        await message.answer("❌ Поиск отменён (запрос прерван).")
        return

    current_state = await state.get_state()
    if current_state is None:
        await message.answer("Сейчас нет активного поиска.")
        return
    await state.clear()
    await message.answer("❌ Поиск отменён. Нажми /search, чтобы начать заново.")


@dp.message(Command("search"))
@dp.callback_query(F.data == "start_search")
async def start_search(event: Message | CallbackQuery, state: FSMContext):
    await state.set_state(SearchStates.choosing_category)
    text = "Какую технику ищем? (Например: <i>ноутбук, смартфон, наушники, видеокарта</i>)"
    if isinstance(event, CallbackQuery):
        await event.message.answer(text, parse_mode="HTML")
        await event.answer()
    else:
        await event.answer(text, parse_mode="HTML")


@dp.message(SearchStates.choosing_category, F.text)
async def process_category(message: Message, state: FSMContext):
    await state.update_data(category=message.text.strip())
    await state.set_state(SearchStates.choosing_budget)
    await message.answer("Какой максимальный бюджет в рублях? (Например: <i>50000</i>)",
                         parse_mode="HTML")


@dp.message(SearchStates.choosing_budget, F.text)
async def process_budget(message: Message, state: FSMContext):
    if not message.text.isdigit() or int(message.text) < 500:
        await message.answer("Введи бюджет числом, не меньше 500 ₽ (например: 45000).")
        return
    await state.update_data(budget=int(message.text))
    await state.set_state(SearchStates.choosing_preferences)
    await message.answer(
        "Есть ли пожелания по бренду или задачам?\n"
        "(Например: <i>«Только Samsung, для игр»</i> или напиши <i>«Нет»</i>)",
        parse_mode="HTML"
    )


@dp.message(SearchStates.choosing_preferences, F.text)
async def process_preferences(message: Message, state: FSMContext):
    await state.update_data(preferences=message.text.strip())
    await state.set_state(SearchStates.choosing_store)
    await message.answer("Какой магазин в приоритете?", reply_markup=get_stores_keyboard())


@dp.callback_query(SearchStates.choosing_store, F.data.startswith("store_"))
async def process_store(callback: CallbackQuery, state: FSMContext):
    store_code = callback.data.split("_")[1]
    store_names = {"dns": "DNS", "ozon": "Ozon", "ym": "Яндекс Маркет", "any": "Любой магазин"}
    chosen_store = store_names.get(store_code, "Любой магазин")

    user_data = await state.get_data()
    await state.clear()

    safe_category = html.escape(str(user_data.get("category", "")))
    safe_prefs = html.escape(str(user_data.get("preferences", "")))
    safe_store = html.escape(chosen_store)

    await callback.message.edit_text(
        f"⏳ Ищу лучшие варианты...\n\n"
        f"<b>Категория:</b> {safe_category}\n"
        f"<b>Бюджет:</b> до {user_data.get('budget', 0)} ₽\n"
        f"<b>Пожелания:</b> {safe_prefs}\n"
        f"<b>Приоритет:</b> {safe_store}",
        parse_mode="HTML"
    )

    user_id = callback.from_user.id
    old_task = search_tasks.pop(user_id, None)
    if old_task and not old_task.done():
        old_task.cancel()

    async def run_search():
        try:
            parts = await search_best_tech(user_data, store_code)
            for part in parts:
                await callback.message.answer(part, parse_mode="HTML")
        except asyncio.CancelledError:
            logging.info("Поиск отменён пользователем %s", user_id)
            raise
        except Exception as e:
            logging.exception("Ошибка run_search")
            try:
                await callback.message.answer(f"⚠️ Ошибка поиска: {html.escape(str(e))}")
            except Exception:
                pass

    task = asyncio.create_task(run_search())
    search_tasks[user_id] = task
    task.add_done_callback(lambda _: search_tasks.pop(user_id, None))
    await callback.answer()


@
