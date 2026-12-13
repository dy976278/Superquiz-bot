import asyncio
import html
import io
import json
import logging
import random
import time
from typing import Any, Dict, List, Optional, Tuple

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    Poll,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    PollAnswerHandler,
)

import ai_engine
import config
from database import db
import media_generator

logger = logging.getLogger("QuizBotLiveEngine")

# In-memory registry of active group quiz sessions keyed by chat_id
ACTIVE_SESSIONS: Dict[int, Dict[str, Any]] = {}
# Maps Telegram poll_id -> (chat_id, q_idx) for Native Quiz Poll answer tracking
POLL_TO_SESSION: Dict[str, Tuple[int, int]] = {}
_CHAT_LOCKS: Dict[int, asyncio.Lock] = {}

OPTION_LETTERS = ["A", "B", "C", "D"]


def _get_chat_lock(chat_id: int) -> asyncio.Lock:
    lock = _CHAT_LOCKS.get(chat_id)
    if lock is None:
        lock = asyncio.Lock()
        _CHAT_LOCKS[chat_id] = lock
    return lock


def _esc(val: Any) -> str:
    return html.escape(str(val or ""))


def _truncate(text: str, max_len: int) -> str:
    s = str(text or "").strip()
    if len(s) <= max_len:
        return s
    return s[: max_len - 1].rstrip() + "…"


def _format_user_display(user_info: Dict[str, Any]) -> str:
    name = _esc(user_info.get("name", "Player"))
    uid = user_info.get("user_id")
    if uid:
        return f'<a href="tg://user?id={uid}">{name}</a>'
    return name


def _hearts_str(hearts: int, max_hearts: int = 3) -> str:
    h = max(0, int(hearts))
    lost = max(0, max_hearts - h)
    return ("❤️" * h) + ("🖤" * lost)


