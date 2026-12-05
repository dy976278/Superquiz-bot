import asyncio
import html
import io
import logging
from typing import Any, Dict, List

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    Update,
    WebAppInfo,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

import ai_engine
import config
from database import db
import media_generator
import parsers

logger = logging.getLogger("QuizBotCreatorHandlers")

# Conversation States
(
    STATE_CHOOSE_SOURCE,
    STATE_AI_DETAILS,
    STATE_INPUT_CONTENT,
    STATE_QUIZ_META,
    STATE_PDF_BRANDING,
) = range(501, 506)

OPTION_LETTERS = ["A", "B", "C", "D"]


def _esc(val: Any) -> str:
    return html.escape(str(val or ""))


def _webapp_button(label: str, quiz_id: str) -> InlineKeyboardButton | None:
    if not config.RENDER_URL:
        return None
    url = f"{config.RENDER_URL}/webapp?quiz_id={quiz_id.strip().upper()}"
    return InlineKeyboardButton(label, web_app=WebAppInfo(url=url))


# =============================================================================
# 1. /create WIZARD (AI, BULK TEXT, EXCEL/CSV, PDF, PHOTO OCR)
# =============================================================================


def _source_selection_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🤖 AI Exam Generator (Gemini)", callback_data="cr_src:ai"),
            ],
            [
                InlineKeyboardButton("📝 Paste Bulk Text (Hindi/Eng)", callback_data="cr_src:text"),
            ],
            [
                InlineKeyboardButton("📊 Upload Excel / CSV (.xlsx/.csv)", callback_data="cr_src:sheet"),
            ],
            [
                InlineKeyboardButton("📄 Upload PDF (Digital / Scanned)", callback_data="cr_src:pdf"),
            ],
            [
                InlineKeyboardButton("📸 Upload Book / Exam Photo OCR", callback_data="cr_src:image"),
            ],
            [
                InlineKeyboardButton("❌ Cancel", callback_data="cr_src:cancel"),
            ],
        ]
    )


