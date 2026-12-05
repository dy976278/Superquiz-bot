import logging
import time
from typing import Dict

from telegram import Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

import config
from database import db

logger = logging.getLogger("QuizBotMiddleware")

# Per-user timestamps for anti-spam cooldowns
_LAST_COMMAND_TS: Dict[int, float] = {}
_LAST_CALLBACK_TS: Dict[int, float] = {}
_LAST_DENIED_NOTICE_TS: Dict[int, float] = {}

COMMAND_COOLDOWN_SEC: float = 0.85
CALLBACK_COOLDOWN_SEC: float = 0.25
DENIED_NOTICE_COOLDOWN_SEC: float = 15.0


def _cleanup_stale_entries(now: float) -> None:
    if len(_LAST_COMMAND_TS) > 10_000:
        cutoff = now - 60.0
        for uid in [k for k, v in _LAST_COMMAND_TS.items() if v < cutoff]:
            _LAST_COMMAND_TS.pop(uid, None)
    if len(_LAST_CALLBACK_TS) > 10_000:
        cutoff = now - 60.0
        for uid in [k for k, v in _LAST_CALLBACK_TS.items() if v < cutoff]:
            _LAST_CALLBACK_TS.pop(uid, None)
    if len(_LAST_DENIED_NOTICE_TS) > 5_000:
        cutoff = now - 120.0
        for uid in [k for k, v in _LAST_DENIED_NOTICE_TS.items() if v < cutoff]:
            _LAST_DENIED_NOTICE_TS.pop(uid, None)


async def global_gatekeeper_and_ratelimit(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    user = update.effective_user
    if not user:
        return

    user_id = int(user.id)
    now = time.monotonic()
    _cleanup_stale_entries(now)

    # Admin bypasses both whitelist gatekeeper and anti-spam cooldowns
    if user_id == config.ADMIN_ID and config.ADMIN_ID != 0:
        return

    # 1. Anti-Spam Rate Limiter
    if update.callback_query is not None:
        # Allow instant answers on live quiz buttons (`qz_ans:`), throttle rapid UI spam
        cb_data = update.callback_query.data or ""
        if not cb_data.startswith("qz_ans:"):
            last_cb = _LAST_CALLBACK_TS.get(user_id, 0.0)
            if now - last_cb < CALLBACK_COOLDOWN_SEC:
                try:
                    await update.callback_query.answer(
                        "⏳ Please slow down slightly.", show_alert=False
                    )
                except TelegramError:
                    pass
                raise ApplicationHandlerStop()
            _LAST_CALLBACK_TS[user_id] = now
    elif update.message is not None:
        text = update.message.text or ""
        if text.startswith("/"):
            last_cmd = _LAST_COMMAND_TS.get(user_id, 0.0)
            if now - last_cmd < COMMAND_COOLDOWN_SEC:
                raise ApplicationHandlerStop()
            _LAST_COMMAND_TS[user_id] = now

    # 2. Whitelist Gatekeeper (when ALLOWED_USERS_ONLY=true)
    if config.ALLOWED_USERS_ONLY:
        is_allowed = await db.is_user_authorized(user_id)
        if not is_allowed:
            chat = update.effective_chat
            is_private = bool(chat and chat.type == "private")
            is_command = bool(
                update.message
                and update.message.text
                and update.message.text.startswith("/")
            )
            is_callback = update.callback_query is not None

            if is_callback and update.callback_query is not None:
                try:
                    await update.callback_query.answer(
                        f"⛔ Access Denied! Your User ID: {user_id}",
                        show_alert=True,
                    )
                except TelegramError:
                    pass
            elif is_private or is_command:
                last_notice = _LAST_DENIED_NOTICE_TS.get(user_id, 0.0)
                if now - last_notice >= DENIED_NOTICE_COOLDOWN_SEC and update.message is not None:
                    _LAST_DENIED_NOTICE_TS[user_id] = now
                    try:
                        await update.message.reply_text(
                            "⛔ <b>Access Denied — Private Bot</b>\n"
                            "This bot is currently restricted to approved users only.\n\n"
                            f"🆔 <b>Your User ID:</b> <code>{user_id}</code>\n"
                            "Share this ID with the administrator to request access.",
                            parse_mode=ParseMode.HTML,
                        )
                    except TelegramError:
                        pass

            raise ApplicationHandlerStop()


def register_middleware(application: Application) -> None:
    # Run in group=-100 so it executes before all command, conversation, and callback handlers
    application.add_handler(
        TypeHandler(Update, global_gatekeeper_and_ratelimit),
        group=-100,
    )