def _prepare_session_questions(quiz_doc: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw_qs = [dict(q) for q in quiz_doc.get("questions", [])]
    if quiz_doc.get("shuffle_q", False):
        random.shuffle(raw_qs)

    prepared: List[Dict[str, Any]] = []
    for idx, q in enumerate(raw_qs):
        opts = list(q.get("options", ["", "", "", ""]))[:4]
        while len(opts) < 4:
            opts.append("-")
        opts = [str(o).strip() or "-" for o in opts]
        ans_idx = int(q.get("answer_idx", 0))
        if ans_idx < 0 or ans_idx >= 4:
            ans_idx = 0

        if quiz_doc.get("shuffle_opt", False):
            indexed = list(enumerate(opts))
            random.shuffle(indexed)
            new_opts = [item[1] for item in indexed]
            new_ans_idx = next(
                (i for i, (orig_i, _) in enumerate(indexed) if orig_i == ans_idx),
                0,
            )
            opts = new_opts
            ans_idx = new_ans_idx

        prepared.append(
            {
                "q_num": idx + 1,
                "q": str(q.get("q", "")).strip(),
                "options": opts,
                "answer_idx": ans_idx,
                "explanation_hi": str(q.get("explanation_hi", "")).strip(),
                "explanation_en": str(q.get("explanation_en", "")).strip(),
            }
        )
    return prepared


def _mode_title(mode: int) -> str:
    mapping = {
        1: "🎯 Normal Mode",
        2: "💀 1-Strike Sudden Death",
        3: "❤️❤️❤️ 3-Lifeline Survival",
        4: "⚡ Fastest Finger First",
    }
    return mapping.get(int(mode), "🎯 Normal Mode")


def _init_player_record(user_id: int, name: str, username: str, mode: int) -> Dict[str, Any]:
    hearts = 1 if mode == 2 else (3 if mode == 3 else 0)
    return {
        "user_id": int(user_id),
        "name": name,
        "username": username or "",
        "score": 0.0,
        "correct": 0,
        "wrong": 0,
        "unattempted": 0,
        "total_time": 0.0,
        "hearts": hearts,
        "eliminated": False,
        "wrong_or_skipped": [],
    }


def _compute_rankings(session: Dict[str, Any]) -> List[Dict[str, Any]]:
    mode = int(session["mode"])
    players = list(session["players"].values())
    if mode in (2, 3):
        players.sort(
            key=lambda p: (
                0 if not p.get("eliminated", False) else 1,
                -int(p.get("hearts", 0)),
                -float(p.get("score", 0.0)),
                float(p.get("total_time", 0.0)),
            )
        )
    else:
        players.sort(
            key=lambda p: (
                -float(p.get("score", 0.0)),
                -int(p.get("correct", 0)),
                float(p.get("total_time", 0.0)),
            )
        )
    return players


def _format_leaderboard_text(session: Dict[str, Any], is_final: bool = False) -> str:
    ranked = _compute_rankings(session)
    mode = int(session["mode"])
    quiz_title = _esc(session["title"])
    header = (
        f"🏆 <b>FINAL LEADERBOARD — {quiz_title}</b>"
        if is_final
        else f"📊 <b>LIVE STANDINGS — {quiz_title}</b>"
    )
    lines = [
        header,
        f"<i>Mode: {_esc(_mode_title(mode))} • Quiz ID: <code>{_esc(session['quiz_id'])}</code></i>",
        "━━━━━━━━━━━━━━━━━━━━",
    ]

    if not ranked:
        lines.append("<i>No participants recorded answers in this session.</i>")
        return "\n".join(lines)

    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    for idx, p in enumerate(ranked[:25], start=1):
        rank_badge = medals.get(idx, f"<b>#{idx}</b>")
        correct = int(p.get("correct", 0))
        wrong = int(p.get("wrong", 0))
        unattempted = int(p.get("unattempted", 0))
        attempted = correct + wrong
        acc = (float(correct) / attempted * 100.0) if attempted > 0 else 0.0

        total_time = float(p.get("total_time", 0.0))
        total_qs_tracked = max(1, attempted + unattempted)
        avg_time = total_time / total_qs_tracked

        user_link = _format_user_display(p)
        score_str = f"{float(p['score']):.2f}" if mode == 1 else f"{int(round(float(p['score'])))}"

        extra = ""
        if mode == 3:
            hearts_visual = _hearts_str(int(p.get("hearts", 0)), 3)
            status_tag = " 💀" if p.get("eliminated") else ""
            extra = f" | {hearts_visual}{status_tag}"
        elif mode == 2:
            status_tag = " 💀 OUT" if p.get("eliminated") else " 🔥 ALIVE"
            extra = f" |{status_tag}"

        lines.append(
            f"{rank_badge} {user_link} — <b>{score_str} pts</b>{extra}\n"
            f"   ✅ Correct: <b>{correct}</b> | ❌ Incorrect: <b>{wrong}</b> | 🎯 Accuracy: <b>{acc:.1f}%</b>\n"
            f"   ⏱ Total Time: <b>{total_time:.1f}s</b> | ⚡ Avg Time: <b>{avg_time:.2f}s/Q</b>"
        )

    return "\n".join(lines)


async def _cancel_session_task(session: Dict[str, Any]) -> None:
    task: Optional[asyncio.Task] = session.get("task")
    if task and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    session["task"] = None


async def _persist_session_snapshot(session: Dict[str, Any]) -> None:
    try:
        serializable = {
            k: v
            for k, v in session.items()
            if k not in ("task", "questions", "next_event")
        }
        serializable["question_count"] = len(session.get("questions", []))
        await db.save_session(int(session["chat_id"]), serializable)
    except Exception as exc:
        logger.debug(f"Session snapshot save skipped: {exc}")


# =============================================================================
# OFFLINE INTERACTIVE HTML GENERATOR (CBT MODE + PRACTICE MODE + RETEST MODE)
# =============================================================================


def _generate_offline_cbt_html(
    quiz_id: str,
    title: str,
    topic: str,
    timer_sec: int,
    neg_mark: float,
    questions: List[Dict[str, Any]],
) -> bytes:
    payload = {
        "quiz_id": quiz_id,
        "title": title,
        "topic": topic,
        "timer": int(timer_sec),
        "negative": float(neg_mark),
        "questions": [
            {
                "q": q.get("q", ""),
                "options": q.get("options", ["", "", "", ""]),
                "answer_idx": int(q.get("answer_idx", 0)),
                "explanation_hi": q.get("explanation_hi", ""),
                "explanation_en": q.get("explanation_en", ""),
            }
            for q in questions
        ],
    }
    json_data = json.dumps(payload, ensure_ascii=False).replace("</script>", "<\\/script>")
    safe_title = html.escape(title)

    html_doc = f"""<!DOCTYPE html>
<html lang="hi">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{safe_title} — CBT / Practice / Retest</title>
<style>
  :root {{
    --bg: #0f172a; --card: #1e293b; --text: #f8fafc; --muted: #94a3b8;
    --primary: #3b82f6; --green: #22c55e; --red: #ef4444; --amber: #f59e0b; --border: #334155;
  }}
  * {{ box-sizing: border-box; font-family: system-ui, -apple-system, "Noto Sans Devanagari", sans-serif; }}
  body {{ margin: 0; background: var(--bg); color: var(--text); padding: 14px; }}
  .wrap {{ max-width: 860px; margin: 0 auto; }}
  .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 18px; margin-bottom: 14px; }}
  h1, h2, h3 {{ margin: 0 0 10px 0; }}
  .muted {{ color: var(--muted); font-size: 14px; }}
  .modes {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 10px; margin-top: 14px; }}
  button {{
    border: none; border-radius: 10px; padding: 11px 14px; font-weight: 600; cursor: pointer;
    color: #fff; background: var(--primary); font-size: 14px;
  }}
  button.secondary {{ background: #334155; }}
  button.green {{ background: #16a34a; }}
  button.amber {{ background: #d97706; }}
  button.red {{ background: #dc2626; }}
  .topbar {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px; }}
  .badge {{ background: #0f172a; border: 1px solid var(--border); padding: 6px 10px; border-radius: 8px; font-size: 13px; }}
  .opt {{
    display: block; width: 100%; text-align: left; background: #0f172a; color: var(--text);
    border: 1px solid var(--border); margin: 8px 0; padding: 12px 14px; border-radius: 10px; font-weight: 500;
  }}
  .opt.selected {{ border-color: var(--primary); background: rgba(59,130,246,0.2); }}
  .opt.correct {{ border-color: var(--green); background: rgba(34,197,94,0.22); }}
  .opt.wrong {{ border-color: var(--red); background: rgba(239,68,68,0.22); }}
  .exp {{ background: #0f172a; border-left: 4px solid var(--amber); padding: 12px; border-radius: 8px; margin-top: 12px; font-size: 14px; line-height: 1.5; }}
  .nav {{ display: flex; flex-wrap: wrap; gap: 8px; margin-top: 14px; justify-content: space-between; }}
  .palette {{ display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; }}
  .pbtn {{ width: 34px; height: 34px; padding: 0; border-radius: 8px; background: #334155; font-size: 12px; }}
  .pbtn.ans {{ background: #16a34a; }}
  .pbtn.cur {{ outline: 2px solid #fff; }}
  .hidden {{ display: none; }}
</style>
</head>
<body>
<div class="wrap">
  <div id="home" class="card">
    <h2 id="hTitle"></h2>
    <div id="hMeta" class="muted"></div>
    <div class="modes">
      <button onclick="startMode('cbt')">🖥️ CBT Exam Mode</button>
      <button class="green" onclick="startMode('practice')">📖 Practice Mode</button>
      <button class="amber" onclick="startMode('retest')">🔄 Retest Mode (Shuffled)</button>
    </div>
  </div>

  <div id="quizBox" class="card hidden">
    <div class="topbar">
      <div class="badge" id="modeBadge"></div>
      <div class="badge" id="qCounter"></div>
      <div class="badge" id="timerBadge">⏱ --:--</div>
    </div>
    <hr style="border-color:#334155; margin:12px 0;" />
    <h3 id="qText"></h3>
    <div id="optBox"></div>
    <div id="expBox" class="exp hidden"></div>
    <div class="nav">
      <div>
        <button class="secondary" onclick="prevQ()">⬅️ Prev</button>
        <button onclick="nextQ()">Next ➡️</button>
      </div>
      <div>
        <button class="red" onclick="finishQuiz()">✅ Submit / Finish</button>
      </div>
    </div>
    <div class="palette" id="palette"></div>
  </div>

  <div id="resultBox" class="card hidden">
    <h2>🏆 Result &amp; Explanation Notes</h2>
    <div id="scoreSummary" style="margin-bottom:14px;"></div>
    <div class="modes" style="margin-bottom:16px;">
      <button onclick="startMode('cbt')">🖥️ CBT Mode</button>
      <button class="green" onclick="startMode('practice')">📖 Practice Mode</button>
      <button class="amber" onclick="startMode('retest')">🔄 Retest Again</button>
    </div>
    <div id="reviewList"></div>
  </div>
</div>

<script>
const QUIZ = {json_data};
const LETTERS = ["A", "B", "C", "D"];
let mode = "cbt", qs = [], cur = 0, answers = {{}}, timerId = null, secLeft = 0;

document.getElementById("hTitle").textContent = QUIZ.title;
document.getElementById("hMeta").textContent =
  `Quiz ID: ${{QUIZ.quiz_id}} | Topic: ${{QUIZ.topic}} | Questions: ${{QUIZ.questions.length}} | Negative: -${{QUIZ.negative.toFixed(2)}}`;

function shuffleArr(arr) {{
  const a = arr.slice();
  for (let i = a.length - 1; i > 0; i--) {{
    const j = Math.floor(Math.random() * (i + 1));
    [a[i], a[j]] = [a[j], a[i]];
  }}
  return a;
}}

function startMode(selectedMode) {{
  mode = selectedMode;
  cur = 0;
  answers = {{}};
  if (timerId) clearInterval(timerId);
  qs = QUIZ.questions.map(q => JSON.parse(JSON.stringify(q)));
  if (mode === "retest") {{
    qs = shuffleArr(qs).map(q => {{
      const idxOpts = q.options.map((text, idx) => ({{ text, isAns: idx === q.answer_idx }}));
      const sh = shuffleArr(idxOpts);
      return {{
        ...q,
        options: sh.map(x => x.text),
        answer_idx: sh.findIndex(x => x.isAns)
      }};
    }});
  }}
  document.getElementById("home").classList.add("hidden");
  document.getElementById("resultBox").classList.add("hidden");
  document.getElementById("quizBox").classList.remove("hidden");
  document.getElementById("modeBadge").textContent =
    mode === "cbt" ? "🖥️ CBT Mode" : (mode === "practice" ? "📖 Practice Mode" : "🔄 Retest Mode");

  if (mode === "cbt" || mode === "retest") {{
    secLeft = Math.max(30, qs.length * (QUIZ.timer || 30));
    updateTimer();
    timerId = setInterval(() => {{
      secLeft--;
      updateTimer();
      if (secLeft <= 0) {{ clearInterval(timerId); finishQuiz(); }}
    }}, 1000);
  }} else {{
    document.getElementById("timerBadge").textContent = "⏱ Untimed Practice";
  }}
  renderQ();
}}

function updateTimer() {{
  const m = String(Math.floor(secLeft / 60)).padStart(2, "0");
  const s = String(secLeft % 60).padStart(2, "0");
  document.getElementById("timerBadge").textContent = `⏱ ${{m}}:${{s}}`;
}}

function renderQ() {{
  const q = qs[cur];
  document.getElementById("qCounter").textContent = `Q ${{cur + 1}} / ${{qs.length}}`;
  document.getElementById("qText").textContent = `${{cur + 1}}. ${{q.q}}`;
  const optBox = document.getElementById("optBox");
  optBox.innerHTML = "";
  const chosen = answers[cur];

  q.options.forEach((opt, i) => {{
    const btn = document.createElement("button");
    btn.className = "opt";
    btn.textContent = `(${{LETTERS[i]}}) ${{opt}}`;
    if (mode === "practice" && chosen !== undefined) {{
      if (i === q.answer_idx) btn.classList.add("correct");
      else if (i === chosen) btn.classList.add("wrong");
    }} else if (chosen === i) {{
      btn.classList.add("selected");
    }}
    btn.onclick = () => selectOpt(i);
    optBox.appendChild(btn);
  }});

  const expBox = document.getElementById("expBox");
  if (mode === "practice" && chosen !== undefined) {{
    expBox.classList.remove("hidden");
    expBox.innerHTML = `<b>✅ Correct: (${{LETTERS[q.answer_idx]}})</b><br/>` +
      (q.explanation_hi ? `📖 ${{q.explanation_hi}}<br/>` : "") +
      (q.explanation_en ? `💡 ${{q.explanation_en}}` : "");
  }} else {{
    expBox.classList.add("hidden");
  }}
  renderPalette();
}}

function selectOpt(i) {{
  if (mode === "practice" && answers[cur] !== undefined) return;
  answers[cur] = i;
  renderQ();
}}

function renderPalette() {{
  const pal = document.getElementById("palette");
  pal.innerHTML = "";
  qs.forEach((_, idx) => {{
    const b = document.createElement("button");
    b.className = "pbtn" + (answers[idx] !== undefined ? " ans" : "") + (idx === cur ? " cur" : "");
    b.textContent = idx + 1;
    b.onclick = () => {{ cur = idx; renderQ(); }};
    pal.appendChild(b);
  }});
}}

function prevQ() {{ if (cur > 0) {{ cur--; renderQ(); }} }}
function nextQ() {{ if (cur < qs.length - 1) {{ cur++; renderQ(); }} }}

function finishQuiz() {{
  if (timerId) clearInterval(timerId);
  let correct = 0, wrong = 0, skipped = 0;
  qs.forEach((q, idx) => {{
    if (answers[idx] === undefined) skipped++;
    else if (answers[idx] === q.answer_idx) correct++;
    else wrong++;
  }});
  const score = (correct - wrong * (QUIZ.negative || 0)).toFixed(2);
  const acc = (correct + wrong) > 0 ? ((correct / (correct + wrong)) * 100).toFixed(1) : "0.0";

  document.getElementById("quizBox").classList.add("hidden");
  document.getElementById("resultBox").classList.remove("hidden");
  document.getElementById("scoreSummary").innerHTML =
    `<div class="badge" style="display:inline-block;">Score: <b>${{score}}</b> | ✅ ${{correct}} | ❌ ${{wrong}} | ⏭ ${{skipped}} | Accuracy: <b>${{acc}}%</b></div>`;

  const rev = document.getElementById("reviewList");
  rev.innerHTML = "";
  qs.forEach((q, idx) => {{
    const ch = answers[idx];
    const div = document.createElement("div");
    div.className = "card";
    div.style.background = "#0f172a";
    div.innerHTML = `
      <div><b>Q${{idx + 1}}. ${{q.q}}</b></div>
      <div class="muted" style="margin:6px 0;">
        Your Answer: <b>${{ch === undefined ? "Skipped" : "(" + LETTERS[ch] + ") " + q.options[ch]}}</b><br/>
        Correct Answer: <b style="color:#22c55e;">(${{LETTERS[q.answer_idx]}}) ${{q.options[q.answer_idx]}}</b>
      </div>
      <div class="exp">
        ${{q.explanation_hi ? "📖 " + q.explanation_hi + "<br/>" : ""}}
        ${{q.explanation_en ? "💡 " + q.explanation_en : ""}}
      </div>
    `;
    rev.appendChild(div);
  }});
}}
</script>
</body>
</html>
"""
    return html_doc.encode("utf-8")


# =============================================================================
# 1. COMMAND ENTRYPOINT: /launch <QUIZ_ID>
# =============================================================================


async def cmd_launch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not message or not chat or not user:
        return

    if chat.type == "private":
        await message.reply_text(
            "⚠️ <b>Group Command Only</b>\n"
            "Add me to a Telegram Group and run <code>/launch QUIZ_ID</code> to host a live multiplayer quiz!",
            parse_mode=ParseMode.HTML,
        )
        return

    if not await db.is_user_authorized(user.id):
        await message.reply_text(
            "⛔ You are not authorized to launch quizzes on this bot.",
            parse_mode=ParseMode.HTML,
        )
        return

    await db.upsert_user(user.id, user.full_name, user.username or "")

    if not context.args:
        await message.reply_text(
            "ℹ️ <b>Usage:</b> <code>/launch &lt;QUIZ_ID&gt;</code>\n"
            "Example: <code>/launch QZ1045</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    quiz_id = context.args[0].strip().upper()
    quiz_doc = await db.get_quiz(quiz_id)
    if not quiz_doc:
        await message.reply_text(
            f"❌ Quiz <code>{_esc(quiz_id)}</code> not found. Check the Quiz ID and try again.",
            parse_mode=ParseMode.HTML,
        )
        return

    if not quiz_doc.get("is_public", True) and int(quiz_doc.get("creator_id", 0)) != user.id and user.id != config.ADMIN_ID:
        await message.reply_text(
            "🔒 This quiz is private and can only be launched by its creator.",
            parse_mode=ParseMode.HTML,
        )
        return

    questions = _prepare_session_questions(quiz_doc)
    if not questions:
        await message.reply_text(
            f"⚠️ Quiz <code>{_esc(quiz_id)}</code> has 0 valid questions.",
            parse_mode=ParseMode.HTML,
        )
        return

    async with _get_chat_lock(chat.id):
        existing = ACTIVE_SESSIONS.get(chat.id)
        if existing and existing.get("status") in ("LOBBY_MODE", "LOBBY_JOIN", "RUNNING", "PAUSED"):
            await message.reply_text(
                "⚠️ A live quiz is already active in this group!\n"
                "Finish or stop the current quiz before launching a new one.",
                parse_mode=ParseMode.HTML,
            )
            return

        session: Dict[str, Any] = {
            "chat_id": chat.id,
            "chat_title": chat.title or "Group Quiz",
            "host_id": user.id,
            "host_name": user.full_name,
            "quiz_id": quiz_doc["quiz_id"],
            "title": quiz_doc["title"],
            "topic": quiz_doc.get("topic", "General"),
            "timer": max(5, min(600, int(quiz_doc.get("timer", 30)))),
            "negative_marking": float(quiz_doc.get("negative_marking", 0.0)),
            "questions": questions,
            "mode": 1,
            "status": "LOBBY_MODE",
            "current_q_idx": 0,
            "question_posted_at": 0.0,
            "current_answers": {},
            "players": {},
            "zero_response_streak": 0,
            "lobby_msg_id": None,
            "current_poll_id": None,
            "current_poll_msg_id": None,
            "current_ctrl_msg_id": None,
            "next_event": None,
            "task": None,
        }
        ACTIVE_SESSIONS[chat.id] = session
        await _persist_session_snapshot(session)

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🎯 Mode 1: Normal Mode",
                    callback_data=f"qz_mode:{chat.id}:1",
                )
            ],
            [
                InlineKeyboardButton(
                    "💀 Mode 2: 1-Strike Sudden Death",
                    callback_data=f"qz_mode:{chat.id}:2",
                )
            ],
            [
                InlineKeyboardButton(
                    "❤️❤️❤️ Mode 3: 3-Lifeline Survival",
                    callback_data=f"qz_mode:{chat.id}:3",
                )
            ],
            [
                InlineKeyboardButton(
                    "⚡ Mode 4: Fastest Finger First",
                    callback_data=f"qz_mode:{chat.id}:4",
                )
            ],
            [
                InlineKeyboardButton(
                    "🛑 Cancel Launch",
                    callback_data=f"qz_ctrl:{chat.id}:stop",
                )
            ],
        ]
    )

    neg_text = (
        f"-{session['negative_marking']:.2f}"
        if session["negative_marking"] > 0
        else "None (0)"
    )
    text = (
        f"🚀 <b>LIVE QUIZ LOBBY — {_esc(session['title'])}</b>\n"
        f"🆔 <b>Quiz ID:</b> <code>{_esc(session['quiz_id'])}</code>  |  "
        f"📚 <b>Topic:</b> {_esc(session['topic'])}\n"
        f"❓ <b>Questions:</b> {len(questions)}  |  "
        f"⏱ <b>Timer:</b> {session['timer']}s  |  "
        f"➖ <b>Negative (Mode 1):</b> {neg_text}\n"
        f"👑 <b>Host:</b> {_format_user_display({'user_id': user.id, 'name': user.full_name})}\n\n"
        "<b>Host: Select a Game Mode to begin:</b>\n"
        "• 🎯 <b>Normal:</b> Standard scoring + negative marking\n"
        "• 💀 <b>Sudden Death:</b> 15s join lobby; 1 mistake/timeout = eliminated\n"
        "• ❤️❤️❤️ <b>3-Lifeline Survival:</b> 3 hearts; wrong/timeout loses 1 heart\n"
        "• ⚡ <b>Fastest Finger First:</b> +100 base + millisecond speed bonus"
    )

    sent = await message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=keyboard,
    )
    session["lobby_msg_id"] = sent.message_id