async def cmd_create(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return ConversationHandler.END

    await db.upsert_user(user.id, user.full_name, user.username or "")
    context.user_data.pop("draft_quiz", None)

    await message.reply_text(
        "✨ <b>CREATE NEW CBT QUIZ — SELECT SOURCE</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Choose how you want to add Multiple Choice Questions:\n"
        "• 🤖 <b>AI Exam Generator:</b> Generate 10–100 exam-grade MCQs on any topic\n"
        "• 📝 <b>Bulk Text:</b> Copy-paste 100+ questions in Hindi/English\n"
        "• 📊 <b>Excel / CSV:</b> Upload structured spreadsheet\n"
        "• 📄 <b>PDF File:</b> Auto-extracts text or scans pages with OCR\n"
        "• 📸 <b>Photo OCR:</b> Send exam/book page photos",
        parse_mode=ParseMode.HTML,
        reply_markup=_source_selection_keyboard(),
    )
    return STATE_CHOOSE_SOURCE


async def cb_start_create_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return ConversationHandler.END

    await query.answer()
    await db.upsert_user(user.id, user.full_name, user.username or "")
    context.user_data.pop("draft_quiz", None)

    await query.message.reply_text(
        "✨ <b>CREATE NEW CBT QUIZ — SELECT SOURCE</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Choose how you want to add Multiple Choice Questions:",
        parse_mode=ParseMode.HTML,
        reply_markup=_source_selection_keyboard(),
    )
    return STATE_CHOOSE_SOURCE


async def cb_select_source(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END

    await query.answer()
    src = query.data.split(":", 1)[1]

    if src == "cancel":
        await query.edit_message_text("❌ Quiz creation cancelled.")
        return ConversationHandler.END

    context.user_data["draft_quiz"] = {"source": src, "questions": []}

    if src == "ai":
        await query.edit_message_text(
            "🤖 <b>AI EXAM QUESTION GENERATOR</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Send your exam details in <b>one line</b> separated by commas:\n"
            "<code>Exam Name, Topic, Difficulty, Language, Count</code>\n\n"
            "<b>Examples:</b>\n"
            "• <code>BPSC TRE 3.0, Bihar History &amp; Geography, Moderate, Bilingual, 25</code>\n"
            "• <code>SSC CGL, Indian Polity Articles, Hard, English, 20</code>\n"
            "• <code>Railway NTPC, General Science, Easy, Hindi, 30</code>\n\n"
            "<i>Difficulty: Easy / Moderate / Hard | Language: Hindi / English / Bilingual | Count: 5–100</i>\n"
            "Send /cancel to abort.",
            parse_mode=ParseMode.HTML,
        )
        return STATE_AI_DETAILS

    if src == "text":
        await query.edit_message_text(
            "📝 <b>PASTE BULK QUESTIONS</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Paste your questions directly in the chat (supports 100+ questions in Hindi, English, or Hinglish).\n\n"
            "<b>Supported Format Example:</b>\n"
            "<code>1. भारत की राजधानी क्या है?\n"
            "(A) मुंबई (B) नई दिल्ली (C) कोलकाता (D) चेन्नई\n"
            "Ans: B\n"
            "Exp: नई दिल्ली भारत की राजधानी है।</code>\n\n"
            "Send /cancel to abort.",
            parse_mode=ParseMode.HTML,
        )
        return STATE_INPUT_CONTENT

    if src == "sheet":
        await query.edit_message_text(
            "📊 <b>UPLOAD EXCEL (.xlsx) OR CSV (.csv)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Upload your spreadsheet file with columns:\n"
            "<code>Question | Option A | Option B | Option C | Option D | Answer | Explanation</code>\n\n"
            "Send /cancel to abort.",
            parse_mode=ParseMode.HTML,
        )
        return STATE_INPUT_CONTENT

    if src == "pdf":
        await query.edit_message_text(
            "📄 <b>UPLOAD PDF QUESTION PAPER</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Send any digital or scanned PDF file. Scanned pages are automatically processed with Gemini Vision OCR.\n\n"
            "Send /cancel to abort.",
            parse_mode=ParseMode.HTML,
        )
        return STATE_INPUT_CONTENT

    if src == "image":
        await query.edit_message_text(
            "📸 <b>UPLOAD BOOK / EXAM PHOTO</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Send a clear photo or screenshot of MCQs (Hindi, English, or Mixed). "
            "You can send multiple photos one by one, then send <code>done</code> when finished.\n\n"
            "Send /cancel to abort.",
            parse_mode=ParseMode.HTML,
        )
        context.user_data["draft_quiz"]["pending_images"] = []
        return STATE_INPUT_CONTENT

    return ConversationHandler.END


async def handle_ai_details_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    if not message or not message.text:
        return STATE_AI_DETAILS

    parts = [p.strip() for p in message.text.split(",") if p.strip()]
    exam_name = parts[0] if len(parts) >= 1 else "Competitive Exam"
    topic = parts[1] if len(parts) >= 2 else exam_name
    difficulty = parts[2] if len(parts) >= 3 else "Moderate"
    language = parts[3] if len(parts) >= 4 else "Bilingual"
    try:
        count = int(parts[4]) if len(parts) >= 5 else 15
    except ValueError:
        count = 15
    count = max(5, min(100, count))

    status_msg = await message.reply_text(
        f"⏳ <b>Generating {count} {difficulty} MCQs for {_esc(exam_name)}...</b>\n"
        f"📚 Topic: <i>{_esc(topic)}</i> | 🌐 Language: <i>{_esc(language)}</i>\n"
        "Please wait 10–30 seconds...",
        parse_mode=ParseMode.HTML,
    )

    try:
        questions = await ai_engine.generate_exam_questions(
            exam_name=exam_name,
            topic=topic,
            difficulty=difficulty,
            language=language,
            count=count,
        )
    except Exception as exc:
        logger.exception(f"AI question generation error: {exc}")
        await status_msg.edit_text(
            f"❌ <b>AI Generation Failed:</b> <code>{_esc(exc)}</code>\nPlease try again or /cancel.",
            parse_mode=ParseMode.HTML,
        )
        return STATE_AI_DETAILS

    if not questions:
        await status_msg.edit_text(
            "⚠️ No valid questions could be generated. Try rephrasing your topic or /cancel."
        )
        return STATE_AI_DETAILS

    draft = context.user_data.setdefault("draft_quiz", {})
    draft["questions"] = questions
    draft["suggested_title"] = f"{exam_name} — {topic}"[:80]
    draft["suggested_topic"] = topic[:50]

    await status_msg.edit_text(
        f"✅ <b>Successfully Generated {len(questions)} MCQs!</b>\n\n"
        "Now send Quiz Settings in <b>one line</b> separated by commas:\n"
        "<code>Quiz Title, Timer(sec), Negative Marking, Public(yes/no)</code>\n\n"
        f"<b>Example:</b>\n<code>{_esc(draft['suggested_title'])}, 30, 0.25, yes</code>",
        parse_mode=ParseMode.HTML,
    )
    return STATE_QUIZ_META


async def handle_content_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    if not message:
        return STATE_INPUT_CONTENT

    draft = context.user_data.setdefault("draft_quiz", {"source": "text", "questions": []})
    src = draft.get("source", "text")

    # Handle photo accumulation for image OCR
    if message.photo:
        photo = message.photo[-1]
        tg_file = await photo.get_file()
        buf = io.BytesIO()
        await tg_file.download_to_memory(out=buf)
        imgs: List[bytes] = draft.setdefault("pending_images", [])
        imgs.append(buf.getvalue())
        await message.reply_text(
            f"📸 Photo #{len(imgs)} received! Send more photos or type <code>done</code> to extract MCQs.",
            parse_mode=ParseMode.HTML,
        )
        return STATE_INPUT_CONTENT

    if src == "image" and message.text and message.text.strip().lower() == "done":
        imgs = draft.get("pending_images", [])
        if not imgs:
            await message.reply_text("⚠️ Please send at least one photo first, or /cancel.")
            return STATE_INPUT_CONTENT

        status_msg = await message.reply_text(
            f"🔍 Running Gemini Vision OCR on {len(imgs)} image(s)..."
        )
        try:
            questions = await parsers.parse_images(imgs)
        except Exception as exc:
            await status_msg.edit_text(f"❌ OCR Error: <code>{_esc(exc)}</code>", parse_mode=ParseMode.HTML)
            return STATE_INPUT_CONTENT

        if not questions:
            await status_msg.edit_text("⚠️ Could not detect any MCQs in the image(s). Try clearer photos or /cancel.")
            return STATE_INPUT_CONTENT

        draft["questions"] = questions
        await status_msg.edit_text(
            f"✅ <b>Extracted {len(questions)} MCQs from Images!</b>\n\n"
            "Now send Quiz Settings in <b>one line</b> separated by commas:\n"
            "<code>Quiz Title, Timer(sec), Negative Marking, Public(yes/no)</code>\n\n"
            "<b>Example:</b>\n<code>Book Practice Set 1, 30, 0.25, yes</code>",
            parse_mode=ParseMode.HTML,
        )
        return STATE_QUIZ_META

    # Handle Document uploads (.csv, .xlsx, .pdf)
    if message.document:
        doc = message.document
        fname = (doc.file_name or "").lower()
        status_msg = await message.reply_text(f"⏳ Processing <code>{_esc(doc.file_name)}</code>...", parse_mode=ParseMode.HTML)

        tg_file = await doc.get_file()
        buf = io.BytesIO()
        await tg_file.download_to_memory(out=buf)
        file_bytes = buf.getvalue()

        try:
            if fname.endswith((".csv", ".xlsx", ".xls")):
                questions = await asyncio.to_thread(parsers.parse_spreadsheet, file_bytes, fname)
            elif fname.endswith(".pdf"):
                questions = await parsers.parse_pdf_file(file_bytes)
            else:
                await status_msg.edit_text("⚠️ Unsupported file. Upload `.pdf`, `.xlsx`, or `.csv`.")
                return STATE_INPUT_CONTENT
        except Exception as exc:
            logger.exception(f"File parse error: {exc}")
            await status_msg.edit_text(f"❌ File Parse Failed: <code>{_esc(exc)}</code>", parse_mode=ParseMode.HTML)
            return STATE_INPUT_CONTENT

        if not questions:
            await status_msg.edit_text("⚠️ 0 valid MCQs found in the uploaded file. Check formatting and retry.")
            return STATE_INPUT_CONTENT

        draft["questions"] = questions
        base_title = (doc.file_name or "Imported Test").rsplit(".", 1)[0][:70]
        await status_msg.edit_text(
            f"✅ <b>Extracted {len(questions)} MCQs from File!</b>\n\n"
            "Now send Quiz Settings in <b>one line</b> separated by commas:\n"
            "<code>Quiz Title, Timer(sec), Negative Marking, Public(yes/no)</code>\n\n"
            f"<b>Example:</b>\n<code>{_esc(base_title)}, 30, 0.25, yes</code>",
            parse_mode=ParseMode.HTML,
        )
        return STATE_QUIZ_META

    # Handle Bulk Pasted Text
    if message.text:
        questions = parsers.parse_bulk_text(message.text)
        if not questions:
            await message.reply_text(
                "⚠️ Could not detect valid 4-option MCQs from your text.\n"
                "Make sure each question has options (A), (B), (C), (D) and an <code>Ans: B</code> line.",
                parse_mode=ParseMode.HTML,
            )
            return STATE_INPUT_CONTENT

        draft["questions"] = questions
        await message.reply_text(
            f"✅ <b>Parsed {len(questions)} MCQs Successfully!</b>\n\n"
            "Now send Quiz Settings in <b>one line</b> separated by commas:\n"
            "<code>Quiz Title, Timer(sec), Negative Marking, Public(yes/no)</code>\n\n"
            "<b>Example:</b>\n<code>GK Practice Test, 30, 0.25, yes</code>",
            parse_mode=ParseMode.HTML,
        )
        return STATE_QUIZ_META

    return STATE_INPUT_CONTENT


async def handle_quiz_meta_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    message = update.effective_message
    if not user or not message or not message.text:
        return STATE_QUIZ_META

    draft = context.user_data.get("draft_quiz")
    if not draft or not draft.get("questions"):
        await message.reply_text("⚠️ Session expired. Run /create to start again.")
        return ConversationHandler.END

    parts = [p.strip() for p in message.text.split(",") if p.strip()]
    title = parts[0] if len(parts) >= 1 else draft.get("suggested_title", "CBT Practice Quiz")
    try:
        timer_sec = max(5, min(300, int(parts[1]))) if len(parts) >= 2 else 30
    except ValueError:
        timer_sec = 30

    try:
        neg_mark = max(0.0, float(parts[2])) if len(parts) >= 3 else 0.0
    except ValueError:
        neg_mark = 0.0

    is_public = True
    if len(parts) >= 4:
        is_public = parts[3].lower() in ("yes", "y", "true", "1", "public")

    topic = draft.get("suggested_topic", "General")

    saved_quiz = await db.create_quiz(
        creator_id=user.id,
        title=title,
        questions=draft["questions"],
        topic=topic,
        timer=timer_sec,
        negative_marking=neg_mark,
        shuffle_q=False,
        shuffle_opt=False,
        is_public=is_public,
    )
    context.user_data.pop("draft_quiz", None)

    qid = saved_quiz["quiz_id"]
    q_count = len(saved_quiz["questions"])
    rows: List[List[InlineKeyboardButton]] = []
    wa_btn = _webapp_button("🖥️ Open in CBT WebApp", qid)
    if wa_btn:
        rows.append([wa_btn])

    bot_username = (context.bot.username or "").strip()
    if bot_username:
        rows.append(
            [
                InlineKeyboardButton(
                    "👥 Launch in Group",
                    url=f"https://t.me/{bot_username}?startgroup=quiz_{qid}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton("📄 Export Branded PDF", callback_data=f"cr_pdf:{qid}"),
            InlineKeyboardButton("📂 My Quizzes", callback_data="cr_my:0"),
        ]
    )

    await message.reply_text(
        "🎉 <b>QUIZ CREATED & PUBLISHED!</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 <b>Quiz ID:</b> <code>{_esc(qid)}</code>\n"
        f"📘 <b>Title:</b> {_esc(saved_quiz['title'])}\n"
        f"❓ <b>Questions:</b> {q_count}\n"
        f"⏱ <b>Timer:</b> {timer_sec}s/Q  |  ➖ <b>Negative:</b> -{neg_mark:.2f}\n"
        f"🌐 <b>Visibility:</b> {'Public' if is_public else 'Private'}\n\n"
        f"👉 Run <code>/launch {_esc(qid)}</code> inside any Telegram Group to host a live multiplayer quiz!",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return ConversationHandler.END


async def cancel_creator_conv(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("draft_quiz", None)
    context.user_data.pop("pdf_export_qid", None)
    if update.effective_message:
        await update.effective_message.reply_text("❌ Operation cancelled.")
    return ConversationHandler.END


# =============================================================================
# 2. /explore, /myquizzes & PERSONAL STATS
# =============================================================================


async def _send_quiz_list(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    public_only: bool,
    page: int = 0,
    edit: bool = False,
) -> None:
    user = update.effective_user
    if not user:
        return

    page_size = 6
    all_quizzes = await db.list_quizzes(
        creator_id=None if public_only else user.id,
        public_only=public_only,
        limit=100,
    )

    heading = "🌐 <b>EXPLORE PUBLIC QUIZZES</b>" if public_only else "📂 <b>MY CREATED QUIZZES</b>"
    if not all_quizzes:
        empty_msg = (
            f"{heading}\n\n<i>No quizzes found yet. Tap /create to build your first quiz!</i>"
        )
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("✨ Create New Quiz", callback_data="cr_menu:create")]]
        )
        if edit and update.callback_query:
            await update.callback_query.edit_message_text(empty_msg, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif update.effective_message:
            await update.effective_message.reply_text(empty_msg, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    total_pages = max(1, (len(all_quizzes) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    subset = all_quizzes[page * page_size : (page + 1) * page_size]

    lines = [
        f"{heading} (Page {page + 1}/{total_pages})",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    rows: List[List[InlineKeyboardButton]] = []

    for q in subset:
        qid = q["quiz_id"]
        q_cnt = len(q.get("questions", []))
        lines.append(
            f"• <code>{_esc(qid)}</code> — <b>{_esc(q['title'][:45])}</b> ({q_cnt} Qs | {q.get('timer', 30)}s)"
        )
        btn_row: List[InlineKeyboardButton] = []
        wa_btn = _webapp_button(f"🖥️ CBT ({qid})", qid)
        if wa_btn:
            btn_row.append(wa_btn)
        btn_row.append(InlineKeyboardButton(f"📄 PDF ({qid})", callback_data=f"cr_pdf:{qid}"))
        if not public_only:
            btn_row.append(InlineKeyboardButton("🗑 Del", callback_data=f"cr_del:{qid}"))
        rows.append(btn_row)

    nav_row: List[InlineKeyboardButton] = []
    prefix = "cr_explore" if public_only else "cr_my"
    if page > 0:
        nav_row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"{prefix}:{page - 1}"))
    if page + 1 < total_pages:
        nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"{prefix}:{page + 1}"))
    if nav_row:
        rows.append(nav_row)

    text = "\n".join(lines)
    markup = InlineKeyboardMarkup(rows)

    if edit and update.callback_query:
        try:
            await update.callback_query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except BadRequest:
            pass
    elif update.effective_message:
        await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def cmd_explore(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_quiz_list(update, context, public_only=True, page=0, edit=False)


async def cmd_myquizzes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_quiz_list(update, context, public_only=False, page=0, edit=False)


async def cb_list_navigation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not query.data:
        return

    await query.answer()
    parts = query.data.split(":")
    action = parts[0]

    if action == "cr_explore":
        await _send_quiz_list(update, context, public_only=True, page=int(parts[1]), edit=True)
    elif action == "cr_my":
        await _send_quiz_list(update, context, public_only=False, page=int(parts[1]), edit=True)
    elif action == "cr_del":
        qid = parts[1].strip().upper()
        quiz_doc = await db.get_quiz(qid)
        if quiz_doc and (int(quiz_doc.get("creator_id", 0)) == user.id or user.id == config.ADMIN_ID):
            await db.delete_quiz(qid)
            await _send_quiz_list(update, context, public_only=False, page=0, edit=True)
    elif action == "cr_stats":
        u_doc = await db.get_user(user.id)
        if not u_doc:
            u_doc = await db.upsert_user(user.id, user.full_name, user.username or "")
        tot_q = int(u_doc.get("total_quizzes", 0))
        corr = int(u_doc.get("total_correct", 0))
        wrong = int(u_doc.get("total_wrong", 0))
        att = corr + wrong
        acc = round((corr / att) * 100.0, 1) if att > 0 else 0.0
        avg_t = float(u_doc.get("avg_time", 0.0))

        stats_text = (
            f"📊 <b>PERFORMANCE PROFILE — {_esc(user.full_name)}</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"🎯 <b>Quizzes Attempted:</b> <code>{tot_q}</code>\n"
            f"✅ <b>Total Correct:</b> <code>{corr}</code>\n"
            f"❌ <b>Total Wrong:</b> <code>{wrong}</code>\n"
            f"📈 <b>Overall Accuracy:</b> <code>{acc}%</code>\n"
            f"⏱ <b>Average Time/Quiz:</b> <code>{avg_t:.1f}s</code>"
        )
        await query.message.reply_text(stats_text, parse_mode=ParseMode.HTML)


# =============================================================================
# 3. BRANDED PDF EXPORT FLOW
# =============================================================================


async def start_pdf_export_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END

    await query.answer()
    qid = query.data.split(":", 1)[1].strip().upper()
    quiz_doc = await db.get_quiz(qid)
    if not quiz_doc:
        await query.message.reply_text(f"❌ Quiz <code>{_esc(qid)}</code> not found.", parse_mode=ParseMode.HTML)
        return ConversationHandler.END

    context.user_data["pdf_export_qid"] = qid
    await query.message.reply_text(
        f"📄 <b>EXPORT BRANDED PDF — {_esc(quiz_doc['title'])}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Send branding details in <b>one line</b> separated by commas:\n"
        "<code>Layout(1/2/3), Coaching/Header Title, Test Series Name, Watermark Text</code>\n\n"
        "<b>Layout Styles:</b>\n"
        "• <code>1</code> = Green ✔ highlight on correct option\n"
        "• <code>2</code> = Answer printed below each question\n"
        "• <code>3</code> = Question + Answer + Bilingual Hindi/English Explanation\n\n"
        "<b>Example:</b>\n"
        "<code>3, Patna Career Academy, BPSC TRE 4.0 Mock Set, PATNA CAREER</code>\n\n"
        "Send /cancel to abort.",
        parse_mode=ParseMode.HTML,
    )
    return STATE_PDF_BRANDING


async def handle_pdf_branding_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    if not message or not message.text:
        return STATE_PDF_BRANDING

    qid = context.user_data.get("pdf_export_qid")
    if not qid:
        await message.reply_text("⚠️ PDF export session expired.")
        return ConversationHandler.END

    quiz_doc = await db.get_quiz(qid)
    if not quiz_doc:
        await message.reply_text("❌ Quiz no longer exists.")
        return ConversationHandler.END

    parts = [p.strip() for p in message.text.split(",")]
    try:
        layout_style = int(parts[0]) if parts and parts[0] else 3
    except ValueError:
        layout_style = 3
    if layout_style not in (1, 2, 3):
        layout_style = 3

    header_title = parts[1] if len(parts) >= 2 and parts[1] else quiz_doc["title"]
    series_name = parts[2] if len(parts) >= 3 and parts[2] else quiz_doc.get("topic", "CBT Test Series")
    watermark_text = parts[3] if len(parts) >= 4 and parts[3] else series_name

    status_msg = await message.reply_text("⏳ Rendering high-resolution Devanagari + English PDF...")
    try:
        pdf_bytes = await asyncio.to_thread(
            media_generator.generate_branded_test_pdf,
            quiz_doc,
            layout_style,
            header_title,
            series_name,
            watermark_text,
            None,
        )
        await message.reply_document(
            document=InputFile(io.BytesIO(pdf_bytes), filename=f"{qid}_Practice_Set.pdf"),
            caption=(
                f"📄 <b>{_esc(header_title)}</b>\n"
                f"🆔 Quiz ID: <code>{_esc(qid)}</code> | Layout Style: {layout_style}"
            ),
            parse_mode=ParseMode.HTML,
        )
        await status_msg.delete()
    except Exception as exc:
        logger.exception(f"PDF generation failed: {exc}")
        await status_msg.edit_text(f"❌ PDF Error: <code>{_esc(exc)}</code>", parse_mode=ParseMode.HTML)

    context.user_data.pop("pdf_export_qid", None)
    return ConversationHandler.END


# =============================================================================
# HANDLER REGISTRATION
# =============================================================================


def register_creator_handlers(application: Application) -> None:
    create_conv = ConversationHandler(
        entry_points=[
            CommandHandler("create", cmd_create),
            CallbackQueryHandler(cb_start_create_menu, pattern=r"^cr_menu:create$"),
        ],
        states={
            STATE_CHOOSE_SOURCE: [
                CallbackQueryHandler(cb_select_source, pattern=r"^cr_src:"),
            ],
            STATE_AI_DETAILS: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ai_details_input),
            ],
            STATE_INPUT_CONTENT: [
                MessageHandler(
                    (filters.TEXT | filters.Document.ALL | filters.PHOTO) & ~filters.COMMAND,
                    handle_content_input,
                ),
            ],
            STATE_QUIZ_META: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_quiz_meta_input),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_creator_conv)],
        per_user=True,
        per_chat=True,
    )

    pdf_conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(start_pdf_export_cb, pattern=r"^cr_pdf:"),
        ],
        states={
            STATE_PDF_BRANDING: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_pdf_branding_input),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_creator_conv)],
        per_user=True,
        per_chat=True,
    )

    application.add_handler(create_conv)
    application.add_handler(pdf_conv)
    application.add_handler(CommandHandler("explore", cmd_explore))
    application.add_handler(CommandHandler("myquizzes", cmd_myquizzes))
    application.add_handler(
        CallbackQueryHandler(
            cb_list_navigation,
            pattern=r"^cr_(?:explore|my|del|stats)",
        )
    )
