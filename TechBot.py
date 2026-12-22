import asyncio
import html
import logging
import os
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from openai import AsyncOpenAI
from ddgs import DDGS

logging.basicConfig(level=logging.INFO)

# ---- .env (если файл есть; на хостинге переменные обычно уже заданы) ----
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


def store_site_filter(store_code: str) -> str:
    return {
        "dns": "site:dns-shop.ru",
        "ozon": "site:ozon.ru",
        "ym": "site:market.yandex.ru",
        "any": "",
    }.get(store_code, "")


async def web_search(query: str, max_results: int = 6) -> str:
    def _search():
        with DDGS() as ddgs:
            return list(ddgs.text(query, max_results=max_results))

    try:
        results = await asyncio.to_thread(_search)
    except Exception as e:
        logging.warning("DDG ошибка: %s", e)
        return ""

    if not results:
        return ""

    lines = []
    for r in results:
        title = r.get("title", "")
        href = r.get("href", "")
        body = (r.get("body", "") or "")[:300]
        lines.append(f"- {title}\n  {href}\n  {body}")
    return "\n".join(lines)


async def search_best_tech(user_data: dict, store_code: str) -> list[str]:
    category = user_data.get("category", "").strip()
    budget = user_data.get("budget", 0)
    preferences = clean_preferences(user_data.get("preferences", ""))

    store_names = {
        "dns": "DNS (dns-shop.ru)",
        "ozon": "Ozon (ozon.ru)",
        "ym": "Яндекс Маркет (market.yandex.ru)",
        "any": "любой из магазинов: DNS, Ozon, Яндекс Маркет"
    }
    chosen_store = store_names.get(store_code, "любой магазин")

    site_filter = store_site_filter(store_code)

    # 1) Поиск с учётом магазина
    query_main = " ".join(
        p for p in [category, preferences, f"до {budget} рублей", site_filter] if p
    ).strip()
    search_context = await web_search(query_main, max_results=6)

    # 2) Fallback: если по site: пусто — ищем без фильтра
    if not search_context and site_filter:
        query_fallback = " ".join(
            p for p in [category, preferences, f"до {budget} рублей", "DNS Ozon Яндекс Маркет"] if p
        ).strip()
        search_context = await web_search(query_fallback, max_results=6)

    if not search_context:
        search_context = "Поиск не дал результатов."

    prompt = f"""
Ты — эксперт по подбору потребительской техники. Подбери 3–5 лучших вариантов.

Категория: {category}
Максимальный бюджет: {budget} рублей
Пожелания пользователя: {preferences if preferences else "нет особых пожеланий"}
Приоритетный магазин: {chosen_store}

Результаты актуального поиска в интернете (используй их для цен и ссылок):
{search_context}

Правила:
• Учитывай все пожелания (бренд, задачи, требования).
  Если пожелание противоречит бюджету — предупреди и предложи альтернативу.
• Лимит цены: не дороже {budget} ₽. Превышение до 2000 ₽ допустимо только
  для явно лучшего варианта — пометь «+X ₽ к бюджету».
  Всё дороже {budget + 2000} ₽ не предлагать.
• Бери цены и ссылки ТОЛЬКО из результатов поиска выше. Не выдумывай ссылки.
  Если по магазину нет данных — так и напиши.
• Для каждого варианта: название, обоснование, цена, магазин, ссылка.
• Если в другом магазине та же модель дешевле — вынеси в блок
  «⚠️ Выгоднее в другом месте».
• В конце — итог: какой вариант лучший и почему.
• Формат ответа: строго HTML-теги для Telegram (<b>, <i>, <a href="...">).
  Не используй Markdown (**жирный**, [текст](url)).
• До ~3500 символов, русский язык.
"""

    try:
        response = await ai_client.chat.completions.create(
            model="deepseek-chat",
            messages=[
                {"role": "system", "content": "Ты помощник по подбору техники. Отвечай по-русски, используй HTML-теги."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.4,
            max_tokens=1500,
        )
        text = (response.choices[0].message.content or "").strip()
        if not text:
            text = "Не удалось получить ответ от модели."

    except Exception as e:
        msg = str(e)
        if "429" in msg or "rate limit" in msg.lower() or "quota" in msg.lower():
            logging.warning("Лимит DeepSeek: %s", msg)
            text = "⚠️ Лимит запросов к ИИ временно исчерпан. Попробуй позже."
        elif "401" in msg or "invalid" in msg.lower() or "unauthorized" in msg.lower():
            logging.error("Ключ DeepSeek: %s", msg)
            text = "⚠️ Проблема с API-ключом. Проверь DEEPSEEK_API_KEY."
        elif "402" in msg or "insufficient" in msg.lower():
            logging.error("Баланс DeepSeek: %s", msg)
            text = "⚠️ Недостаточно средств на балансе DeepSeek."
        else:
            logging.exception("Ошибка DeepSeek")
            text = f"⚠️ Произошла ошибка при поиске: {html.escape(str(e))}"

    return split_text(text, TELEGRAM_LIMIT)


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
        "Нажми кнопку ниже, чтобы начать подбор, или используй /help.",
        reply_markup=kb
    )


@dp.message(Command("help"))
async def cmd_help(message: Message):
    text = (
        "📋 <b>Что я умею:</b>\n"
        "• Подбирать технику по бюджету и задачам\n"
        "• Учитывать бренд и пожелания\n"
        "• Искать актуальные цены и ссылки\n\n"
        "Команды:\n"
        "/search — начать подбор техники\n"
        "/cancel — отменить текущий поиск\n"
        "/check — проверить доступность ИИ"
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


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
