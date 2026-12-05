import asyncio
import html
import logging
import signal
import traceback
from typing import Any, List

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
    WebAppInfo,
)
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    Defaults,
)
import uvicorn

import config
import database
from database import db
import handlers_admin
import handlers_creator
import middleware
import quiz_engine
import web_server

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("QuizBotMain")


def _esc(val: Any) -> str:
    return html.escape(str(val or ""))


def _webapp_button(label: str, quiz_id: str) -> InlineKeyboardButton | None:
    if not config.RENDER_URL:
        return None
    url = f"{config.RENDER_URL}/webapp?quiz_id={quiz_id.strip().upper()}"
    return InlineKeyboardButton(label, web_app=WebAppInfo(url=url))


# =============================================================================
# /start (WITH DEEP-LINK SUPPORT /start quiz_<QUIZ_ID>) & /help COMMANDS
# =============================================================================


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return

    await db.upsert_user(
        user_id=user.id,
        name=user.full_name,
        username=user.username or "",
    )

    # Handle deep-link parameter: /start quiz_<QUIZ_ID>
    if context.args:
        arg = context.args[0].strip()
        if arg.lower().startswith("quiz_"):
            quiz_id = arg[5:].strip().upper()
            quiz_doc = await db.get_quiz(quiz_id)
            if not quiz_doc:
                await message.reply_text(
                    f"❌ Quiz <code>{_esc(quiz_id)}</code> not found or has been removed.",
                    parse_mode=ParseMode.HTML,
                )
                return

            q_count = len(quiz_doc.get("questions", []))
            timer_sec = int(quiz_doc.get("timer", 30))
            neg_mark = float(quiz_doc.get("negative_marking", 0.0))
            neg_str = f"-{neg_mark:.2f}" if neg_mark > 0 else "None (0)"

            rows: List[List[InlineKeyboardButton]] = []
            wa_btn = _webapp_button("🖥️ Open CBT WebApp (Exam / Practice)", quiz_id)
            if wa_btn:
                rows.append([wa_btn])

            bot_username = (context.bot.username or "").strip()
            if bot_username:
                rows.append(
                    [
                        InlineKeyboardButton(
                            "👥 Launch Live in a Group",
                            url=f"https://t.me/{bot_username}?startgroup=quiz_{quiz_id}",
                        )
                    ]
                )
            rows.append(
                [
                    InlineKeyboardButton(
                        "📄 Export Branded PDF",
                        callback_data=f"cr_pdf:{quiz_id}",
                    ),
                    InlineKeyboardButton(
                        "🌐 Explore More Quizzes",
                        callback_data="cr_explore:0",
                    ),
                ]
            )

            detail_text = (
                f"📘 <b>{_esc(quiz_doc['title'])}</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"🆔 <b>Quiz ID:</b> <code>{_esc(quiz_id)}</code>\n"
                f"📚 <b>Topic:</b> {_esc(quiz_doc.get('topic', 'General'))}\n"
                f"❓ <b>Questions:</b> {q_count}\n"
                f"⏱ <b>Timer per Question:</b> {timer_sec}s\n"
                f"➖ <b>Negative Marking:</b> {neg_str}\n\n"
                f"💡 <i>To play live with friends in any group, add me to the group and send:</i>\n"
                f"<code>/launch {_esc(quiz_id)}</code>"
            )
            await message.reply_text(
                detail_text,
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(rows),
            )
            return

    # Standard Bilingual Welcome / Onboarding Screen
    first_name = _esc(user.first_name or "Aspirant")
    rows = [
        [
            InlineKeyboardButton("✨ Create New Quiz", callback_data="cr_menu:create"),
            InlineKeyboardButton("🌐 Explore Public Quizzes", callback_data="cr_explore:0"),
        ],
        [
            InlineKeyboardButton("📂 My Quizzes", callback_data="cr_my:0"),
            InlineKeyboardButton("📊 My Performance Stats", callback_data="cr_stats"),
        ],
    ]

    if config.RENDER_URL:
        recent_public = await db.list_quizzes(public_only=True, limit=1)
        if recent_public:
            sample_qid = recent_public[0]["quiz_id"]
            wa_btn = _webapp_button(
                f"🖥️ Open CBT WebApp ({sample_qid})",
                sample_qid,
            )
            if wa_btn:
                rows.append([wa_btn])

    if user.id == config.ADMIN_ID and config.ADMIN_ID != 0:
        rows.append(
            [
                InlineKeyboardButton("🛡️ Super Admin Panel", callback_data="adm:home"),
            ]
        )

    welcome_text = (
        f"🙏 <b>नमस्ते {first_name}! Welcome to AI CBT Quiz & Live Arena Bot</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "🇮🇳 <b>SSC • BPSC • Bihar STET • UPSC • Railway • NEET • Banking</b>\n\n"
        "🚀 <b>What You Can Do / मुख्य विशेषताएँ:</b>\n"
        "• ✨ <b>5-Way Quiz Builder (/create):</b> AI Exam Generator, Bulk Text Paste, CSV/Excel Upload, PDF (Digital + Scanned OCR), & Photo/Book OCR.\n"
        "• 🎮 <b>4 Live Group Game Modes (/launch):</b> Normal Mode, 💀 1-Strike Sudden Death, ❤️❤️❤️ 3-Lifeline Survival, & ⚡ Fastest Finger First.\n"
        "• 🖥️ <b>Authentic SSC/Railway CBT WebApp:</b> Live countdown timer, TCS-style color palette, negative marking & instant Practice Mode.\n"
        "• 📄 <b>Branded PDF & Certificates:</b> Hindi + English PDFs with custom watermark/logo, Gold/Silver/Bronze winner certificates & visual scorecards.\n\n"
        "👇 <b>Choose an action below to get started:</b>"
    )

    await message.reply_text(
        welcome_text,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if not message:
        return

    admin_section = ""
    if user and user.id == config.ADMIN_ID and config.ADMIN_ID != 0:
        admin_section = (
            "\n\n🛡️ <b>Admin Commands:</b>\n"
            "• <code>/admin</code> — Live stats, broadcast & backup panel\n"
            "• <code>/broadcast</code> — Broadcast message to all users\n"
            "• <code>/backup</code> — Export full JSON DB backup\n"
            "• <code>/restore</code> — Restore DB from JSON backup\n"
            "• <code>/allow &lt;id&gt;</code> / <code>/disallow &lt;id&gt;</code> / <code>/allowedlist</code>"
        )

    help_text = (
        "📖 <b>HELP & COMMAND GUIDE / सहायता मार्गदर्शिका</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "<b>1️⃣ Quiz Creation & Management:</b>\n"
        "• <code>/create</code> — Create a quiz via AI, Text, CSV/XLSX, PDF, or Photo OCR\n"
        "• <code>/myquizzes</code> — View, edit, export PDF, or share your quizzes\n"
        "• <code>/explore</code> — Browse public exam quizzes & open in CBT WebApp\n"
        "• <code>/cancel</code> — Cancel any active creation wizard\n\n"
        "<b>2️⃣ Live Group Multiplayer Arena:</b>\n"
        "• Add this bot to any Telegram Group\n"
        "• Run <code>/launch &lt;QUIZ_ID&gt;</code> (e.g. <code>/launch QZ1045</code>)\n"
        "• Host picks Normal, Sudden Death, 3-Lifeline Survival, or Fastest Finger First\n\n"
        "<b>3️⃣ CBT WebApp (Exam & Practice):</b>\n"
        "• Open any quiz via its <b>Open CBT WebApp</b> button for full SSC/Railway CBT timer, palette, negative marking, and bilingual explanations."
        f"{admin_section}"
    )

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✨ Create Quiz (/create)", callback_data="cr_menu:create"),
                InlineKeyboardButton("🌐 Explore (/explore)", callback_data="cr_explore:0"),
            ]
        ]
    )

    await message.reply_text(
        help_text,
        parse_mode=ParseMode.HTML,
        reply_markup=keyboard,
    )