# =============================================================================
# 2. MODE SELECTION & SUDDEN DEATH 15s JOIN LOBBY
# =============================================================================


async def _handle_mode_selection(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    mode: int,
) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return

    session = ACTIVE_SESSIONS.get(chat_id)
    if not session or session.get("status") != "LOBBY_MODE":
        await query.answer("This quiz lobby is no longer active.", show_alert=True)
        return

    if user.id != int(session["host_id"]) and user.id != config.ADMIN_ID:
        await query.answer("⛔ Only the Quiz Host can select the game mode!", show_alert=True)
        return

    await query.answer(f"Selected {_mode_title(mode)}!")

    async with _get_chat_lock(chat_id):
        session["mode"] = mode
        if mode == 2:
            session["status"] = "LOBBY_JOIN"
            session["players"][user.id] = _init_player_record(
                user.id, user.full_name, user.username or "", mode=2
            )
            await _persist_session_snapshot(session)

            join_kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "💀 Join Sudden Death Arena (15s)",
                            callback_data=f"qz_join:{chat_id}",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            "🛑 Stop Quiz",
                            callback_data=f"qz_ctrl:{chat_id}:stop",
                        )
                    ],
                ]
            )
            lobby_text = (
                f"💀 <b>1-STRIKE SUDDEN DEATH — JOIN LOBBY (15 SECONDS)</b>\n"
                f"📘 <b>Quiz:</b> {_esc(session['title'])}\n"
                f"⚠️ <b>Rules:</b> Tap <b>Join</b> below within 15 seconds! "
                "One wrong answer or timeout eliminates you immediately. Last survivor wins!\n\n"
                f"👥 <b>Joined Players (1):</b> {_format_user_display(session['players'][user.id])}"
            )
            try:
                await query.edit_message_text(
                    lobby_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=join_kb,
                )
            except TelegramError:
                pass

            session["task"] = asyncio.create_task(
                _run_sudden_death_lobby_then_quiz(context, chat_id)
            )
        else:
            session["status"] = "RUNNING"
            await _persist_session_snapshot(session)
            try:
                await query.edit_message_text(
                    f"🚀 <b>Starting {_esc(session['title'])}</b>\n"
                    f"🎮 <b>Mode:</b> {_esc(_mode_title(mode))}\n"
                    f"⏳ First question arriving in 3 seconds...",
                    parse_mode=ParseMode.HTML,
                )
            except TelegramError:
                pass

            session["task"] = asyncio.create_task(_run_quiz_loop(context, chat_id))


