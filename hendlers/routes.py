import asyncio
import math
import os
import re
import time
from contextlib import asynccontextmanager
from html import escape, unescape
from aiogram import Router, F
from aiogram.types import (
    Message,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    CallbackQuery,
    LabeledPrice,
    BufferedInputFile,
    CopyTextButton,
)
from aiogram.filters import CommandStart, Command
from aiogram.enums import ParseMode
from openai import AsyncOpenAI
from dotenv import load_dotenv

from database import (
    get_or_create_user,
    reduce_generation,
    ADMIN_ID,
    get_all_users,
    check_and_reset_daily_limits,
    set_user_premium,
    set_user_subscription_stars,
    has_active_subscription,
    is_charge_id_processed,
    mark_charge_id_processed,
    save_post,
    get_post,
    update_post_text,
    get_user_posts,
    get_user_posts_count,
    attach_referrer,
    claim_referral_reward,
    add_generations,
    create_promo_code,
    activate_promo_code,
    get_promo_codes,
)
from system_prompt import SYSTEM_PROMPT

load_dotenv()

# Настройки подписки (Telegram Stars)
SUB_PRICE_STARS = int(os.getenv("SUB_PRICE_STARS") or 100)
if SUB_PRICE_STARS <= 0:
    SUB_PRICE_STARS = 100
SUB_DURATION_DAYS = int(os.getenv("SUB_DURATION_DAYS") or 30)
if SUB_DURATION_DAYS <= 0:
    SUB_DURATION_DAYS = 30
SUB_PERIOD_SECONDS = int(os.getenv("SUB_PERIOD_SECONDS") or 2592000)
if SUB_PERIOD_SECONDS <= 0:
    SUB_PERIOD_SECONDS = 2592000


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return default


# Модели и роутинг: основная — OpenRouter, fallback — Groq, последний резерв — Qwen на OpenRouter.
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL") or "nvidia/nemotron-3.5-super-vl:free"
GROQ_FALLBACK_MODEL = os.getenv("GROQ_FALLBACK_MODEL") or "openai/gpt-oss-120b"
GROQ_SECONDARY_MODEL = os.getenv("GROQ_SECONDARY_MODEL") or "qwen/qwen3.8-27b"
OPENROUTER_FALLBACK_MODEL = os.getenv("OPENROUTER_FALLBACK_MODEL") or "qwen/qwen3.8-27b"
MODEL_TEMPERATURE = _env_float("MODEL_TEMPERATURE", 0.4)
MODEL_TIMEOUT_SECONDS = max(5, _env_int("MODEL_TIMEOUT_SECONDS", 45))
MODEL_MAX_TOKENS = max(1000, _env_int("MODEL_MAX_TOKENS", 4000))

# Очередь и кулдаун генераций.
GENERATION_COOLDOWN_SECONDS = max(0, _env_int("GENERATION_COOLDOWN_SECONDS", 12))
MAX_CONCURRENT_GENERATIONS = max(1, _env_int("MAX_CONCURRENT_GENERATIONS", 3))

MAX_POST_EDITS = 5
HISTORY_PAGE_SIZE = 10

POST_TONES = {
    "friendly": ("😊 Дружелюбно", "тон дружелюбный и тёплый, уместны эмодзи"),
    "expert": ("🎓 Экспертно", "тон экспертный и уверенный, больше фактов и конкретики, минимум эмодзи"),
    "humor": ("😂 С юмором", "тон лёгкий, с уместным юмором, без пошлости"),
    "business": ("💼 Деловой", "тон строгий деловой, лаконично и по делу"),
    "selling": ("🔥 Продающе", "тон продающий, акцент на выгоду читателя и сильный призыв к действию"),
}

PAYMENT_PROVIDER_TOKEN = os.getenv("PAYMENT_PROVIDER_TOKEN", "")

BOT_USERNAME = (os.getenv("BOT_USERNAME") or "PostCraft_SaaS_bot").lstrip("@")

router = Router()

openrouter_client = AsyncOpenAI(
    base_url="https://openrouter.ai/api/v1",
    api_key=os.getenv("AI_TOKEN"),
)
client = openrouter_client

_groq_api_key = os.getenv("GROQ_API_KEY") or ""
groq_client = (
    AsyncOpenAI(
        base_url="https://api.groq.com/openai/v1",
        api_key=_groq_api_key,
    )
    if _groq_api_key and not _groq_api_key.startswith("your_")
    else None
)


@router.message(Command("give_premium"))
async def cmd_give_premium(message: Message):
    """Тестовая команда: активировать подписку без оплаты (только админ)."""
    if message.from_user.id != ADMIN_ID:
        await message.answer("⛔ Доступ запрещен.")
        return

    args = message.text.split()
    days = int(args[1]) if len(args) > 1 else 30

    await set_user_subscription_stars(message.from_user.id, days)
    user = await get_or_create_user(message.from_user.id, None)
    until = user.get("subscription_until", 0)
    until_str = time.strftime("%d.%m.%Y %H:%M", time.localtime(until))

    await message.answer(
        f"✅ Тестовая подписка активирована!\n"
        f"Дней: {days}\n"
        f"Действует до: {until_str}\n"
        f"Генераций в сутки: 10",
        reply_markup=get_main_keyboard(message.from_user.id),
    )

def get_main_keyboard(user_id: int) -> InlineKeyboardMarkup:
    """Главная клавиатура."""
    buttons = [
        [
            InlineKeyboardButton(text="💰 Баланс", callback_data="balance"),
            InlineKeyboardButton(text="? Помощь", callback_data="help"),
        ],
        [
            InlineKeyboardButton(text="🚀 Написать пост", callback_data="write_post"),
            InlineKeyboardButton(text="🕘 История", callback_data="history"),
        ],
    ]

    if user_id == ADMIN_ID:
        buttons.append([
            InlineKeyboardButton(text="👥 Users", callback_data="users"),
        ])
    else:
        # Показываем кнопку подписки только если она не активна
        buttons.append([
            InlineKeyboardButton(text="💎 Купить подписку (Stars)", callback_data="subscribe_stars"),
        ])

    keyboard = InlineKeyboardMarkup(inline_keyboard=buttons)
    return keyboard


