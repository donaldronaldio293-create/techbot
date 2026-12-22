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

# --- Реклама других ботов ---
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


async def dns_search_products(query: str, budget: int, max_items: int = 6) -> list[dict]:
    url = f"https://www.dns-shop.ru/search/?q={quote(query)}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Accept-Language": "ru-RU,ru;q=0.9",
    }
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            r = await client.get(url, headers=headers)
        if r.status_code != 200:
            logging.warning("DNS status %s", r.status_code)
            return []

        text = r.text
        items = []
        for m in re.finditer(r'href="(/product/[^"]+)"', text):
            href = "https://www.dns-shop.ru" + m.group(1)
            if any(i["url"] == href for i in items):
                continue

            chunk = text[m.end():m.end() + 900]
            low_chunk = chunk.lower()

            if ("нет в наличии" in low_chunk or "под заказ" in low_chunk
                    or "out-of-stock" in low_chunk or "сообщить о поступлении" in low_chunk
                    or "товар недоступен" in low_chunk):
                continue

            if "купить" not in low_chunk and "в корзину" not in low_chunk:
                continue

            pm = re.search(r'(\d[\d\s]{2,})\s*₽', chunk)
            price_str = pm.group(1).replace(" ", "") + " ₽" if pm else None
            if not price_str:
                continue

            price_val = parse_price(price_str)
            if price_val is None or price_val > budget:
                continue

            tm = re.search(r'<span[^>]*class="[^"]*product-card__name[^"]*"[^>]*>([^<]+)</span>', chunk)
            title = tm.group(1).strip() if tm else "Товар DNS"

            items.append({"title": title, "url": href, "price": price_str})
            if len(items) >= max_items:
                break
        return items
    except Exception as e:
        logging.warning("DNS парсинг ошибка: %s", e)
        return []


async def web_search_products(category: str, preferences: str, budget: int, store_code: str) -> tuple[str, bool]:
    if store_code in ("dns", "any"):
        q = f"{category} {preferences}".strip()
        dns_items = await dns_search_products(q, budget)
        if dns_items:
            lines = []
            for it in dns_items:
                lines.append(
                    f"- {it['title']}\n"
                    f"  URL: {it['url']}\n"
                    f"  Цена: {it['price']}\n"
                    f"  Наличие: в наличии"
                )
            return "\n".join(lines), True

    if store_code in ("any", "ozon", "ym"):
        return "", False

    if store_code == "dns":
        base = f"{category} {preferences}".strip()
        queries = [f"{base} site:dns-shop.ru купить", f"{base} site:dns-shop.ru цена"]

        seen = set()
        items = []

        def _search(q):
            with DDGS() as ddgs:
                return list(ddgs.text(q, max_results=8))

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
                if "/product" not in low:
                    continue
                title = r.get("title", "")
                body = (r.get("body", "") or "")[:200]

                pm = re.search(r'(\d[\d\s]{3,})\s*(?:₽|руб)', body)
                price_str = pm.group(1).replace(" ", "") + " ₽" if pm else None
                if not price_str:
                    continue
                price_val = parse_price(price_str)
                if price_val is None or price_val > budget:
                    continue

                items.append(
                    f"- {title}\n  URL: {href}\n  Цена: {price_str}\n  Наличие: уточняй по ссылке"
                )

        if items:
            return "\n".join(items[:10]), True

    return "", False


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
        q = f"{category} {search_prefs if search_prefs else ''} до {budget} рублей".strip()
        q_enc = quote(q)
        links = (
            f"<b>В наличии в бюджете до {budget} ₽ сейчас ничего не нашлось.</b>\n"
            f"<i>Запрос: {html.escape(q)}</i>\n\n"
            f"Проверь напрямую:\n"
            f"• <a href=\"https://www.dns-shop.ru/search/?q={q_enc}\">DNS</a>\n"
            f"• <a href=\"https://www.ozon.ru/search/?text={q_enc}\">Ozon</a>\n"
            f"• <a href=\"https://market.yandex.ru/search?text={q_enc}\">Яндекс Маркет</a>"
            f"{PROMO_TEXT}"
        )
        return split_text(links, TELEGRAM_LIMIT)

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
1. ЦЕНА: бери ТОЛЬКО из результатов поиска. Если у товара в результатах нет цены —
   пиши «Цена: уточняется на сайте», НЕ придумывай цифру и НЕ подставляй бюджет.
   Диапазоны «от…до» и «ориентир» ЗАПРЕЩЕНЫ.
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

    task = asyncio.create_task(run_search())
    search_tasks[user_id] = task
    task.add_done_callback(lambda _: search_tasks.pop(user_id, None))
    await callback.answer()


@dp.message(F.text)
async def fallback_message(message: Message, state: FSMContext):
    current = await state.get_state()
    if current is None:
        await message.answer(
            "Похоже, опрос был сброшен (бот перезапускался).\n"
            "Нажми /search, чтобы начать заново."
        )


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