async def _handle_sudden_death_join(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return

    session = ACTIVE_SESSIONS.get(chat_id)
    if not session or session.get("status") != "LOBBY_JOIN":
        await query.answer("The Sudden Death join window has closed!", show_alert=True)
        return

    await db.upsert_user(user.id, user.full_name, user.username or "")

    async with _get_chat_lock(chat_id):
        if user.id in session["players"]:
            await query.answer("✅ You have already joined the Sudden Death arena!", show_alert=False)
            return

        session["players"][user.id] = _init_player_record(
            user.id, user.full_name, user.username or "", mode=2
        )
        player_list = ", ".join(
            _format_user_display(p) for p in list(session["players"].values())[:30]
        )
        count = len(session["players"])

    await query.answer("💀 You joined Sudden Death! Survive every question!", show_alert=False)

    join_kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"💀 Join Sudden Death Arena ({count} Joined)",
                    callback_data=f"qz_join:{chat_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    "🛑 Stop Quiz",
                    callback_data=f"qz_ctrl:{chat_id}:stop",
                )
            ],
        ]
    )
    lobby_text = (
        f"💀 <b>1-STRIKE SUDDEN DEATH — JOIN LOBBY (15 SECONDS)</b>\n"
        f"📘 <b>Quiz:</b> {_esc(session['title'])}\n"
        f"⚠️ <b>Rules:</b> One wrong answer or timeout eliminates you immediately. Last survivor wins!\n\n"
        f"👥 <b>Joined Players ({count}):</b> {player_list}"
    )
    try:
        await query.edit_message_text(
            lobby_text,
            parse_mode=ParseMode.HTML,
            reply_markup=join_kb,
        )
    except TelegramError:
        pass