# =============================================================================
# GLOBAL ERROR HANDLER
# =============================================================================


async def global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    err = context.error
    tb_str = "".join(traceback.format_exception(type(err), err, err.__traceback__)) if err else "Unknown error"
    logger.error(f"Unhandled exception while processing update:\n{tb_str}")

    if isinstance(update, Update):
        try:
            if update.callback_query:
                await update.callback_query.answer(
                    "⚠️ An unexpected error occurred. Please try again.",
                    show_alert=False,
                )
            elif update.effective_message:
                await update.effective_message.reply_text(
                    "⚠️ Something went wrong while processing your request. Please try again.",
                    parse_mode=ParseMode.HTML,
                )
        except TelegramError:
            pass


# =============================================================================
# TELEGRAM APPLICATION BUILDER
# =============================================================================


def build_telegram_application() -> Application:
    if not config.BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing! Set BOT_TOKEN in environment variables.")

    defaults = Defaults(parse_mode=ParseMode.HTML)
    application = (
        Application.builder()
        .token(config.BOT_TOKEN)
        .defaults(defaults)
        .concurrent_updates(True)
        .build()
    )

    # 1. Register Global Whitelist Gatekeeper & Anti-Spam Middleware (group=-100)
    middleware.register_middleware(application)

    # 2. Register Core Onboarding & Help Commands
    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("help", cmd_help))

    # 3. Register Creator, Live Quiz Engine, and Admin Handlers
    handlers_creator.register_creator_handlers(application)
    quiz_engine.register_quiz_engine_handlers(application)
    handlers_admin.register_admin_handlers(application)

    # 4. Register Global Error Handler
    application.add_error_handler(global_error_handler)

    return application