def get_balance_keyboard(user_id: int) -> InlineKeyboardMarkup:
    """Клавиатура под сообщением баланса."""
    buttons = [
        [
            InlineKeyboardButton(text="🚀 Создать пост", callback_data="write_post"),
            InlineKeyboardButton(text="? Помощь", callback_data="help"),
        ],
    ]

    if user_id == ADMIN_ID:
        buttons.append([
            InlineKeyboardButton(text="👥 Users", callback_data="users"),
        ])
    else:
        buttons.append([
            InlineKeyboardButton(text="💎 Купить подписку (Stars)", callback_data="subscribe_stars"),
        ])

    keyboard = InlineKeyboardMarkup(inline_keyboard=buttons)
    return keyboard


def strip_html_text(text: str) -> str:
    """Возвращает обычный текст без HTML-тегов и Markdown-маркеров."""
    plain = re.sub(r"<[^>]+>", " ", text)
    plain = unescape(plain)
    plain = re.sub(r"\[([^\]]+)\]\((https?://[^\s)]+)\)", r"\1 (\2)", plain)
    plain = re.sub(r"```[A-Za-z0-9_+-]*", "", plain)
    plain = plain.replace("**", "").replace("*", "").replace("`", "")
    plain = re.sub(r"[ \t]+", " ", plain)
    plain = re.sub(r"\n{3,}", "\n\n", plain)
    return plain.strip()


def _referral_link(user_id: int) -> str:
    return f"https://t.me/{BOT_USERNAME}?start=ref_{user_id}"


def _with_footer(post_text: str, is_free: bool) -> str:
    """Добавляет подпись в бесплатные посты (вирусный рост). Premium и админам — без подписи."""
    if not is_free:
        return post_text
    if f"t.me/{BOT_USERNAME}" in post_text or f"@{BOT_USERNAME}" in post_text:
        return post_text
    return post_text.rstrip() + f"\n\n✍️ Сгенерировано в [@{BOT_USERNAME}](https://t.me/{BOT_USERNAME})"


def get_post_actions_keyboard(post_id: int, post_text: str) -> InlineKeyboardMarkup:
    """Кнопки действий под готовым постом."""
    plain_text = strip_html_text(post_text)

    # Кнопка Telegram copy_text поддерживает максимум 256 символов.
    # Длинный пост отдаём как .txt, который удобно открыть и скопировать целиком.
    if len(plain_text) <= 256:
        copy_button = InlineKeyboardButton(
            text="📋 Копировать",
            copy_text=CopyTextButton(text=plain_text),
        )
    else:
        copy_button = InlineKeyboardButton(
            text="📄 Скачать .txt",
            callback_data=f"post_download:{post_id}",
        )

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [copy_button],
            [
                InlineKeyboardButton(text="🔁 Ещё вариант", callback_data=f"post_another:{post_id}"),
                InlineKeyboardButton(text="😄 Тон ▸", callback_data=f"post_tones:{post_id}"),
            ],
            [
                InlineKeyboardButton(text="✂️ Короче", callback_data=f"post_shorter:{post_id}"),
                InlineKeyboardButton(text="📏 Длиннее", callback_data=f"post_longer:{post_id}"),
            ],
        ]
    )