async def _run_sudden_death_lobby_then_quiz(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
) -> None:
    try:
        await asyncio.sleep(15.0)
        session = ACTIVE_SESSIONS.get(chat_id)
        if not session or session.get("status") != "LOBBY_JOIN":
            return

        async with _get_chat_lock(chat_id):
            session["status"] = "RUNNING"
            await _persist_session_snapshot(session)

        player_count = len(session["players"])
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                f"🔒 <b>Sudden Death Arena Locked!</b> ({player_count} contender(s))\n"
                "⚡ Question 1 begins now. Good luck!"
            ),
            parse_mode=ParseMode.HTML,
        )
        await _run_quiz_loop(context, chat_id)
    except asyncio.CancelledError:
        return
    except Exception as exc:
        logger.exception(f"Error in Sudden Death lobby for chat {chat_id}: {exc}")


# =============================================================================
# 3. LIVE NATIVE QUIZ POLL LOOP, POLL ANSWER RECORDING & SMART AUTO-PAUSE
# =============================================================================


def _build_live_control_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("⏭ Next", callback_data=f"qz_ctrl:{chat_id}:next"),
                InlineKeyboardButton("⏸ Pause", callback_data=f"qz_ctrl:{chat_id}:pause"),
                InlineKeyboardButton("🛑 Stop", callback_data=f"qz_ctrl:{chat_id}:stop"),
            ]
        ]
    )


def _build_paused_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("▶️ Resume Quiz", callback_data=f"qz_ctrl:{chat_id}:resume"),
                InlineKeyboardButton("🛑 Stop Quiz", callback_data=f"qz_ctrl:{chat_id}:stop"),
            ]
        ]
    )


async def _run_quiz_loop(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    try:
        await asyncio.sleep(2.5)
        while True:
            session = ACTIVE_SESSIONS.get(chat_id)
            if not session or session.get("status") not in ("RUNNING",):
                return

            questions: List[Dict[str, Any]] = session["questions"]
            q_idx = int(session["current_q_idx"])
            total_q = len(questions)

            if q_idx >= total_q:
                await _finalize_quiz_session(context, chat_id, reason="completed")
                return

            mode = int(session["mode"])
            if mode == 2 and q_idx > 0:
                alive = [p for p in session["players"].values() if not p.get("eliminated", False)]
                if len(alive) <= 1:
                    await _finalize_quiz_session(context, chat_id, reason="sudden_death_winner")
                    return

            if mode == 3 and q_idx > 0 and len(session["players"]) > 0:
                alive = [p for p in session["players"].values() if not p.get("eliminated", False)]
                if len(alive) == 0:
                    await _finalize_quiz_session(context, chat_id, reason="all_eliminated")
                    return

            q_item = questions[q_idx]
            timer_sec = max(5, min(600, int(session["timer"])))
            correct_idx = int(q_item["answer_idx"])

            # Prepare Native Telegram Quiz Poll fields (Telegram limits: Q<=300, Opt<=100, Exp<=200)
            poll_question = _truncate(f"[{q_idx + 1}/{total_q}] {q_item['q']}", 300)
            poll_options = [_truncate(opt, 100) for opt in q_item["options"][:4]]
            short_exp = q_item.get("explanation_hi") or q_item.get("explanation_en") or ""
            poll_explanation = _truncate(short_exp, 200) if short_exp else None

            next_event = asyncio.Event()
            async with _get_chat_lock(chat_id):
                session["current_answers"] = {}
                session["question_posted_at"] = 0.0
                session["next_event"] = next_event

            poll_msg = await context.bot.send_poll(
                chat_id=chat_id,
                question=poll_question,
                options=poll_options,
                is_anonymous=False,
                type=Poll.QUIZ,
                correct_option_id=correct_idx,
                open_period=timer_sec,
                explanation=poll_explanation,
            )

            poll_id = poll_msg.poll.id if poll_msg.poll else None

            ctrl_msg = await context.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"🎮 <b>Q{q_idx + 1}/{total_q}</b> • <i>{_esc(_mode_title(mode))}</i> • ⏱ <b>{timer_sec}s</b>\n"
                    f"👑 <i>Host Controls: Next / Pause / Stop</i>"
                ),
                parse_mode=ParseMode.HTML,
                reply_markup=_build_live_control_keyboard(chat_id),
            )

            async with _get_chat_lock(chat_id):
                session["current_poll_id"] = poll_id
                session["current_poll_msg_id"] = poll_msg.message_id
                session["current_ctrl_msg_id"] = ctrl_msg.message_id
                session["question_posted_at"] = time.monotonic()
                if poll_id:
                    POLL_TO_SESSION[poll_id] = (chat_id, q_idx)

            # Wait for timer OR Host clicking "Next" early
            try:
                await asyncio.wait_for(next_event.wait(), timeout=float(timer_sec))
            except asyncio.TimeoutError:
                pass

            # Clean up poll mapping & stop poll if Host skipped early
            if poll_id:
                POLL_TO_SESSION.pop(poll_id, None)
            try:
                await context.bot.stop_poll(chat_id=chat_id, message_id=poll_msg.message_id)
            except TelegramError:
                pass

            try:
                await context.bot.edit_message_reply_markup(
                    chat_id=chat_id,
                    message_id=ctrl_msg.message_id,
                    reply_markup=None,
                )
            except TelegramError:
                pass

            session = ACTIVE_SESSIONS.get(chat_id)
            if not session or session.get("status") != "RUNNING":
                return

            await _evaluate_and_post_question_result(context, chat_id, q_idx)

            session = ACTIVE_SESSIONS.get(chat_id)
            if not session or session.get("status") != "RUNNING":
                return

            # Smart Auto-Pause if 4 consecutive questions received zero responses
            if int(session.get("zero_response_streak", 0)) >= 4:
                async with _get_chat_lock(chat_id):
                    session["status"] = "PAUSED"
                    session["current_q_idx"] = q_idx + 1
                    await _persist_session_snapshot(session)

                await context.bot.send_message(
                    chat_id=chat_id,
                    text=(
                        "⏸ <b>Smart Auto-Pause Activated</b>\n"
                        "4 consecutive questions received zero responses.\n"
                        "▶️ Any group member can tap <b>Resume Quiz</b> when ready."
                    ),
                    parse_mode=ParseMode.HTML,
                    reply_markup=_build_paused_keyboard(chat_id),
                )
                return

            async with _get_chat_lock(chat_id):
                session["current_q_idx"] = q_idx + 1
                await _persist_session_snapshot(session)

            # Brief pause so players can read explanation before next question
            await asyncio.sleep(3.0)

    except asyncio.CancelledError:
        return
    except Exception as exc:
        logger.exception(f"Fatal error in quiz loop for chat {chat_id}: {exc}")
        ACTIVE_SESSIONS.pop(chat_id, None)
        await db.delete_session(chat_id)