async def _configure_bot_commands(application: Application) -> None:
    commands = [
        BotCommand("start", "Start bot & open main dashboard"),
        BotCommand("create", "Create quiz (AI / Text / PDF / Excel / Image OCR)"),
        BotCommand("explore", "Browse public quizzes & open CBT WebApp"),
        BotCommand("myquizzes", "Manage your created quizzes & export PDF"),
        BotCommand("launch", "Launch live multiplayer quiz in a group"),
        BotCommand("help", "Show usage guide & commands"),
        BotCommand("cancel", "Cancel active creation flow"),
    ]
    try:
        await application.bot.set_my_commands(commands)
    except TelegramError as exc:
        logger.warning(f"Could not set bot command menu: {exc}")


# =============================================================================
# UNIFIED ASYNC ENTRYPOINT (UVICORN + TELEGRAM BOT POLLING + KEEP-ALIVE)
# =============================================================================


async def run_services() -> None:
    # 1. Ensure Devanagari fonts & initialize database
    config.ensure_fonts()
    if hasattr(database, "init_db"):
        await database.init_db()
    else:
        await db.connect()

    # 2. Build & initialize Telegram Application
    tg_app = build_telegram_application()
    await tg_app.initialize()
    await _configure_bot_commands(tg_app)
    await tg_app.start()

    if tg_app.updater is None:
        raise RuntimeError("Telegram Application Updater failed to initialize.")

    await tg_app.updater.start_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
    )
    logger.info("Telegram Bot polling started successfully.")

    # 3. Configure Uvicorn server hosting FastAPI app on 0.0.0.0:$PORT
    uvicorn_config = uvicorn.Config(
        app=web_server.app,
        host="0.0.0.0",
        port=config.PORT,
        log_level="info",
        loop="asyncio",
    )
    server = uvicorn.Server(uvicorn_config)

    stop_event = asyncio.Event()

    def _handle_shutdown_signal() -> None:
        logger.info("Shutdown signal received; stopping services gracefully...")
        server.should_exit = True
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _handle_shutdown_signal)
        except NotImplementedError:
            pass

    pinger_task = asyncio.create_task(web_server.keep_alive_pinger())

    try:
        logger.info(f"Starting FastAPI + CBT WebApp server on 0.0.0.0:{config.PORT}...")
        await asyncio.gather(
            server.serve(),
            pinger_task,
        )
    finally:
        logger.info("Shutting down background tasks, Telegram Bot, and Database...")
        if not pinger_task.done():
            pinger_task.cancel()
            try:
                await pinger_task
            except asyncio.CancelledError:
                pass

        for chat_id, session in list(quiz_engine.ACTIVE_SESSIONS.items()):
            task = session.get("task")
            if task and not task.done():
                task.cancel()
            await db.delete_session(chat_id)
        quiz_engine.ACTIVE_SESSIONS.clear()

        if tg_app.updater and tg_app.updater.running:
            await tg_app.updater.stop()
        await tg_app.stop()
        await tg_app.shutdown()
        await db.close()
        logger.info("All services stopped cleanly.")


if __name__ == "__main__":
    try:
        asyncio.run(run_services())
    except KeyboardInterrupt:
        pass
