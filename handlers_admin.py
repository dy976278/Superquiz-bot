import asyncio
from datetime import datetime, timezone
import html
import io
import json
import logging
from typing import Any, Dict, List

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

import config
from database import db
import quiz_engine

logger = logging.getLogger("QuizBotAdminHandlers")

# Conversation states for Broadcast and JSON Restore
STATE_BROADCAST_INPUT = 901
STATE_RESTORE_FILE = 902


def _is_admin(user_id: int | None) -> bool:
    return bool(user_id and config.ADMIN_ID and int(user_id) == int(config.ADMIN_ID))


def _esc(val: Any) -> str:
    return html.escape(str(val or ""))


def _build_admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📊 Live Bot Stats", callback_data="adm:stats"),
                InlineKeyboardButton("👥 Whitelist Info", callback_data="adm:whitelist"),
            ],
            [
                InlineKeyboardButton("📢 Broadcast Message", callback_data="adm:broadcast"),
                InlineKeyboardButton("💾 JSON Backup", callback_data="adm:backup"),
            ],
            [
                InlineKeyboardButton("♻️ Restore JSON (/restore)", callback_data="adm:restore_hint"),
                InlineKeyboardButton("🔄 Refresh Panel", callback_data="adm:home"),
            ],
        ]
    )


async def _render_stats_text() -> str:
    users = await db.list_users(limit=100_000)
    quizzes = await db.list_quizzes(limit=100_000)
    public_quizzes = sum(1 for q in quizzes if q.get("is_public", True))
    total_questions = sum(len(q.get("questions", [])) for q in quizzes)
    active_sessions = len(quiz_engine.ACTIVE_SESSIONS)
    db_backend = "MongoDB Atlas (Motor Async)" if db.use_mongo else "SQLite Local Fallback"
    gate_mode = "Whitelist Only (Restricted)" if config.ALLOWED_USERS_ONLY else "Open to All Users"

    return (
        "🛡️ <b>SUPER ADMIN CONTROL PANEL</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🗄 <b>Database:</b> <code>{_esc(db_backend)}</code>\n"
        f"🔐 <b>Access Mode:</b> <code>{_esc(gate_mode)}</code>\n\n"
        "📊 <b>LIVE SYSTEM METRICS</b>\n"
        f"• 👤 <b>Total Registered Users:</b> <code>{len(users)}</code>\n"
        f"• 📚 <b>Total Quizzes:</b> <code>{len(quizzes)}</code>\n"
        f"• 🌐 <b>Public Quizzes:</b> <code>{public_quizzes}</code>\n"
        f"• ❓ <b>Total Questions Bank:</b> <code>{total_questions}</code>\n"
        f"• 🎮 <b>Active Group Sessions:</b> <code>{active_sessions}</code>"
    )


# =============================================================================
# 1. /admin COMMAND & INLINE PANEL CALLBACKS
# =============================================================================


async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if not user or not message or not _is_admin(user.id):
        return

    text = await _render_stats_text()
    await message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=_build_admin_keyboard(),
    )


async def admin_panel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not query.data:
        return

    if not _is_admin(user.id):
        await query.answer("⛔ Restricted to Bot Administrator.", show_alert=True)
        return

    action = query.data.split(":", 1)[1]

    if action in ("stats", "home"):
        await query.answer("Stats refreshed!")
        text = await _render_stats_text()
        try:
            await query.edit_message_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=_build_admin_keyboard(),
            )
        except BadRequest:
            pass

    elif action == "whitelist":
        await query.answer()
        users = await db.list_users(limit=100_000)
        db_allowed = [u for u in users if u.get("is_allowed")]
        env_allowed = sorted(set(config.ALLOWED_USERS))

        lines = [
            "👥 <b>WHITELIST & ACCESS CONTROL</b>",
            "━━━━━━━━━━━━━━━━━━━━",
            f"🔐 <b>ALLOWED_USERS_ONLY:</b> <code>{config.ALLOWED_USERS_ONLY}</code>",
            f"👑 <b>Admin ID:</b> <code>{config.ADMIN_ID}</code>",
            f"⚙️ <b>Env Static IDs:</b> <code>{', '.join(map(str, env_allowed)) or 'None'}</code>",
            f"✅ <b>DB Approved Users ({len(db_allowed)}):</b>",
        ]
        for u in db_allowed[:30]:
            lines.append(
                f"  • <code>{u['user_id']}</code> — {_esc(u.get('name', 'User'))}"
            )
        if len(db_allowed) > 30:
            lines.append(f"  <i>...and {len(db_allowed) - 30} more</i>")

        lines.append("\n<b>Commands:</b>")
        lines.append("• <code>/allow &lt;user_id&gt;</code> — Grant access")
        lines.append("• <code>/disallow &lt;user_id&gt;</code> — Revoke access")
        lines.append("• <code>/allowedlist</code> — Full approved list")

        try:
            await query.edit_message_text(
                "\n".join(lines),
                parse_mode=ParseMode.HTML,
                reply_markup=_build_admin_keyboard(),
            )
        except BadRequest:
            pass

    elif action == "backup":
        await query.answer("Generating full JSON backup...")
        await _send_json_backup(update, context)

    elif action == "restore_hint":
        await query.answer()
        await query.message.reply_text(
            "♻️ <b>Database JSON Restore</b>\n"
            "Send <code>/restore</code> and upload your <code>.json</code> backup file to restore all users, quizzes, and Quiz IDs atomically.",
            parse_mode=ParseMode.HTML,
        )