async def handle_poll_answer(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    poll_answer = update.poll_answer
    if not poll_answer or not poll_answer.user or not poll_answer.option_ids:
        return

    poll_id = poll_answer.poll_id
    mapping = POLL_TO_SESSION.get(poll_id)
    if not mapping:
        return

    chat_id, q_idx = mapping
    user = poll_answer.user
    opt_idx = int(poll_answer.option_ids[0])
    now_mono = time.monotonic()

    session = ACTIVE_SESSIONS.get(chat_id)
    if not session or session.get("status") != "RUNNING":
        return

    if int(session.get("current_q_idx", -1)) != q_idx:
        return

    posted_at = float(session.get("question_posted_at", 0.0))
    latency = max(0.001, now_mono - posted_at) if posted_at > 0.0 else 1.0
    mode = int(session["mode"])

    async with _get_chat_lock(chat_id):
        if mode == 2:
            if user.id not in session["players"]:
                return
            if session["players"][user.id].get("eliminated", False):
                return

        if mode == 3 and user.id in session["players"]:
            if session["players"][user.id].get("eliminated", False):
                return

        if user.id in session["current_answers"]:
            return

        if user.id not in session["players"]:
            session["players"][user.id] = _init_player_record(
                user.id, user.full_name, user.username or "", mode=mode
            )

        session["current_answers"][user.id] = {
            "opt_idx": opt_idx,
            "latency": round(latency, 3),
        }

    asyncio.create_task(db.upsert_user(user.id, user.full_name, user.username or ""))


async def _evaluate_and_post_question_result(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    q_idx: int,
) -> None:
    session = ACTIVE_SESSIONS.get(chat_id)
    if not session:
        return

    q_item = session["questions"][q_idx]
    correct_idx = int(q_item["answer_idx"])
    correct_letter = OPTION_LETTERS[correct_idx]
    correct_text = q_item["options"][correct_idx]
    mode = int(session["mode"])
    neg_mark = float(session.get("negative_marking", 0.0))
    timer_sec = float(session["timer"])

    fastest_responder: Optional[Tuple[Dict[str, Any], float, int]] = None
    eliminated_now: List[Dict[str, Any]] = []

    async with _get_chat_lock(chat_id):
        answers: Dict[int, Dict[str, Any]] = dict(session.get("current_answers", {}))
        if len(answers) == 0:
            session["zero_response_streak"] = int(session.get("zero_response_streak", 0)) + 1
        else:
            session["zero_response_streak"] = 0

        for uid, ans_info in answers.items():
            player = session["players"].get(uid)
            if not player or player.get("eliminated", False):
                continue

            chosen = int(ans_info["opt_idx"])
            lat = float(ans_info["latency"])
            player["total_time"] = round(float(player["total_time"]) + lat, 3)

            if chosen == correct_idx:
                player["correct"] = int(player["correct"]) + 1
                if mode == 4:
                    if lat < 3.0:
                        speed_bonus = 50
                    elif lat < 6.0:
                        speed_bonus = 30
                    elif lat < 10.0:
                        speed_bonus = 10
                    else:
                        speed_bonus = 0
                    gained = 100 + speed_bonus
                    player["score"] = float(player["score"]) + gained
                    if fastest_responder is None or lat < fastest_responder[1]:
                        fastest_responder = (player, lat, gained)
                else:
                    player["score"] = round(float(player["score"]) + 1.0, 2)
            else:
                player["wrong"] = int(player["wrong"]) + 1
                player["wrong_or_skipped"].append(
                    {
                        "q_num": q_item["q_num"],
                        "q": q_item["q"],
                        "options": q_item["options"],
                        "user_choice": OPTION_LETTERS[chosen],
                        "correct_idx": correct_idx,
                        "explanation_hi": q_item.get("explanation_hi", ""),
                        "explanation_en": q_item.get("explanation_en", ""),
                    }
                )

                if mode == 1:
                    player["score"] = round(float(player["score"]) - neg_mark, 2)
                elif mode == 2:
                    player["hearts"] = 0
                    player["eliminated"] = True
                    eliminated_now.append(player)
                elif mode == 3:
                    player["hearts"] = max(0, int(player["hearts"]) - 1)
                    if player["hearts"] <= 0:
                        player["eliminated"] = True
                        eliminated_now.append(player)

        for uid, player in session["players"].items():
            if uid in answers or player.get("eliminated", False):
                continue

            player["unattempted"] = int(player["unattempted"]) + 1
            player["total_time"] = round(float(player["total_time"]) + timer_sec, 3)
            player["wrong_or_skipped"].append(
                {
                    "q_num": q_item["q_num"],
                    "q": q_item["q"],
                    "options": q_item["options"],
                    "user_choice": "Skipped / Timeout",
                    "correct_idx": correct_idx,
                    "explanation_hi": q_item.get("explanation_hi", ""),
                    "explanation_en": q_item.get("explanation_en", ""),
                }
            )

            if mode == 2:
                player["hearts"] = 0
                player["eliminated"] = True
                eliminated_now.append(player)
            elif mode == 3:
                player["hearts"] = max(0, int(player["hearts"]) - 1)
                if player["hearts"] <= 0:
                    player["eliminated"] = True
                    eliminated_now.append(player)

    exp_hi = q_item.get("explanation_hi", "").strip()
    exp_en = q_item.get("explanation_en", "").strip()
    if not exp_hi or not exp_en:
        try:
            generated = await ai_engine.generate_bilingual_explanation(
                q_item["q"], q_item["options"], correct_idx
            )
            if not exp_hi:
                exp_hi = generated.get("explanation_hi", "")
                q_item["explanation_hi"] = exp_hi
            if not exp_en:
                exp_en = generated.get("explanation_en", "")
                q_item["explanation_en"] = exp_en
        except Exception as exc:
            logger.warning(f"On-the-fly explanation generation skipped: {exc}")

    lines = [
        f"⏰ <b>Q{q_idx + 1} Explanation &amp; Result</b>",
        f"✅ <b>Correct Answer: ({correct_letter}) {_esc(correct_text)}</b>",
    ]

    if mode == 4:
        if fastest_responder:
            f_player, f_lat, f_pts = fastest_responder
            lines.append(
                f"⚡ <b>Fastest Finger:</b> {_format_user_display(f_player)} "
                f"in <b>{f_lat:.3f}s</b> (+{f_pts} pts)"
            )
        else:
            lines.append("⚡ <b>Fastest Finger:</b> No correct answers on this question.")

    if mode in (2, 3) and eliminated_now:
        elim_names = ", ".join(_format_user_display(p) for p in eliminated_now[:15])
        lines.append(f"💀 <b>Eliminated:</b> {elim_names}")

    if exp_hi or exp_en:
        lines.append("━━━━━━━━━━━━━━━━━━━━")
        if exp_hi:
            lines.append(f"📖 <b>व्याख्या:</b> {_esc(exp_hi)}")
        if exp_en:
            lines.append(f"💡 <b>Explanation:</b> {_esc(exp_en)}")

    report_kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🚩 Report Question",
                    callback_data=f"qz_rep:{session['quiz_id']}:{q_idx}",
                )
            ]
        ]
    )

    await context.bot.send_message(
        chat_id=chat_id,
        text="\n".join(lines),
        parse_mode=ParseMode.HTML,
        reply_markup=report_kb,
    )


# =============================================================================
# 4. CONTROLS (NEXT / PAUSE / STOP = OWNER ONLY | RESUME = ANY MEMBER)
# =============================================================================


