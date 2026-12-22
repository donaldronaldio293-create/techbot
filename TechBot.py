import asyncio
import logging
import os
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from openai import AsyncOpenAI

logging.basicConfig(level=logging.INFO)

# ---- Загрузка .env (если файл есть; на хостинге обычно переменные уже заданы) ----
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

# user_id -> asyncio.Task активного поиска (для отмены через /cancel)
search_tasks: dict[int, asyncio.Task] = {}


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


# ---------- Основная функция поиска через DeepSeek ----------
async def search_best_tech(user_data: dict, store_code: str) -> list[str]:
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
1) Сначала предложи подходящие модели в приоритетном магазине ({chosen_store}).
2) Затем упомяни те же модели в остальных магазинах (DNS, Ozon, Яндекс Маркет).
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
• Указывай актуальные модели, ориентировочные цены и магазины.
  Если точную цену или ссылку не знаешь — честно напиши, что цену нужно уточнить.
• Для каждого варианта: название, обоснование, цена, магазин.
• В конце — итог: какой вариант лучший и почему.
• Русский язык, структурировано, без воды, до ~3500 символов.
"""

    try:
        response = await ai_client.chat.completions.create(
            model="deepseek-chat",
            messages=[
                {"role": "system", "content": "Ты помощник по подбору техники. Отвечай по-русски."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.4,
            max_tokens=1500,
        )
        text = (response.choices[0].message.content or "").strip()
        if not text:
            text = "Не удалось получить ответ от модели. Попробуй переформулировать запрос."

    except Exception as e:
        msg = str(e)
        if "429" in msg or "rate limit" in msg.lower() or "quota" in msg.lower():
            logging.warning("Лимит DeepSeek исчерпан: %s", msg)
            text = (
                "⚠️ Лимит запросов к ИИ временно исчерпан.\n"
                "Попробуй через пару минут или позже."
            )
        elif "401" in msg or "invalid" in msg.lower() or "unauthorized" in msg.lower():
            logging.error("Проблема с ключом DeepSeek: %s", msg)
            text = "⚠️ Проблема с API-ключом. Проверь DEEPSEEK_API_KEY."
        elif "402" in msg or "insufficient" in msg.lower():
            logging.error("Недостаточно средств DeepSeek: %s", msg)
            text = "⚠️ Недостаточно средств на балансе DeepSeek."
        else:
            logging.exception("Ошибка при обращении к DeepSeek")
            text = f"⚠️ Произошла ошибка при поиске: {e}"

    return split_text(text, TELEGRAM_LIMIT)


# ---------- Проверка доступности DeepSeek ----------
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
        if "401" in msg or "invalid" in msg.lower() or "unauthorized" in msg.lower():
            return "⚠️ Неверный API-ключ DeepSeek (401)."
        if "402" in msg or "insufficient" in msg.lower():
            return "⚠️ Недостаточно средств на балансе DeepSeek (402)."
        if "429" in msg or "rate limit" in msg.lower() or "quota" in msg.lower():
            return "⚠️ Лимит DeepSeek исчерпан (429). Попробуй позже."
        logging.exception("Ошибка проверки DeepSeek")
        return f"⚠️ Ошибка проверки DeepSeek: {e}"


# ---------- Хендлеры ----------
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
        "📋 **Что я умею:**\n"
        "• Подбирать технику по бюджету и задачам\n"
        "• Учитывать бренд и пожелания\n"
        "• Сравнивать варианты по магазинам\n\n"
        "Команды:\n"
        "/search — начать подбор техники\n"
        "/cancel — отменить текущий поиск\n"
        "/check — проверить доступность ИИ"
    )
    await message.answer(text, parse_mode="Markdown")


@dp.message(Command("check"))
async def cmd_check(message: Message):
    await message.answer("🔎 Проверяю доступность DeepSeek...")
    status = await check_deepseek_status()
    await message.answer(status)


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    user_id = message.from_user.id

    task = search_tasks.pop(user_id, None)
    if task and not task.done():
        task.cancel()
        await state.clear()
        await message.answer("❌ Поиск отменён (запрос к модели прерван).")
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
        "Какой магазин в приоритете?",
        reply_markup=get_stores_keyboard()
    )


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


if __name__ == "__main__":
    asyncio.run(main())