def get_post_tones_keyboard(post_id: int) -> InlineKeyboardMarkup:
    """Меню выбора тона для переделки поста."""
    rows = [
        [
            InlineKeyboardButton(text=label, callback_data=f"post_tone:{post_id}:{key}"),
        ]
        for key, (label, _description) in POST_TONES.items()
    ]
    rows.append([
        InlineKeyboardButton(text="🔙 Назад к посту", callback_data=f"post_back:{post_id}"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_history_keyboard(posts: list, page: int, total_pages: int) -> InlineKeyboardMarkup:
    """Клавиатура со списком постов и постраничной навигацией."""
    rows = []
    offset = page * HISTORY_PAGE_SIZE

    for i in range(0, len(posts), 2):
        row = []
        for j in range(i, min(i + 2, len(posts))):
            row.append(
                InlineKeyboardButton(
                    text=f"👁 {offset + j + 1}",
                    callback_data=f"hist_view:{posts[j]['id']}",
                )
            )
        rows.append(row)

    if total_pages > 1:
        pagination_row = []
        if page > 0:
            pagination_row.append(
                InlineKeyboardButton(text="◀️ Назад", callback_data=f"hist_page:{page - 1}")
            )
        pagination_row.append(
            InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data=f"hist_page:{page}")
        )
        if page < total_pages - 1:
            pagination_row.append(
                InlineKeyboardButton(text="Вперёд ▶️", callback_data=f"hist_page:{page + 1}")
            )
        rows.append(pagination_row)

    rows.append([
        InlineKeyboardButton(text="🚀 Написать пост", callback_data="write_post"),
    ])

    return InlineKeyboardMarkup(inline_keyboard=rows)


def _format_history_text(posts: list, page: int, total_pages: int, total: int) -> str:
    """Форматирует список постов истории для Telegram (HTML)."""
    if total == 0:
        return (
            "🕘 <b>История постов</b>\n\n"
            "У вас пока нет сохранённых постов.\n"
            "Отправьте мне тему — и первый пост появится здесь."
        )

    lines = [
        "🕘 <b>История постов</b>\n",
        f"Всего постов: <b>{total}</b> • Страница {page + 1}/{total_pages}\n",
    ]

    offset = page * HISTORY_PAGE_SIZE
    for idx, post in enumerate(posts):
        number = offset + idx + 1
        preview = " ".join((post.get("prompt") or "").split())
        if len(preview) > 70:
            preview = preview[:67].rstrip() + "..."

        created_at = post.get("created_at") or 0
        date_str = time.strftime("%d.%m.%Y %H:%M", time.localtime(created_at)) if created_at else "—"
        chars = len(strip_html_text(post.get("post_text") or ""))
        edits = f" • ✏️ правок: {post['edits_count']}" if post.get("edits_count") else ""

        lines.append(
            f"{number}. 📝 {escape(preview)}\n"
            f"   📅 {date_str} • 📄 {chars} симв.{edits}\n"
        )

    lines.append("\nНажмите номер ниже, чтобы открыть пост.")
    return "\n".join(lines)


async def _build_history(user_id: int, page: int) -> tuple[str, InlineKeyboardMarkup]:
    """Собирает текст и клавиатуру одной страницы истории."""
    total = await get_user_posts_count(user_id)
    total_pages = (total + HISTORY_PAGE_SIZE - 1) // HISTORY_PAGE_SIZE if total else 1
    page = max(0, min(page, total_pages - 1))

    posts = await get_user_posts(user_id, limit=HISTORY_PAGE_SIZE, offset=page * HISTORY_PAGE_SIZE)
    text = _format_history_text(posts, page, total_pages, total)
    keyboard = get_history_keyboard(posts, page, total_pages)
    return text, keyboard


def prepare_post_text(text: str) -> str:
    """
    Готовит пост к отправке с parse_mode=Markdown (legacy).

    Принимает и новый Markdown от модели, и старые HTML-посты из истории:
    HTML-теги конвертируются в Markdown, блоки кода сохраняются как есть,
    незакрытые **, * и обратные кавычки убираются, чтобы Telegram не вернул
    ошибку парсинга сущностей.
    """
    blocks: list[str] = []

    def save_block(block: str) -> str:
        blocks.append(block)
        return f"ZZMDPLACEHOLDER{len(blocks) - 1}ZZ"

    def save_html_pre(match: re.Match) -> str:
        lang = match.group(1) or ""
        inner = unescape(match.group(2)).strip("\n")
        return save_block(f"```{lang}\n{inner}\n```")

    def save_markdown_fence(match: re.Match) -> str:
        lang = match.group(1) or ""
        if lang.startswith("language-"):
            lang = lang[len("language-"):]
        inner = match.group(2).rstrip("\n")
        return save_block(f"```{lang}\n{inner}\n```")

    text = re.sub(
        r'<pre><code(?:\s+class="language-([A-Za-z0-9_+-]+)")?>(.*?)</code></pre>',
        save_html_pre,
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )

    text = re.sub(
        r"```([A-Za-z0-9_+-]*)\n(.*?)```",
        save_markdown_fence,
        text,
        flags=re.DOTALL,
    )

    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</?(b|strong)>", "**", text, flags=re.IGNORECASE)
    text = re.sub(r"</?(i|em)>", "*", text, flags=re.IGNORECASE)
    text = re.sub(
        r"<code>(.*?)</code>",
        lambda m: save_block(f"`{unescape(m.group(1))}`"),
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    text = re.sub(
        r"`([^`\n]+)`",
        lambda m: save_block(f"`{unescape(m.group(1))}`"),
        text,
    )
    text = re.sub(r"</?[A-Za-z][A-Za-z0-9-]*(?:\s[^>]*)?>", "", text)
    text = unescape(text)

    text = re.sub(
        r"\[(.+?)\]\((https?://[^\s)]+)\)",
        lambda m: save_block(m.group(0)),
        text,
        flags=re.DOTALL,
    )
    text = re.sub(r"\*\*(.+?)\*\*", lambda m: save_block(m.group(0)), text, flags=re.DOTALL)
    text = re.sub(r"\*([^*\n]+)\*", lambda m: save_block(m.group(0)), text)
    text = re.sub(
        r"(?<![A-Za-z0-9_])_(.+?)_(?![A-Za-z0-9_])",
        lambda m: save_block(f"*{m.group(1)}*"),
        text,
        flags=re.DOTALL,
    )

    text = text.replace("*", "").replace("`", "").replace("[", "").replace("]", "")

    for i in range(len(blocks) - 1, -1, -1):
        text = text.replace(f"ZZMDPLACEHOLDER{i}ZZ", blocks[i])

    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


_upstream_semaphore = asyncio.Semaphore(MAX_CONCURRENT_GENERATIONS)
_user_generation_locks: dict[int, asyncio.Lock] = {}
_last_generation_started_at: dict[int, float] = {}


def _get_user_generation_lock(user_id: int) -> asyncio.Lock:
    lock = _user_generation_locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _user_generation_locks[user_id] = lock
    return lock


def _cooldown_remaining_seconds(user_id: int) -> int:
    if GENERATION_COOLDOWN_SECONDS <= 0:
        return 0
    last_started = _last_generation_started_at.get(user_id)
    if not last_started:
        return 0
    remaining = GENERATION_COOLDOWN_SECONDS - (time.monotonic() - last_started)
    return max(0, math.ceil(remaining))


@asynccontextmanager
async def _user_generation_slot(user_id: int):
    """
    Очередь на пользователя: одновременно генерируется только один запрос
    от одного юзера. Если кулдаун ещё не прошёл — отдаёт остаток секунд
    и не ставит метку новой генерации.
    """
    lock = _get_user_generation_lock(user_id)
    async with lock:
        remaining = _cooldown_remaining_seconds(user_id)
        if remaining > 0:
            yield remaining
            return
        _last_generation_started_at[user_id] = time.monotonic()
        yield 0


async def _generate_with_model(user_content: str) -> str:
    """
    Один запрос без истории чата: только короткий системный промпт
    и текущий текст пользователя.

    Порядок: OpenRouter (основная модель) -> Groq GPT-OSS -> Groq Qwen ->
    OpenRouter Qwen. Переключение — при 429, таймауте, сетевой ошибке,
    5xx или пустом ответе предыдущей модели.
    """
    attempts: list[tuple[str, AsyncOpenAI, str]] = [
        ("OpenRouter", openrouter_client, OPENROUTER_MODEL),
    ]
    if groq_client is not None:
        attempts.append(("Groq", groq_client, GROQ_FALLBACK_MODEL))
        attempts.append(("Groq", groq_client, GROQ_SECONDARY_MODEL))
    attempts.append(("OpenRouter", openrouter_client, OPENROUTER_FALLBACK_MODEL))

    last_error: Exception | None = None

    for provider_name, provider_client, model in attempts:
        request_kwargs = {
            "model": model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
            "temperature": MODEL_TEMPERATURE,
            "max_tokens": MODEL_MAX_TOKENS,
            "timeout": MODEL_TIMEOUT_SECONDS,
        }
        if provider_name == "OpenRouter":
            request_kwargs["extra_headers"] = {"X-Title": "PostCraftAIBot"}
            # Reasoning-модели без этого тратят max_tokens на скрытые рассуждения
            # и возвращают пустой content. Для обычного поста reasoning не нужен.
            request_kwargs["extra_body"] = {
                "reasoning": {"effort": "none", "enabled": False, "exclude": True}
            }
        elif model == GROQ_SECONDARY_MODEL:
            request_kwargs["extra_body"] = {"reasoning_effort": "none"}
        else:
            request_kwargs["extra_body"] = {"reasoning_effort": "low"}

        finish_reason = None
        reasoning_chars = 0
        try:
            async with _upstream_semaphore:
                response = await provider_client.chat.completions.create(**request_kwargs)
            choice = response.choices[0] if getattr(response, "choices", None) else None
            message_obj = getattr(choice, "message", None) if choice else None
            content = ((getattr(message_obj, "content", None) or "").strip() if message_obj else "")
            finish_reason = getattr(choice, "finish_reason", None) if choice else None
            reasoning_value = getattr(message_obj, "reasoning", None) if message_obj else None
            reasoning_chars = len(str(reasoning_value)) if reasoning_value else 0
        except Exception as e:
            last_error = e
            status = getattr(e, "status_code", None)
            print(
                f"Модель недоступна {provider_name}/{model} "
                f"status={status}: {type(e).__name__}: {e}"
            )
            continue

        if content:
            return content

        print(
            f"Пустой ответ от {provider_name}/{model} "
            f"finish_reason={finish_reason} reasoning_chars={reasoning_chars}, "
            "пробуем следующую модель..."
        )

    if last_error is not None:
        raise last_error
    raise RuntimeError("All model providers returned an empty response")


@router.message(CommandStart())
async def cmd_start(message: Message):
    await get_or_create_user(message.from_user.id, message.from_user.username)

    args = message.text.split(maxsplit=1) if message.text else []
    if len(args) > 1 and args[1].startswith("ref_"):
        try:
            referrer_id = int(args[1][4:])
        except ValueError:
            referrer_id = 0
        if referrer_id:
            await attach_referrer(message.from_user.id, referrer_id)

    welcome_text = (
        "👋 <b>Привет,</b> " + message.from_user.first_name + "!\n\n"
        "<b>PostCraftAIBot</b> — твой личный ИИ-копирайтер для Telegram-каналов. 🚀\n\n"
        "🚀 <b>Что я умею:</b>\n"
        "Превращать любой хаос из мыслей, тезисов и заметок в готовый, красиво оформленный пост.\n\n"
        "📥 <b>Как начать:</b>\n"
        "Просто отправь мне тему или наброски текста — и я сразу выдам вариант для публикации!"
    )
    await message.answer(welcome_text, reply_markup=get_main_keyboard(message.from_user.id))


@router.message(Command("help"))
async def cmd_help(message: Message):
    help_text = (
        "💡 <b>Как получать идеальные посты?</b>\n\n"
        "Чем больше деталей, тем круче результат.\n\n"
        "📝 Пример 1:\n"
        "«Напиши пост про обновление Python 3.14, упомяни прирост скорости на 20%, добавь шутку для джунов»\n\n"
        "⚙️ Пример 2:\n"
        "«Сделай рекламный пост для курса по веб-дизайну. Старт 15 числа, скидка 30% до конца недели»\n\n"
        "👉 Узнать оставшиеся лимиты — команда /balance\n"
        "🕘 /history — история ваших постов\n"
        "👥 Приглашать друзей — ссылка в /balance\n"
        "🎁 /promo <КОД> — активировать промокод"
    )
    await message.answer(help_text, reply_markup=get_main_keyboard(message.from_user.id))


@router.message(Command("balance"))
async def cmd_balance(message: Message):
    user = await get_or_create_user(message.from_user.id, message.from_user.username)

    username = message.from_user.username if message.from_user.username else "Без юзернейма"

    if message.from_user.id == ADMIN_ID:
        limit_text = "Безлимитно (админ) 👑"
        status_text = "Администратор"
        sub_text = ""
    elif user["status"] == "blogger":
        until = user.get("subscription_until", 0)
        now = int(time.time())
        if until > now:
            until_str = time.strftime("%d.%m.%Y %H:%M", time.localtime(until))
            status_text = "Блогер (Премиум)"
            sub_text = f"\n📅 Подписка до: {until_str}"
        else:
            status_text = "Блогер (истёк)"
            sub_text = ""
        limit_text = f"{user['generations_left']} из 10 в сутки"
    else:
        limit_text = f"{user['generations_left']} из 1 в сутки"
        status_text = "Бесплатный"
        sub_text = ""

    balance_text = (
        "💳 <b>Твой профиль и лимиты:</b>\n\n"
        f"👤 Пользователь: {username}\n"
        f"📋 Статус: {status_text}{sub_text}\n"
        f"📊 Осталось генераций: {limit_text}\n"
        f"👥 Приглашай друзей и получай +1 генерацию за каждого: {_referral_link(user['user_id'])}\n\n"
        "⏳ Лимиты обновляются каждые 24 часа."
    )
    await message.answer(balance_text, reply_markup=get_balance_keyboard(message.from_user.id))


@router.callback_query(F.data == "balance")
async def cb_balance(callback: CallbackQuery):
    await callback.answer()

    user = await get_or_create_user(callback.from_user.id, callback.from_user.username)

    username = callback.from_user.username if callback.from_user.username else "Без юзернейма"

    if callback.from_user.id == ADMIN_ID:
        limit_text = "Безлимитно (админ) 👑"
        status_text = "Администратор"
        sub_text = ""
    elif user["status"] == "blogger":
        until = user.get("subscription_until", 0)
        now = int(time.time())
        if until > now:
            until_str = time.strftime("%d.%m.%Y %H:%M", time.localtime(until))
            status_text = "Блогер (Премиум)"
            sub_text = f"\n📅 Подписка до: {until_str}"
        else:
            status_text = "Блогер (истёк)"
            sub_text = ""
        limit_text = f"{user['generations_left']} из 10 в сутки"
    else:
        limit_text = f"{user['generations_left']} из 1 в сутки"
        status_text = "Бесплатный"
        sub_text = ""

    balance_text = (
        "💳 <b>Твой профиль и лимиты:</b>\n\n"
        f"👤 Пользователь: {username}\n"
        f"📋 Статус: {status_text}{sub_text}\n"
        f"📊 Осталось генераций: {limit_text}\n"
        f"👥 Приглашай друзей и получай +1 генерацию за каждого: {_referral_link(user['user_id'])}\n\n"
        "⏳ Лимиты обновляются каждые 24 часа."
    )
    try:
        await callback.message.edit_text(balance_text, reply_markup=get_balance_keyboard(callback.from_user.id))
    except Exception:
        pass


@router.callback_query(F.data == "help")
async def cb_help(callback: CallbackQuery):
    await callback.answer()

    help_text = (
        "💡 <b>Как получать идеальные посты?</b>\n\n"
        "Чем больше деталей, тем круче результат.\n\n"
        "📝 Пример 1:\n"
        "«Напиши пост про обновление Python 3.14, упомяни прирост скорости на 20%, добавь шутку для джунов»\n\n"
        "⚙️ Пример 2:\n"
        "«Сделай рекламный пост для курса по веб-дизайну. Старт 15 числа, скидка 30% до конца недели»\n\n"
        "👉 Узнать оставшиеся лимиты — команда /balance\n"
        "🕘 /history — история ваших постов\n"
        "👥 Приглашать друзей — ссылка в /balance\n"
        "🎁 /promo <КОД> — активировать промокод"
    )
    try:
        await callback.message.edit_text(help_text, reply_markup=get_main_keyboard(callback.from_user.id))
    except Exception:
        pass


@router.callback_query(F.data == "subscribe_stars")
async def cb_subscribe_stars(callback: CallbackQuery):
    """Отправляет инвойс на покупку подписки через Telegram Stars (XTR)."""
    await callback.answer()

    payload = f"sub:{callback.from_user.id}:{int(time.time())}"

    try:
        await callback.message.answer_invoice(
            title="Подписка PostCraftAIBot",
            description=f"Тариф: {SUB_DURATION_DAYS} дней, {SUB_PRICE_STARS} звёзд",
            payload=payload,
            currency="XTR",
            prices=[LabeledPrice(label="Подписка", amount=SUB_PRICE_STARS)],
            start_parameter="subscribe_stars",
            provider_token="",
        )
    except Exception as e:
        await callback.message.answer(
            "⚠️ Оплата через Stars временно недоступна.\n\n"
            "Попробуйте позже или обратитесь в поддержку.",
            reply_markup=get_main_keyboard(callback.from_user.id),
        )
        print(f"Ошибка Stars invoice: {e}")


@router.pre_checkout_query()
async def pre_checkout_query_handler(pre_checkout_q):
    """Проверяет валидность платёжа перед оплатой."""
    payload = pre_checkout_q.invoice_payload
    currency = pre_checkout_q.currency

    # Проверяем формат payload
    if not payload or not payload.startswith("sub:"):
        await pre_checkout_q.answer(ok=False, error_message="Неверный платёж.")
        return

    # Проверяем валюту
    if currency != "XTR":
        await pre_checkout_q.answer(ok=False, error_message="Поддерживается только оплата звёздами (XTR).")
        return

    await pre_checkout_q.answer(ok=True)


@router.message(F.successful_payment)
async def successful_payment(message: Message):
    """Обрабатывает успешную оплату звёздами (XTR) с идемпотентностью."""
    payment = message.successful_payment

    if payment.currency != "XTR":
        await message.answer("⚠️ Поддерживаются только звёзды (XTR).")
        return

    # Идемпотентность: проверяем, не обработан ли уже этот charge_id
    processed, uid = await is_charge_id_processed(payment.telegram_payment_charge_id)
    if processed:
        await message.answer("⚠️ Этот платёж уже был обработан.")
        return

    # Извлекаем user_id из payload: sub:<user_id>:<timestamp>
    try:
        parts = payment.invoice_payload.split(":")
        target_user_id = int(parts[1])
    except (IndexError, ValueError):
        await message.answer("⚠️ Неверный формат платёжа.")
        return

    # Продлеваем подписку
    await set_user_subscription_stars(target_user_id, SUB_DURATION_DAYS)
    await mark_charge_id_processed(target_user_id, payment.telegram_payment_charge_id)

    # Получаем обновлённые данные для отображения даты
    user = await get_or_create_user(target_user_id, None)
    until = user.get("subscription_until", 0)
    until_str = time.strftime("%d.%m.%Y %H:%M", time.localtime(until))

    await message.answer(
        f"✅ <b>Подписка активирована!</b>\n\n"
        f"Тариф: {SUB_DURATION_DAYS} дней\n"
        f"Цена: {SUB_PRICE_STARS} ⭐\n"
        f"Действует до: {until_str}\n\n"
        "Спасибо за покупку! 🚀",
        reply_markup=get_main_keyboard(target_user_id),
    )


@router.message(Command("promo"))
async def cmd_promo(message: Message):
    """Админ: /promo КОД ДНИ [ЛИМИТ] — создать. Любой юзер: /promo КОД — активировать."""
    await get_or_create_user(message.from_user.id, message.from_user.username)
    args = message.text.split() if message.text else []

    if message.from_user.id == ADMIN_ID and len(args) >= 3:
        code = args[1].strip().upper()
        if not re.fullmatch(r"[A-Z0-9_-]{3,32}", code):
            await message.answer("⚠️ Код: от 3 до 32 символов, латиница, цифры, _ и -.")
            return
        try:
            days = int(args[2])
            activations_limit = int(args[3]) if len(args) > 3 else 0
        except ValueError:
            await message.answer("Использование (админ): /promo КОД ДНИ [ЛИМИТ]")
            return
        if not (1 <= days <= 365) or activations_limit < 0:
            await message.answer("⚠️ Дни: от 1 до 365, лимит: 0 (безлимит) или больше.")
            return

        created = await create_promo_code(code, days, message.from_user.id, activations_limit)
        if not created:
            await message.answer(f"⚠️ Промокод <code>{escape(code)}</code> уже существует.")
            return
        limit_text = f"лимит активаций: {activations_limit}" if activations_limit else "безлимитный"
        await message.answer(
            f"✅ Промокод создан: <code>{escape(code)}</code>\n"
            f"Дней подписки: {days}\n"
            f"Активаций: {limit_text}"
        )
        return

    if len(args) != 2:
        await message.answer("Использование: /promo <КОД>")
        return

    status, days = await activate_promo_code(args[1], message.from_user.id)
    if status == "ok":
        await message.answer(
            f"✅ <b>Промокод активирован!</b>\n\n"
            f"Подписка: +{days} дн.\n"
            f"Генераций в сутки: 10\n\n"
            "Срок действия смотри в /balance.",
            reply_markup=get_main_keyboard(message.from_user.id),
        )
    elif status == "already":
        await message.answer("ℹ️ Этот промокод уже был активирован на вашем аккаунте.")
    elif status == "exhausted":
        await message.answer("⚠️ Лимит активаций этого промокода исчерпан.")
    elif status == "inactive":
        await message.answer("⚠️ Этот промокод отключён.")
    else:
        await message.answer("⚠️ Промокод не найден. Проверьте написание.")


@router.message(Command("promocodes"))
async def cmd_promocodes(message: Message):
    """Список промокодов для админа."""
    if message.from_user.id != ADMIN_ID:
        await message.answer("⛔ Доступ запрещен.")
        return

    promos = await get_promo_codes(limit=20)
    if not promos:
        await message.answer("Промокодов пока нет. Создать: /promo КОД ДНИ [ЛИМИТ]")
        return

    lines = ["🎁 <b>Промокоды:</b>\n"]
    for promo in promos:
        limit_text = str(promo["activations_limit"]) if promo["activations_limit"] else "∞"
        lines.append(
            f"<code>{escape(promo['code'])}</code> — {promo['days']} дн., "
            f"активаций: {promo['activations_count']}/{limit_text}, "
            f"активен: {'да' if promo['is_active'] else 'нет'}"
        )
    await message.answer("\n".join(lines))


@router.message(Command("refund"))
async def cmd_refund(message: Message):
    """Возврат звёзд пользователю (только для админа)."""
    if message.from_user.id != ADMIN_ID:
        await message.answer("⛔ Доступ запрещен.")
        return

    args = message.text.split()
    if len(args) < 2:
        await message.answer("Использование: /refund <telegram_payment_charge_id>")
        return

    charge_id = args[1]

    try:
        await message.bot.refund_star_payment(telegram_payment_charge_id=charge_id)
        await message.answer(f"✅ Возврат звёзд выполнен: <code>{charge_id}</code>")
    except Exception as e:
        await message.answer(f"⚠️ Ошибка возврата: {e}")


@router.callback_query(F.data == "users")
async def cb_users(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещен", show_alert=True)
        return

    await callback.answer()

    users = await get_all_users()
    total = len(users)
    admin_count = sum(1 for u in users if u["user_id"] == ADMIN_ID)
    premium_count = sum(1 for u in users if u["status"] == "blogger")
    free_count = total - admin_count - premium_count

    users_list = ""
    for u in users[:10]:
        username = u["username"] or "Без юзернейма"
        role = "👑" if u["user_id"] == ADMIN_ID else ("💎" if u["status"] == "blogger" else "👤")
        until = u.get("subscription_until", 0)
        now = int(time.time())
        sub_info = ""
        if u["status"] == "blogger" and until > now:
            sub_info = f" | Подписка до: {time.strftime('%d.%m.%Y', time.localtime(until))}"
        users_list += (
            f"{role} <b>{username}</b> (ID: <code>{u['user_id']}</code>)\n"
            f"   📋 Статус: {u['status']} | 📊 Генераций: {u['generations_left']}{sub_info}\n\n"
        )

    if total > 10:
        users_list += f"... и ещё {total - 10} пользователей"

    users_text = (
        "👥 <b>Статистика пользователей</b>\n\n"
        f"📈 Всего пользователей: <b>{total}</b>\n"
        f"👑 Админов: {admin_count}\n"
        f"💎 Премиум: {premium_count}\n"
        f"👤 Бесплатных: {free_count}\n\n"
        "<b>Последние пользователи:</b>\n\n"
        f"{users_list}"
    )

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔙 Назад", callback_data="balance")],
        ]
    )

    try:
        await callback.message.edit_text(users_text, reply_markup=keyboard)
    except Exception:
        pass


@router.callback_query(F.data == "write_post")
async def cb_write_post(callback: CallbackQuery):
    await callback.answer()

    await callback.message.answer(
        "🚀 <b>Напиши пост!</b>\n\n"
        "Просто отправь мне тему, тезисы или наброски текста, и я сразу создам красивый пост для твоего Telegram-канала.\n\n"
        "Пример: «Напиши пост про обновление Python 3.14, упомяни прирост скорости на 20%»",
        reply_markup=get_main_keyboard(callback.from_user.id),
    )


def _parse_post_id(data: str) -> int | None:
    try:
        return int(data.split(":")[1])
    except (IndexError, ValueError):
        return None


@router.message(Command("history"))
async def cmd_history(message: Message):
    await get_or_create_user(message.from_user.id, message.from_user.username)
    text, keyboard = await _build_history(message.from_user.id, 0)
    await message.answer(text, reply_markup=keyboard)


@router.callback_query(F.data == "history")
async def cb_history(callback: CallbackQuery):
    await callback.answer()
    text, keyboard = await _build_history(callback.from_user.id, 0)
    try:
        await callback.message.edit_text(text, reply_markup=keyboard)
    except Exception:
        pass


@router.callback_query(F.data.startswith("hist_page:"))
async def cb_history_page(callback: CallbackQuery):
    try:
        page = int(callback.data.split(":")[1])
    except (IndexError, ValueError):
        page = 0

    await callback.answer()
    text, keyboard = await _build_history(callback.from_user.id, page)
    try:
        await callback.message.edit_text(text, reply_markup=keyboard)
    except Exception:
        pass


@router.callback_query(F.data.startswith("hist_view:"))
async def cb_history_view(callback: CallbackQuery):
    post_id = _parse_post_id(callback.data)
    await callback.answer()
    if post_id is None:
        return

    post = await get_post(post_id)
    if post is None or post["user_id"] != callback.from_user.id:
        await callback.message.answer("⚠️ Пост не найден.")
        return

    markdown_post = prepare_post_text(post["post_text"])
    await callback.message.answer(
        markdown_post,
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=get_post_actions_keyboard(post_id, markdown_post),
    )


async def _regenerate_post(
    callback: CallbackQuery,
    post_id: int,
    mode: str,
    tone_key: str | None = None,
) -> None:
    """Очередь и кулдаун поверх _regenerate_post_locked."""
    user_lock = _get_user_generation_lock(callback.from_user.id)
    if user_lock.locked():
        await callback.message.answer(
            "⏳ <b>Ваш запрос уже в очереди.</b>\n"
            "Дождитесь завершения текущей переделки."
        )

    async with _user_generation_slot(callback.from_user.id) as remaining:
        if remaining > 0:
            await callback.message.answer(
                f"⏳ <b>Кулдаун:</b> подождите ещё {remaining} сек. перед следующей генерацией."
            )
            return
        await _regenerate_post_locked(callback, post_id, mode, tone_key)


async def _regenerate_post_locked(
    callback: CallbackQuery,
    post_id: int,
    mode: str,
    tone_key: str | None = None,
) -> None:
    """Переделывает сохранённый пост. Генерация за правку не списывается."""
    post = await get_post(post_id)

    if post is None or post["user_id"] != callback.from_user.id:
        await callback.message.answer("⚠️ Пост не найден.")
        return

    if post["edits_count"] >= MAX_POST_EDITS:
        await callback.message.answer(
            f"⛔ Лимит правок для этого поста исчерпан ({MAX_POST_EDITS}).\n"
            "Отправьте новую тему, чтобы создать новый пост."
        )
        return

    is_free = callback.from_user.id != ADMIN_ID and not await has_active_subscription(
        callback.from_user.id
    )

    if mode == "another":
        model_prompt = (
            "Создай другой вариант поста на эту же тему: другой заголовок, "
            "заход и подачу, но сохрани факты и смысл запроса.\n\n"
            f"Запрос пользователя:\n{post['prompt']}"
        )
    elif mode == "shorter":
        model_prompt = (
            "Сократи пост ниже примерно на 40%: убери второстепенное, сохрани главную мысль, "
            "структуру, Markdown-разметку и призыв к действию. Целевая длина — 500–900 символов.\n\n"
            f"Пост:\n{strip_html_text(post['post_text'])}"
        )
    elif mode == "longer":
        model_prompt = (
            "Расширь пост ниже: добавь подробности, примеры и пошаговые детали без повторов. "
            "Сохрани структуру, Markdown-разметку и призыв к действию. Целевая длина — 1800–2500 символов.\n\n"
            f"Пост:\n{strip_html_text(post['post_text'])}"
        )
    elif mode == "tone":
        _label, tone_description = POST_TONES.get(tone_key or "friendly", POST_TONES["friendly"])
        model_prompt = (
            f"Перепиши пост ниже в другом тоне: {tone_description}. Сохрани факты, структуру, "
            "Markdown-разметку и призыв к действию, а формулировки адаптируй под новый тон.\n\n"
            f"Пост:\n{strip_html_text(post['post_text'])}"
        )
    else:
        return

    waiting_msg = await callback.message.answer(
        "⏳ <b>Переделываю пост...</b>\n"
        "Правка не списывает генерацию и может занять до 40 секунд."
    )

    try:
        raw_post = await _generate_with_model(model_prompt)
        new_post = _with_footer(prepare_post_text(raw_post), is_free)
    except Exception as e:
        try:
            await waiting_msg.delete()
        except Exception:
            pass
        await callback.message.answer(
            "⚠️ Ошибка генерации. Попробуйте позже.",
            reply_markup=get_main_keyboard(callback.from_user.id),
        )
        print(f"Ошибка переделки поста: {e}")
        return

    await update_post_text(post_id, new_post)

    try:
        await waiting_msg.delete()
    except Exception:
        pass

    await callback.message.answer(
        new_post,
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=get_post_actions_keyboard(post_id, new_post),
    )


@router.callback_query(F.data.startswith("post_another:"))
async def cb_post_another(callback: CallbackQuery):
    post_id = _parse_post_id(callback.data)
    await callback.answer()
    if post_id is None:
        return
    await _regenerate_post(callback, post_id, "another")


@router.callback_query(F.data.startswith("post_shorter:"))
async def cb_post_shorter(callback: CallbackQuery):
    post_id = _parse_post_id(callback.data)
    await callback.answer()
    if post_id is None:
        return
    await _regenerate_post(callback, post_id, "shorter")


@router.callback_query(F.data.startswith("post_longer:"))
async def cb_post_longer(callback: CallbackQuery):
    post_id = _parse_post_id(callback.data)
    await callback.answer()
    if post_id is None:
        return
    await _regenerate_post(callback, post_id, "longer")


@router.callback_query(F.data.startswith("post_tone:"))
async def cb_post_tone(callback: CallbackQuery):
    parts = callback.data.split(":")
    post_id = _parse_post_id(callback.data)
    tone_key = parts[2] if len(parts) > 2 else None
    await callback.answer()
    if post_id is None:
        return
    await _regenerate_post(callback, post_id, "tone", tone_key)


@router.callback_query(F.data.startswith("post_tones:"))
async def cb_post_tones(callback: CallbackQuery):
    post_id = _parse_post_id(callback.data)
    await callback.answer()
    if post_id is None:
        return

    post = await get_post(post_id)
    if post is None or post["user_id"] != callback.from_user.id:
        await callback.message.answer("⚠️ Пост не найден.")
        return

    try:
        await callback.message.edit_reply_markup(reply_markup=get_post_tones_keyboard(post_id))
    except Exception:
        pass


@router.callback_query(F.data.startswith("post_back:"))
async def cb_post_back(callback: CallbackQuery):
    post_id = _parse_post_id(callback.data)
    await callback.answer()
    if post_id is None:
        return

    post = await get_post(post_id)
    if post is None or post["user_id"] != callback.from_user.id:
        return

    try:
        await callback.message.edit_reply_markup(
            reply_markup=get_post_actions_keyboard(post_id, post["post_text"])
        )
    except Exception:
        pass


@router.callback_query(F.data.startswith("post_download:"))
async def cb_post_download(callback: CallbackQuery):
    post_id = _parse_post_id(callback.data)
    await callback.answer()
    if post_id is None:
        return

    post = await get_post(post_id)
    if post is None or post["user_id"] != callback.from_user.id:
        await callback.message.answer("⚠️ Пост не найден.")
        return

    plain_text = strip_html_text(post["post_text"])
    await callback.message.answer_document(
        BufferedInputFile(plain_text.encode("utf-8"), filename=f"post_{post_id}.txt"),
        caption="📄 Готовый пост в обычном тексте",
    )


async def _create_post_for_message(message: Message, user: dict, is_free: bool) -> None:

    waiting_msg = await message.answer(
        "⏳ <b>Генерирую пост...</b>\n"
        "Подождите, это может занять до 40 секунд."
    )

    start_time = time.time()

    try:
        generated_post = _with_footer(
            prepare_post_text(await _generate_with_model(message.text)),
            is_free,
        )

        generation_time = round(time.time() - start_time, 1)

        post_id = await save_post(message.from_user.id, message.text, generated_post)

        await message.answer(
            generated_post,
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=get_post_actions_keyboard(post_id, generated_post),
        )
        await reduce_generation(message.from_user.id)

        try:
            referrer_id = await claim_referral_reward(message.from_user.id)
            if referrer_id:
                await add_generations(referrer_id, 1)
                await add_generations(message.from_user.id, 1)
                try:
                    invited_name = (
                        f"@{message.from_user.username}"
                        if message.from_user.username
                        else "новый пользователь"
                    )
                    await message.bot.send_message(
                        referrer_id,
                        f"🎉 <b>+1 генерация!</b>\n"
                        f"Пользователь {invited_name} сделал первую генерацию по вашей ссылке.",
                    )
                except Exception:
                    pass
        except Exception as e:
            print(f"Ошибка реферального бонуса: {e}")

        try:
            await waiting_msg.delete()
        except Exception:
            pass

        char_count = len(generated_post)
        word_count = len(generated_post.split())
        paragraph_count = generated_post.count('\n\n') + 1
        reading_time = max(1, round(char_count / 1000))

        updated_user = await get_or_create_user(message.from_user.id, message.from_user.username)
        remaining = updated_user["generations_left"]

        if message.from_user.id == ADMIN_ID:
            limit_text = "Безлимитно (админ)"
        elif updated_user.get("status") == "blogger":
            limit_text = f"{remaining} из 10 в сутки"
        else:
            limit_text = f"{remaining} из 1 в сутки"

        stats_text = (
            "━━━━━━━━━━━━━━━━━━━━\n"
            "📊 <b>Характеристики поста:</b>\n"
            f"📝 Символов: {char_count}\n"
            f"🔤 Слов: {word_count}\n"
            f"📄 Абзацев: {paragraph_count}\n"
            f"⏱ Время чтения: ~{reading_time} мин.\n"
            f"⚡ Время генерации: {generation_time} сек.\n"
            f"🔄 Осталось генераций: {limit_text}\n"
            "━━━━━━━━━━━━━━━━━━━━"
        )
        await message.answer(stats_text, reply_markup=get_main_keyboard(message.from_user.id))

    except Exception as e:
        try:
            await waiting_msg.delete()
        except Exception:
            pass

        await message.answer("⚠️ Ошибка генерации. Попробуйте позже.", reply_markup=get_main_keyboard(message.from_user.id))
        print(f"Ошибка генерации: {e}")


@router.message(F.text)
async def handle_generate_post(message: Message):
    user = await get_or_create_user(message.from_user.id, message.from_user.username)

    # Сбрасываем дневные лимиты если наступил новый день
    await check_and_reset_daily_limits(message.from_user.id)

    # Обновляем данные пользователя после сброса
    user = await get_or_create_user(message.from_user.id, message.from_user.username)

    # Проверяем доступ: админ — безлимит, подписчик — по генерациям, бесплатный — 1 в день
    if message.from_user.id != ADMIN_ID:
        has_sub = await has_active_subscription(message.from_user.id)
        if not has_sub and user["generations_left"] <= 0:
            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="💎 Купить подписку (Stars)", callback_data="subscribe_stars")],
                ]
            )
            await message.answer(
                "🚫 <b>У вас закончились генерации на сегодня!</b>\n\n"
                "Ваш лимит: 1 генерация в сутки.\n"
                "Оформите подписку, чтобы получать 10 генераций в день.",
                reply_markup=keyboard,
            )
            return

    is_free = message.from_user.id != ADMIN_ID and not await has_active_subscription(
        message.from_user.id
    )

    user_lock = _get_user_generation_lock(message.from_user.id)
    if user_lock.locked():
        await message.answer(
            "⏳ <b>Ваш запрос уже в очереди.</b>\n"
            "Дождитесь завершения текущей генерации."
        )

    async with _user_generation_slot(message.from_user.id) as remaining:
        if remaining > 0:
            await message.answer(
                f"⏳ <b>Кулдаун:</b> подождите ещё {remaining} сек. перед следующей генерацией."
            )
            return
        await _create_post_for_message(message, user, is_free)