async def _handle_control_click(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    action: str,
) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return

    session = ACTIVE_SESSIONS.get(chat_id)
    if not session:
        await query.answer("No active quiz session found in this group.", show_alert=True)
        return

    # Next, Pause, Stop are Owner/Admin only; Resume can be clicked by ANY member
    if action != "resume":
        if user.id != int(session["host_id"]) and user.id != config.ADMIN_ID:
            await query.answer(
                f"⛔ Owner-Only Control: Only {session['host_name']} can use Next, Pause, or Stop!",
                show_alert=True,
            )
            return

    if action == "next":
        if session.get("status") != "RUNNING":
            await query.answer("Quiz is not currently running.", show_alert=True)
            return
        next_ev: Optional[asyncio.Event] = session.get("next_event")
        if next_ev and not next_ev.is_set():
            next_ev.set()
            await query.answer("⏭ Moving to next question...", show_alert=False)
        else:
            await query.answer("⏳ Already moving to next question...", show_alert=False)

    elif action == "pause":
        if session.get("status") != "RUNNING":
            await query.answer("Quiz is not currently running.", show_alert=True)
            return

        await query.answer("⏸ Quiz Paused!")
        poll_id = session.get("current_poll_id")
        if poll_id:
            POLL_TO_SESSION.pop(poll_id, None)
        poll_msg_id = session.get("current_poll_msg_id")
        if poll_msg_id:
            try:
                await context.bot.stop_poll(chat_id=chat_id, message_id=poll_msg_id)
            except TelegramError:
                pass

        await _cancel_session_task(session)
        async with _get_chat_lock(chat_id):
            session["status"] = "PAUSED"
            session["current_q_idx"] = int(session["current_q_idx"]) + 1
            await _persist_session_snapshot(session)

        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass

        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                f"⏸ <b>Quiz Paused by Host {_esc(user.full_name)}</b>\n"
                f"Completed {session['current_q_idx']}/{len(session['questions'])} questions.\n"
                "▶️ <i>Any group member can tap Resume Quiz to continue.</i>"
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=_build_paused_keyboard(chat_id),
        )

    elif action == "resume":
        if session.get("status") != "PAUSED":
            await query.answer("Quiz is not paused.", show_alert=True)
            return

        await query.answer("▶️ Resuming Quiz!")
        async with _get_chat_lock(chat_id):
            session["status"] = "RUNNING"
            session["zero_response_streak"] = 0
            await _persist_session_snapshot(session)

        try:
            await query.edit_message_text(
                f"▶️ <b>Quiz Resumed by {_esc(user.full_name)}!</b>\n"
                "Next question arriving in 2 seconds...",
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass

        session["task"] = asyncio.create_task(_run_quiz_loop(context, chat_id))

    elif action == "stop":
        await query.answer("🛑 Stopping Quiz...")
        prev_status = session.get("status")
        poll_id = session.get("current_poll_id")
        if poll_id:
            POLL_TO_SESSION.pop(poll_id, None)
        poll_msg_id = session.get("current_poll_msg_id")
        if poll_msg_id:
            try:
                await context.bot.stop_poll(chat_id=chat_id, message_id=poll_msg_id)
            except TelegramError:
                pass

        await _cancel_session_task(session)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass

        if prev_status in ("LOBBY_MODE", "LOBBY_JOIN"):
            ACTIVE_SESSIONS.pop(chat_id, None)
            await db.delete_session(chat_id)
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"🛑 Quiz launch cancelled by host <b>{_esc(user.full_name)}</b>.",
                parse_mode=ParseMode.HTML,
            )
        else:
            await _finalize_quiz_session(context, chat_id, reason="stopped_by_host")


async def _handle_report_question(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    quiz_id: str,
    q_idx: int,
) -> None:
    query = update.callback_query
    user = update.effective_user
    chat = update.effective_chat
    if not query or not user:
        return

    await query.answer(
        "🚩 Question reported to Admin for review! Thank you.",
        show_alert=True,
    )

    if not config.ADMIN_ID:
        return

    quiz_doc = await db.get_quiz(quiz_id)
    q_preview = ""
    if quiz_doc and 0 <= q_idx < len(quiz_doc.get("questions", [])):
        q_obj = quiz_doc["questions"][q_idx]
        opts = q_obj.get("options", [])
        ans_i = int(q_obj.get("answer_idx", 0))
        opt_lines = "\n".join(
            f"  ({OPTION_LETTERS[i]}) {_esc(opts[i])}"
            for i in range(min(4, len(opts)))
        )
        q_preview = (
            f"\n\n<b>Question #{q_idx + 1}:</b> {_esc(q_obj.get('q', ''))}\n"
            f"{opt_lines}\n"
            f"<b>Marked Answer:</b> ({OPTION_LETTERS[ans_i]})"
        )

    username_str = f"@{user.username}" if user.username else "No username"
    chat_info = f"{_esc(chat.title)} (<code>{chat.id}</code>)" if chat else "Unknown Chat"

    admin_msg = (
        "🚩 <b>QUESTION ERROR REPORT</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 <b>Quiz ID:</b> <code>{_esc(quiz_id)}</code>\n"
        f"🔢 <b>Question Index:</b> Q{q_idx + 1} (0-based: <code>{q_idx}</code>)\n"
        f"👤 <b>Reporter:</b> {_esc(user.full_name)} ({_esc(username_str)} | <code>{user.id}</code>)\n"
        f"💬 <b>Group:</b> {chat_info}"
        f"{q_preview}"
    )

    try:
        await context.bot.send_message(
            chat_id=config.ADMIN_ID,
            text=admin_msg,
            parse_mode=ParseMode.HTML,
        )
    except TelegramError as exc:
        logger.warning(f"Could not deliver question report to ADMIN_ID {config.ADMIN_ID}: {exc}")


# =============================================================================
# 5. POST-QUIZ DELIVERABLES (LEADERBOARD + SCORECARD + CERTIFICATES + PDF + HTML + DM)
# =============================================================================