# =============================================================================
# 2. ONE-CLICK JSON BACKUP & /restore CONVERSATION
# =============================================================================


async def _send_json_backup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if not chat:
        return

    try:
        backup_data = await db.export_full_backup()
        raw_bytes = json.dumps(backup_data, ensure_ascii=False, indent=2).encode("utf-8")
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        filename = f"quizbot_backup_{ts}.json"
        counts = backup_data.get("counts", {})

        caption = (
            "💾 <b>FULL DATABASE JSON BACKUP</b>\n"
            f"• 👤 Users: <code>{counts.get('users', 0)}</code>\n"
            f"• 📚 Quizzes: <code>{counts.get('quizzes', 0)}</code>\n"
            f"• 🏆 Leaderboard Records: <code>{counts.get('leaderboard', 0)}</code>\n"
            f"• 🕒 Exported: <code>{backup_data.get('exported_at', '')}</code>"
        )
        await context.bot.send_document(
            chat_id=chat.id,
            document=InputFile(io.BytesIO(raw_bytes), filename=filename),
            caption=caption,
            parse_mode=ParseMode.HTML,
        )
    except Exception as exc:
        logger.exception(f"JSON Backup export failed: {exc}")
        await context.bot.send_message(
            chat_id=chat.id,
            text=f"❌ <b>Backup Failed:</b> <code>{_esc(exc)}</code>",
            parse_mode=ParseMode.HTML,
        )


async def cmd_backup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not _is_admin(user.id):
        return
    await _send_json_backup(update, context)


async def cmd_restore_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    message = update.effective_message
    if not user or not message or not _is_admin(user.id):
        return ConversationHandler.END

    await message.reply_text(
        "♻️ <b>Atomic JSON Backup Restore</b>\n"
        "Upload the <code>.json</code> backup file generated by this bot.\n"
        "All existing Quiz IDs (e.g. <code>QZ1045</code>), questions, users, and scores will be restored cleanly.\n\n"
        "Send /cancel to abort.",
        parse_mode=ParseMode.HTML,
    )
    return STATE_RESTORE_FILE


async def handle_restore_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    message = update.effective_message
    if not user or not message or not _is_admin(user.id):
        return ConversationHandler.END

    doc = message.document
    if not doc or not (doc.file_name or "").lower().endswith(".json"):
        await message.reply_text(
            "⚠️ Please upload a valid <code>.json</code> backup file, or send /cancel.",
            parse_mode=ParseMode.HTML,
        )
        return STATE_RESTORE_FILE

    status_msg = await message.reply_text("⏳ Validating and restoring database backup...")
    try:
        tg_file = await doc.get_file()
        buf = io.BytesIO()
        await tg_file.download_to_memory(out=buf)
        payload = json.loads(buf.getvalue().decode("utf-8"))

        restored_counts = await db.restore_from_backup(payload, wipe_existing=False)
        await status_msg.edit_text(
            "✅ <b>Database Restore Completed Successfully!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"• 👤 Users Restored: <code>{restored_counts.get('users', 0)}</code>\n"
            f"• 📚 Quizzes Restored (IDs preserved): <code>{restored_counts.get('quizzes', 0)}</code>\n"
            f"• 🏆 Leaderboard Records: <code>{restored_counts.get('leaderboard', 0)}</code>",
            parse_mode=ParseMode.HTML,
        )
    except Exception as exc:
        logger.exception(f"JSON Restore failed: {exc}")
        await status_msg.edit_text(
            f"❌ <b>Restore Failed:</b> <code>{_esc(exc)}</code>",
            parse_mode=ParseMode.HTML,
        )

    return ConversationHandler.END


