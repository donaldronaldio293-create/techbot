import asyncio
import logging
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from google import genai
from google.genai import types

logging.basicConfig(level=logging.INFO)

import os

TOKEN = os.getenv("BOT_TOKEN")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")

if not TOKEN or not GEMINI_API_KEY:
    raise RuntimeError("Задай BOT_TOKEN и GEMINI_API_KEY")
ai_client = genai.Client(api_key=GEMINI_API_KEY)

bot = Bot(token=TOKEN)
dp = Dispatcher()

TELEGRAM_LIMIT = 4096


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


# ---------- Утилита: разбивка длинного текста под лимит Telegram ----------
def split_text(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    """Разбивает текст на части не длиннее limit символов по границам строк."""
    if len(text) <= limit:
        return [text]

    parts = []
    current = ""
    for line in text.split("\n"):
        # Если одна строка сама длиннее лимита — режем её жёстко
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


# ---------- Основная функция поиска через Gemini + Google Search Grounding ----------
async def search_best_tech(user_data: dict, store_code: str) -> list[str]:
    """
    Формирует запрос к Gemini с включённым Google Search Grounding,
    возвращает список частей ответа (каждая <= 4096 символов).
    """
    category = user_data.get("category", "").strip()
    budget = user_data.get("budget", 0)
    preferences = user_data.get("preferences", "").strip()

    store_names = {
        "dns": "DNS (dns-shop.ru)",
        "ozon": "Ozon (ozon.ru)",
        "ym": "Яндекс Маркет (market.yandex.ru)",
        "any": "любой из магазинов: DNS, Ozon, Яндекс Маркет"
    }
    chosen_store = store_names.get(store_code, "любой магазин")

    prompt = f"""
    Ты — эксперт по подбору потребительской техники. Подбери 3–5 лучших вариантов.

    Категория: {category}
    Максимальный бюджет: {budget} рублей
    Пожелания пользователя: {preferences}
    Приоритетный магазин: {chosen_store}

    Порядок работы:
    1) Сначала найди подходящие модели в приоритетном магазине ({chosen_store}).
    2) Затем проверь те же модели в остальных магазинах (DNS, Ozon, Яндекс Маркет).
    3) Основной список в ответе — из приоритетного магазина.
    4) Если в другом магазине та же модель дешевле или в приоритетном нет
       подходящего варианта — вынеси это в отдельный блок
       «⚠️ Выгоднее в другом месте» с ценой и ссылкой.

    Жёсткие правила:
    • Учитывай все пожелания из «Пожелания» (бренд, задачи, требования).
      Если пожелание противоречит бюджету — предупреди и предложи альтернативу.
    • Лимит цены: не дороже {budget} ₽. Превышение до 2000 ₽ допустимо только
      для явно лучшего варианта — пометь «+X ₽ к бюджету».
      Всё дороже {budget + 2000} ₽ не предлагать.
    • Не выдумывай ссылки и цены — бери из результатов поиска. Нет данных
      по магазину — так и напиши.
    • Для каждого варианта: название, обоснование, цена, магазин, прямая ссылка.
    • В конце — итог: какой вариант лучший и почему.
    • Русский язык, структурировано, без воды, до ~3500 символов.
    """

    try:
        response = await asyncio.to_thread(
            ai_client.models.generate_content,
            model="gemini-3.5-flash-lite",
            contents=prompt,
            config=types.GenerateContentConfig(
                tools=[types.Tool(google_search=types.GoogleSearch())],
                temperature=0.4,
            ),
        )
        text = (response.text or "").strip()
        if not text:
            text = "Не удалось получить ответ от модели. Попробуй переформулировать запрос."
    except Exception as e:
        msg = str(e)
        if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
            logging.warning("Квота Gemini исчерпана: %s", msg)
            text = (
                "⚠️ Лимит запросов к ИИ временно исчерпан.\n"
                "Попробуй через пару минут или позже сегодня."
            )
        elif "404" in msg or "NOT_FOUND" in msg:
            logging.error("Модель недоступна: %s", msg)
            text = (
                "⚠️ Модель ИИ сейчас недоступна для этого ключа.\n"
                "Попробуй позже или сообщи администратору."
            )
        else:
            logging.exception("Ошибка при обращении к Gemini")
            text = f"⚠️ Произошла ошибка при поиске: {e}"

    return split_text(text, TELEGRAM_LIMIT)

async def check_gemini_status() -> str:
    """Минимальный запрос к Gemini: проверяет ключ, модель и остаток квоты."""
    try:
        resp = await asyncio.to_thread(
            ai_client.models.generate_content,
            model="gemini-3.5-flash-lite",
            contents="ping",
            config=types.GenerateContentConfig(
                max_output_tokens=5,
                temperature=0.0,
            ),
        )
        _ = resp.text
        return "✅ Gemini доступен, квота не исчерпана."
    except Exception as e:
        msg = str(e)
        if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
            logging.warning("check: квота исчерпана: %s", msg)
            return (
                "⚠️ Gemini отвечает, но квота исчерпана (429 RESOURCE_EXHAUSTED).\n"
                "Поиск сейчас не сработает — подожди сброса лимита."
            )
        if "404" in msg or "NOT_FOUND" in msg:
            logging.error("check: модель недоступна: %s", msg)
            return (
                "⚠️ Модель недоступна для этого ключа (404 NOT_FOUND).\n"
                "Проверь имя модели или список доступных через models.list()."
            )
        if "403" in msg or "PERMISSION_DENIED" in msg or "API_KEY" in msg:
            logging.error("check: проблема с ключом: %s", msg)
            return "⚠️ Проблема с API-ключом (403). Проверь GEMINI_API_KEY."
        logging.exception("check: неизвестная ошибка Gemini")
        return f"⚠️ Ошибка проверки Gemini: {e}"


# ---------- Хендлеры ----------
@dp.message(CommandStart())
async def cmd_start(message: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔍 Подобрать технику", callback_data="start_search")]
    ])
    await message.answer(
        "Привет! Я бот, который найдёт лучшую технику на основе обзоров и цен в магазинах.\n\n"
        "Нажми кнопку ниже, чтобы начать подбор, или используй /help.",
        reply_markup=kb
    )