async def _finalize_quiz_session(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    reason: str = "completed",
) -> None:
    session = ACTIVE_SESSIONS.pop(chat_id, None)
    await db.delete_session(chat_id)
    if not session:
        return

    session["status"] = "ENDED"
    ranked_players = _compute_rankings(session)
    quiz_id = session["quiz_id"]
    quiz_title = session["title"]
    questions = session.get("questions", [])

    for p in ranked_players:
        try:
            await db.record_attempt(
                quiz_id=quiz_id,
                user_id=int(p["user_id"]),
                name=str(p["name"]),
                score=float(p["score"]),
                correct=int(p["correct"]),
                wrong=int(p["wrong"]),
                unattempted=int(p["unattempted"]),
                time_taken=float(p["total_time"]),
                username=str(p.get("username", "")),
                mode=f"live_mode_{session['mode']}",
            )
        except Exception as exc:
            logger.error(f"Failed recording attempt for user {p.get('user_id')}: {exc}")

    # 1. Final Leaderboard
    lb_text = _format_leaderboard_text(session, is_final=True)
    if reason == "sudden_death_winner" and ranked_players:
        lb_text = (
            f"👑 <b>SUDDEN DEATH CHAMPION: {_format_user_display(ranked_players[0])}!</b>\n\n"
            + lb_text
        )
    elif reason == "stopped_by_host":
        lb_text = "🛑 <b>Quiz Ended Early by Host</b>\n\n" + lb_text

    await context.bot.send_message(
        chat_id=chat_id,
        text=lb_text,
        parse_mode=ParseMode.HTML,
    )

    if ranked_players:
        # 2. Visual PNG Scorecard
        try:
            top_p = ranked_players[0]
            scorecard_payload = {
                "name": top_p["name"],
                "correct": top_p["correct"],
                "wrong": top_p["wrong"],
                "unattempted": top_p["unattempted"],
                "score": top_p["score"],
                "time_taken": top_p["total_time"],
                "leaderboard": ranked_players[:5],
            }
            scorecard_bytes = await asyncio.to_thread(
                media_generator.generate_visual_scorecard,
                quiz_title,
                scorecard_payload,
            )
            await context.bot.send_photo(
                chat_id=chat_id,
                photo=InputFile(io.BytesIO(scorecard_bytes), filename=f"scorecard_{quiz_id}.png"),
                caption=f"📊 <b>Performance Analytics — {_esc(quiz_title)}</b>",
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            logger.error(f"Failed sending visual scorecard for chat {chat_id}: {exc}")

        # 3. Top-3 Certificates
        rank_labels = {1: "🥇 1st Place (Gold)", 2: "🥈 2nd Place (Silver)", 3: "🥉 3rd Place (Bronze)"}
        for rank_idx, player in enumerate(ranked_players[:3], start=1):
            try:
                attempted = int(player["correct"]) + int(player["wrong"])
                accuracy = (float(player["correct"]) / attempted * 100.0) if attempted > 0 else 0.0
                cert_bytes = await asyncio.to_thread(
                    media_generator.generate_winner_certificate,
                    rank_idx,
                    str(player["name"]),
                    quiz_title,
                    float(player["score"]),
                    accuracy,
                )
                await context.bot.send_photo(
                    chat_id=chat_id,
                    photo=InputFile(
                        io.BytesIO(cert_bytes),
                        filename=f"certificate_rank{rank_idx}_{quiz_id}.png",
                    ),
                    caption=(
                        f"{rank_labels[rank_idx]} Certificate awarded to "
                        f"{_format_user_display(player)}!"
                    ),
                    parse_mode=ParseMode.HTML,
                )
            except Exception as exc:
                logger.error(f"Failed generating/sending rank {rank_idx} certificate: {exc}")

        # 4. Personal DM Revision Notes
        asyncio.create_task(
            _send_personal_revision_notes(context, quiz_id, quiz_title, ranked_players)
        )

    # 5. Explanation Notes PDF (Layout Style 3: Question + Answer + Bilingual Explanation)
    if questions:
        try:
            pdf_quiz_doc = {
                "quiz_id": quiz_id,
                "title": quiz_title,
                "topic": session.get("topic", "General"),
                "questions": questions,
            }
            pdf_bytes = await asyncio.to_thread(
                media_generator.generate_branded_test_pdf,
                pdf_quiz_doc,
                3,
                quiz_title,
                session.get("topic", "Explanation Notes"),
                quiz_title,
                None,
            )
            await context.bot.send_document(
                chat_id=chat_id,
                document=InputFile(io.BytesIO(pdf_bytes), filename=f"{quiz_id}_Explanation_Notes.pdf"),
                caption=f"📄 <b>Explanation Notes PDF — {_esc(quiz_title)}</b>",
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            logger.error(f"Failed generating/sending explanation PDF for chat {chat_id}: {exc}")

        # 6. Offline Interactive HTML (CBT Mode + Practice Mode + Retest Mode)
        try:
            html_bytes = await asyncio.to_thread(
                _generate_offline_cbt_html,
                quiz_id,
                quiz_title,
                session.get("topic", "General"),
                int(session.get("timer", 30)),
                float(session.get("negative_marking", 0.0)),
                questions,
            )
            await context.bot.send_document(
                chat_id=chat_id,
                document=InputFile(
                    io.BytesIO(html_bytes),
                    filename=f"{quiz_id}_CBT_Practice_Retest.html",
                ),
                caption=(
                    f"🖥️ <b>Offline Interactive HTML — {_esc(quiz_title)}</b>\n"
                    "<i>Includes: CBT Mode • Practice Mode • Retest Mode + Full Explanations</i>"
                ),
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            logger.error(f"Failed generating/sending offline HTML for chat {chat_id}: {exc}")


async def _send_personal_revision_notes(
    context: ContextTypes.DEFAULT_TYPE,
    quiz_id: str,
    quiz_title: str,
    players: List[Dict[str, Any]],
) -> None:
    for p in players:
        uid = int(p["user_id"])
        mistakes: List[Dict[str, Any]] = p.get("wrong_or_skipped", [])
        if not mistakes:
            try:
                await context.bot.send_message(
                    chat_id=uid,
                    text=(
                        f"🌟 <b>Flawless Performance in {_esc(quiz_title)}!</b>\n"
                        f"Score: <b>{float(p['score']):.2f}</b> | Zero wrong or skipped questions!"
                    ),
                    parse_mode=ParseMode.HTML,
                )
            except (Forbidden, TelegramError):
                pass
            continue

        header = (
            f"📒 <b>PERSONAL REVISION NOTES — {_esc(quiz_title)}</b>\n"
            f"🆔 Quiz ID: <code>{_esc(quiz_id)}</code>  |  "
            f"Score: <b>{float(p['score']):.2f}</b> (✅{p['correct']} ❌{p['wrong']} ⏭{p['unattempted']})\n"
            f"Reviewing your <b>{len(mistakes)}</b> wrong/skipped question(s):\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
        )

        chunks: List[str] = []
        current_chunk = header

        for idx, m in enumerate(mistakes, start=1):
            c_idx = int(m["correct_idx"])
            c_letter = OPTION_LETTERS[c_idx]
            c_text = m["options"][c_idx]
            exp_hi = str(m.get("explanation_hi", "")).strip()
            exp_en = str(m.get("explanation_en", "")).strip()

            entry_lines = [
                f"<b>{idx}. [Q{m['q_num']}] {_esc(m['q'])}</b>",
                f"❌ Your Choice: <i>{_esc(m['user_choice'])}</i>",
                f"✅ Correct: <b>({c_letter}) {_esc(c_text)}</b>",
            ]
            if exp_hi:
                entry_lines.append(f"📖 व्याख्या: {_esc(exp_hi)}")
            if exp_en:
                entry_lines.append(f"💡 Explanation: {_esc(exp_en)}")
            entry_lines.append("")

            entry_block = "\n".join(entry_lines) + "\n"
            if len(current_chunk) + len(entry_block) > 3800:
                chunks.append(current_chunk)
                current_chunk = entry_block
            else:
                current_chunk += entry_block

        if current_chunk.strip():
            chunks.append(current_chunk)

        for chunk in chunks:
            try:
                await context.bot.send_message(
                    chat_id=uid,
                    text=chunk,
                    parse_mode=ParseMode.HTML,
                )
                await asyncio.sleep(0.15)
            except (Forbidden, BadRequest, TelegramError):
                break


# =============================================================================
# 6. UNIFIED CALLBACK & POLL ANSWER ROUTER FOR QUIZ ENGINE
# =============================================================================


async def quiz_engine_callback_router(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    if not query or not query.data:
        return

    data = query.data
    parts = data.split(":")

    try:
        if parts[0] == "qz_mode" and len(parts) == 3:
            await _handle_mode_selection(update, context, int(parts[1]), int(parts[2]))
        elif parts[0] == "qz_join" and len(parts) == 2:
            await _handle_sudden_death_join(update, context, int(parts[1]))
        elif parts[0] == "qz_ctrl" and len(parts) == 3:
            await _handle_control_click(update, context, int(parts[1]), parts[2])
        elif parts[0] == "qz_rep" and len(parts) == 3:
            await _handle_report_question(update, context, parts[1], int(parts[2]))
    except Exception as exc:
        logger.exception(f"Callback error for data='{data}': {exc}")
        try:
            await query.answer("⚠️ Action could not be processed.", show_alert=False)
        except TelegramError:
            pass


def register_quiz_engine_handlers(application: Any) -> None:
    application.add_handler(CommandHandler("launch", cmd_launch))
    application.add_handler(PollAnswerHandler(handle_poll_answer))
    application.add_handler(
        CallbackQueryHandler(
            quiz_engine_callback_router,
            pattern=r"^qz_(?:mode|join|ctrl|rep):",
        )
    )