# =============================================================================
# 3. SAFE BROADCAST SYSTEM (TEXT, PHOTO, OR FORWARDED MESSAGE + RATE-LIMIT SAFE)
# =============================================================================


async def start_broadcast_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not _is_admin(user.id):
        if query:
            await query.answer("⛔ Restricted to Bot Administrator.", show_alert=True)
        return ConversationHandler.END

    await query.answer()
    await query.message.reply_text(
        "📢 <b>SAFE BROADCAST MODE</b>\n"
        "Send or forward the message you want to broadcast to all registered users.\n"
        "Supports <b>Text, Photos, Documents, Polls, or Forwarded Messages</b>.\n\n"
        "Send /cancel to abort.",
        parse_mode=ParseMode.HTML,
    )
    return STATE_BROADCAST_INPUT


async def cmd_broadcast_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    message = update.effective_message
    if not user or not message or not _is_admin(user.id):
        return ConversationHandler.END

    await message.reply_text(
        "📢 <b>SAFE BROADCAST MODE</b>\n"
        "Send or forward the message you want to broadcast to all registered users.\n"
        "Send /cancel to abort.",
        parse_mode=ParseMode.HTML,
    )
    return STATE_BROADCAST_INPUT


async def execute_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    message = update.effective_message
    if not user or not message or not _is_admin(user.id):
        return ConversationHandler.END

    users = await db.list_users(limit=100_000)
    target_ids: List[int] = sorted(
        {int(u["user_id"]) for u in users if int(u.get("user_id", 0)) > 0}
    )

    if not target_ids:
        await message.reply_text("⚠️ No registered users found in database to broadcast.")
        return ConversationHandler.END

    total = len(target_ids)
    progress_msg = await message.reply_text(
        f"📡 <b>Broadcasting to {total} users...</b>\n"
        "Progress: <code>0 / 0</code> | ✅ Sent: <code>0</code> | ❌ Failed/Blocked: <code>0</code>",
        parse_mode=ParseMode.HTML,
    )

    sent_count = 0
    failed_count = 0
    is_forwarded = bool(getattr(message, "forward_origin", None))

    for idx, uid in enumerate(target_ids, start=1):
        delivered = False
        for attempt in range(3):
            try:
                if is_forwarded:
                    await context.bot.forward_message(
                        chat_id=uid,
                        from_chat_id=message.chat_id,
                        message_id=message.message_id,
                    )
                else:
                    await context.bot.copy_message(
                        chat_id=uid,
                        from_chat_id=message.chat_id,
                        message_id=message.message_id,
                    )
                delivered = True
                break
            except RetryAfter as flood:
                wait_sec = float(getattr(flood, "retry_after", 5)) + 1.0
                logger.warning(f"Broadcast flood control hit; sleeping {wait_sec}s...")
                await asyncio.sleep(wait_sec)
            except (Forbidden, BadRequest):
                # User blocked bot or deactivated account
                break
            except TelegramError as exc:
                logger.warning(f"Broadcast error for user {uid}: {exc}")
                await asyncio.sleep(0.5)

        if delivered:
            sent_count += 1
        else:
            failed_count += 1

        # Respect Telegram's ~30 msgs/sec global limit safely (~20 msgs/sec)
        await asyncio.sleep(0.05)

        if idx % 25 == 0 or idx == total:
            try:
                await progress_msg.edit_text(
                    f"📡 <b>Broadcasting in Progress...</b>\n"
                    f"Progress: <code>{idx} / {total}</code>\n"
                    f"✅ Delivered: <code>{sent_count}</code>\n"
                    f"❌ Failed / Blocked: <code>{failed_count}</code>",
                    parse_mode=ParseMode.HTML,
                )
            except TelegramError:
                pass

    await progress_msg.edit_text(
        "✅ <b>Broadcast Completed!</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 Total Targets: <code>{total}</code>\n"
        f"✅ Successfully Delivered: <code>{sent_count}</code>\n"
        f"❌ Failed / Blocked Bot: <code>{failed_count}</code>",
        parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


async def cancel_admin_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.effective_message:
        await update.effective_message.reply_text("❌ Admin operation cancelled.")
    return ConversationHandler.END


# =============================================================================
# 4. WHITELIST MANAGEMENT COMMANDS (/allow, /disallow, /allowedlist)
# =============================================================================


async def cmd_allow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if not user or not message or not _is_admin(user.id):
        return

    if not context.args:
        await message.reply_text(
            "ℹ️ <b>Usage:</b> <code>/allow &lt;user_id&gt;</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    try:
        target_id = int(context.args[0].strip())
    except ValueError:
        await message.reply_text("❌ Invalid User ID. Provide a numeric Telegram User ID.")
        return

    await db.set_user_allowed(target_id, True)
    await message.reply_text(
        f"✅ User <code>{target_id}</code> has been <b>approved</b> for bot access.",
        parse_mode=ParseMode.HTML,
    )

    try:
        await context.bot.send_message(
            chat_id=target_id,
            text="🎉 <b>Access Approved!</b>\nYou have been authorized by the Administrator to use this bot. Send /start to begin!",
            parse_mode=ParseMode.HTML,
        )
    except TelegramError:
        pass


async def cmd_disallow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if not user or not message or not _is_admin(user.id):
        return

    if not context.args:
        await message.reply_text(
            "ℹ️ <b>Usage:</b> <code>/disallow &lt;user_id&gt;</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    try:
        target_id = int(context.args[0].strip())
    except ValueError:
        await message.reply_text("❌ Invalid User ID. Provide a numeric Telegram User ID.")
        return

    if target_id == config.ADMIN_ID:
        await message.reply_text("⚠️ Cannot disallow the primary Administrator.")
        return

    await db.set_user_allowed(target_id, False)
    await message.reply_text(
        f"🚫 Access revoked for User <code>{target_id}</code>.",
        parse_mode=ParseMode.HTML,
    )


async def cmd_allowedlist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if not user or not message or not _is_admin(user.id):
        return

    users = await db.list_users(limit=100_000)
    db_allowed = [u for u in users if u.get("is_allowed")]
    env_allowed = sorted(set(config.ALLOWED_USERS))

    lines = [
        "📋 <b>APPROVED USERS WHITELIST</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"🔐 <b>Whitelist Enforcement:</b> <code>{config.ALLOWED_USERS_ONLY}</code>",
        f"⚙️ <b>Config Static IDs:</b> <code>{', '.join(map(str, env_allowed)) or 'None'}</code>",
        f"🗄 <b>Database Approved ({len(db_allowed)}):</b>",
    ]
    if not db_allowed:
        lines.append("<i>No database-approved users yet.</i>")
    else:
        for idx, u in enumerate(db_allowed[:80], start=1):
            uname = f" (@{u['username']})" if u.get("username") else ""
            lines.append(
                f"{idx}. <code>{u['user_id']}</code> — {_esc(u.get('name', 'User'))}{_esc(uname)}"
            )

    await message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


# =============================================================================
# HANDLER REGISTRATION
# =============================================================================


def register_admin_handlers(application: Application) -> None:
    broadcast_conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(start_broadcast_callback, pattern=r"^adm:broadcast$"),
            CommandHandler("broadcast", cmd_broadcast_start),
        ],
        states={
            STATE_BROADCAST_INPUT: [
                MessageHandler(filters.ALL & ~filters.COMMAND, execute_broadcast),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_admin_conversation)],
        per_user=True,
        per_chat=True,
    )

    restore_conv = ConversationHandler(
        entry_points=[CommandHandler("restore", cmd_restore_start)],
        states={
            STATE_RESTORE_FILE: [
                MessageHandler(filters.Document.ALL, handle_restore_document),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_admin_conversation)],
        per_user=True,
        per_chat=True,
    )

    application.add_handler(broadcast_conv)
    application.add_handler(restore_conv)
    application.add_handler(CommandHandler("admin", cmd_admin))
    application.add_handler(CommandHandler("backup", cmd_backup))
    application.add_handler(CommandHandler("allow", cmd_allow))
    application.add_handler(CommandHandler("disallow", cmd_disallow))
    application.add_handler(CommandHandler("allowedlist", cmd_allowedlist))
    application.add_handler(
        CallbackQueryHandler(
            admin_panel_callback,
            pattern=r"^adm:(?:stats|home|whitelist|backup|restore_hint)$",
        )
    )