@dp.message(Command("help"))
async def cmd_help(message: Message):
    text = (
        "📋 **Что я умею:**\n"
        "• Подбирать технику по бюджету и задачам\n"
        "• Искать лучшие варианты по отзывам и советам в сети\n"
        "• Сравнивать цены в DNS, Ozon и других магазинах\n\n"
        "Команды:\n"
        "/search — начать подбор техники\n"
        "/cancel — отменить текущий поиск\n"
        "/check — проверить доступность Gemini"
    )
    await message.answer(text, parse_mode="Markdown")

# Глобальный словарь задач поиска: user_id -> asyncio.Task
search_tasks: dict[int, asyncio.Task] = {}

@dp.message(Command("check"))
async def cmd_check(message: Message):
    await message.answer("🔎 Проверяю доступность Gemini...")
    status = await check_gemini_status()
    await message.answer(status)

@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    user_id = message.from_user.id

    # 1) Отменяем активный запрос к Gemini, если он есть
    task = search_tasks.pop(user_id, None)
    if task and not task.done():
        task.cancel()
        await message.answer("❌ Поиск отменён (запрос к модели прерван).")
        await state.clear()
        return

    # 2) Иначе — обычная отмена опроса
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
    text = "Какую технику ищем? (Например: *ноутбук, смартфон, наушники, видеокарта*)"

    if isinstance(event, CallbackQuery):
        await event.message.answer(text, parse_mode="Markdown")
        await event.answer()
    else:
        await event.answer(text, parse_mode="Markdown")


@dp.message(SearchStates.choosing_category)
async def process_category(message: Message, state: FSMContext):
    await state.update_data(category=message.text)
    await state.set_state(SearchStates.choosing_budget)
    await message.answer("Какой максимальный бюджет в рублях? (Например: *50000*)",
                         parse_mode="Markdown")


@dp.message(SearchStates.choosing_budget)
async def process_budget(message: Message, state: FSMContext):
    if not message.text.isdigit():
        await message.answer("Пожалуйста, введи бюджет просто числом (например: 45000).")
        return

    await state.update_data(budget=int(message.text))
    await state.set_state(SearchStates.choosing_preferences)
    await message.answer(
        "Есть ли пожелания по бренду или задачам?\n"
        "*(Например: «Только Samsung, для игр» или напиши «Нет»)*",
        parse_mode="Markdown"
    )


@dp.message(SearchStates.choosing_preferences)
async def process_preferences(message: Message, state: FSMContext):
    await state.update_data(preferences=message.text)
    await state.set_state(SearchStates.choosing_store)
    await message.answer(
        "Какой магазин в приоритете? (Я всё равно проверю все площадки, если найду вариант выгоднее — предупрежу):",
        reply_markup=get_stores_keyboard()
    )


# ---------- ФИНАЛЬНЫЙ ХЕНДЛЕР ----------
@dp.callback_query(SearchStates.choosing_store, F.data.startswith("store_"))
async def process_store(callback: CallbackQuery, state: FSMContext):
    store_code = callback.data.split("_")[1]
    store_names = {
        "dns": "DNS",
        "ozon": "Ozon",
        "ym": "Яндекс Маркет",
        "any": "Любой магазин"
    }
    chosen_store = store_names.get(store_code, "Любой магазин")

    user_data = await state.get_data()
    await state.clear()

    await callback.message.edit_text(
        f"⏳ Ищу лучшие варианты...\n\n"
        f"**Категория:** {user_data['category']}\n"
        f"**Бюджет:** до {user_data['budget']} ₽\n"
        f"**Пожелания:** {user_data['preferences']}\n"
        f"**Приоритет:** {chosen_store}",
        parse_mode="Markdown"
    )

    user_id = callback.from_user.id

    # Если у пользователя уже был активный поиск — отменяем старый
    old_task = search_tasks.pop(user_id, None)
    if old_task and not old_task.done():
        old_task.cancel()

    async def run_search():
        try:
            parts = await search_best_tech(user_data, store_code)
            for part in parts:
                await callback.message.answer(part)
        except asyncio.CancelledError:
            logging.info("Поиск отменён пользователем %s", user_id)
            raise

    task = asyncio.create_task(run_search())
    search_tasks[user_id] = task
    task.add_done_callback(lambda _: search_tasks.pop(user_id, None))

    await callback.answer()


async def main():
    await dp.start_polling(bot)


if __name__ == '__main__':
    asyncio.run(main())
