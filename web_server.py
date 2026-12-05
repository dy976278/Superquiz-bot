import asyncio
import hashlib
import hmac
import html
import json
import logging
import random
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import config
from database import db

logger = logging.getLogger("QuizBotWebServer")

WEBAPP_DIR: Path = config.BASE_DIR / "webapp"
WEBAPP_INDEX: Path = WEBAPP_DIR / "index.html"

OPTION_LETTERS = ["A", "B", "C", "D"]


# =============================================================================
# PYDANTIC REQUEST SCHEMAS
# =============================================================================


class SubmitQuizPayload(BaseModel):
    quiz_id: str = Field(..., min_length=1, max_length=32)
    user_id: int = Field(default=0)
    name: str = Field(default="WebApp Candidate", max_length=120)
    username: str = Field(default="", max_length=120)
    score: float = Field(default=0.0)
    correct: int = Field(default=0, ge=0)
    wrong: int = Field(default=0, ge=0)
    unattempted: int = Field(default=0, ge=0)
    time_taken: float = Field(default=0.0, ge=0.0)
    mode: str = Field(default="webapp_exam", max_length=40)
    init_data: Optional[str] = Field(default=None)


class ReportQuestionPayload(BaseModel):
    quiz_id: str = Field(..., min_length=1, max_length=32)
    question_index: int = Field(..., ge=0)
    user_id: int = Field(default=0)
    user_name: str = Field(default="WebApp User", max_length=120)
    reason: str = Field(default="Reported from CBT WebApp", max_length=1000)


# =============================================================================
# TELEGRAM WEBAPP INITDATA HMAC-SHA256 VALIDATION
# =============================================================================


def verify_telegram_init_data(init_data: str, bot_token: str) -> Optional[Dict[str, Any]]:
    if not init_data or not bot_token:
        return None
    try:
        parsed_pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed_pairs.pop("hash", None)
        if not received_hash:
            return None

        data_check_string = "\n".join(
            f"{k}={v}" for k, v in sorted(parsed_pairs.items(), key=lambda x: x[0])
        )
        secret_key = hmac.new(
            key=b"WebAppData",
            msg=bot_token.encode("utf-8"),
            digestmod=hashlib.sha256,
        ).digest()
        calculated_hash = hmac.new(
            key=secret_key,
            msg=data_check_string.encode("utf-8"),
            digestmod=hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(calculated_hash, received_hash):
            return None

        if "user" in parsed_pairs:
            parsed_pairs["user_obj"] = json.loads(parsed_pairs["user"])
        return parsed_pairs
    except Exception as exc:
        logger.warning(f"Telegram initData verification failed: {exc}")
        return None


# =============================================================================
# SHUFFLE HELPER FOR /api/quiz/{quiz_id}
# =============================================================================


def _prepare_webapp_questions(quiz_doc: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw_qs = [dict(q) for q in quiz_doc.get("questions", [])]
    if quiz_doc.get("shuffle_q", False):
        random.shuffle(raw_qs)

    prepared: List[Dict[str, Any]] = []
    for q in raw_qs:
        opts = list(q.get("options", ["", "", "", ""]))[:4]
        while len(opts) < 4:
            opts.append("")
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
                "q": str(q.get("q", "")).strip(),
                "options": opts,
                "answer_idx": ans_idx,
                "explanation_hi": str(q.get("explanation_hi", "")).strip(),
                "explanation_en": str(q.get("explanation_en", "")).strip(),
            }
        )
    return prepared


# =============================================================================
# BACKGROUND KEEP-ALIVE PINGER (EVERY 10 MINUTES)
# =============================================================================


async def keep_alive_pinger() -> None:
    if not config.RENDER_URL:
        logger.info("RENDER_URL not set; keep_alive_pinger standing by idle.")
        return

    health_url = f"{config.RENDER_URL}/health"
    logger.info(f"Started background keep-alive pinger targeting {health_url} every 10 minutes.")

    async with httpx.AsyncClient(timeout=15.0) as client:
        while True:
            try:
                await asyncio.sleep(600)  # 10 minutes
                resp = await client.get(health_url)
                logger.debug(f"Keep-alive ping status: {resp.status_code}")
            except asyncio.CancelledError:
                logger.info("Keep-alive pinger cancelled cleanly.")
                break
            except Exception as exc:
                logger.warning(f"Keep-alive self-ping warning: {exc}")


# =============================================================================
# FASTAPI APPLICATION SETUP
# =============================================================================


def create_fastapi_app() -> FastAPI:
    app = FastAPI(
        title="Telegram CBT Quiz WebApp & API",
        version="1.0.0",
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    if WEBAPP_DIR.exists():
        app.mount("/webapp/static", StaticFiles(directory=str(WEBAPP_DIR)), name="webapp_static")

    @app.get("/", response_class=JSONResponse)
    async def root_status() -> Dict[str, str]:
        return {"status": "alive"}

    @app.get("/health", response_class=JSONResponse)
    async def health_check() -> Dict[str, str]:
        return {"status": "alive"}

    @app.get("/webapp", response_class=HTMLResponse)
    async def serve_webapp() -> FileResponse:
        if not WEBAPP_INDEX.exists():
            raise HTTPException(status_code=404, detail="CBT WebApp index.html not found.")
        return FileResponse(str(WEBAPP_INDEX), media_type="text/html")

    @app.get("/api/quiz/{quiz_id}", response_class=JSONResponse)
    async def get_quiz_endpoint(quiz_id: str) -> Dict[str, Any]:
        qid = quiz_id.strip().upper()
        quiz_doc = await db.get_quiz(qid)
        if not quiz_doc:
            raise HTTPException(status_code=404, detail=f"Quiz '{qid}' not found.")

        prepared_questions = _prepare_webapp_questions(quiz_doc)
        return {
            "quiz_id": quiz_doc["quiz_id"],
            "title": quiz_doc["title"],
            "topic": quiz_doc.get("topic", "General"),
            "timer": int(quiz_doc.get("timer", 30)),
            "negative_marking": float(quiz_doc.get("negative_marking", 0.0)),
            "shuffle_q": bool(quiz_doc.get("shuffle_q", False)),
            "shuffle_opt": bool(quiz_doc.get("shuffle_opt", False)),
            "question_count": len(prepared_questions),
            "questions": prepared_questions,
        }

    @app.post("/api/submit", response_class=JSONResponse)
    async def submit_quiz_endpoint(
        payload: SubmitQuizPayload,
        request: Request,
        x_telegram_init_data: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        qid = payload.quiz_id.strip().upper()
        quiz_doc = await db.get_quiz(qid)
        if not quiz_doc:
            raise HTTPException(status_code=404, detail=f"Quiz '{qid}' not found.")

        raw_init = payload.init_data or x_telegram_init_data or ""
        verified_data = verify_telegram_init_data(raw_init, config.BOT_TOKEN)

        resolved_user_id = int(payload.user_id)
        resolved_name = payload.name.strip() or "WebApp Candidate"
        resolved_username = payload.username.strip()

        if verified_data and isinstance(verified_data.get("user_obj"), dict):
            u_obj = verified_data["user_obj"]
            resolved_user_id = int(u_obj.get("id", resolved_user_id))
            full_name = " ".join(
                filter(None, [u_obj.get("first_name"), u_obj.get("last_name")])
            ).strip()
            if full_name:
                resolved_name = full_name
            resolved_username = str(u_obj.get("username", resolved_username))

        total_q = max(1, len(quiz_doc.get("questions", [])))
        correct = max(0, int(payload.correct))
        wrong = max(0, int(payload.wrong))
        unattempted = max(0, int(payload.unattempted))
        neg_mark = float(quiz_doc.get("negative_marking", 0.0)) if "exam" in payload.mode else 0.0

        computed_score = round((correct * 1.0) - (wrong * neg_mark), 2)
        attempted = correct + wrong
        accuracy = round((correct / attempted) * 100.0, 1) if attempted > 0 else 0.0
        avg_time_per_q = round(float(payload.time_taken) / total_q, 2)

        if resolved_user_id > 0:
            await db.upsert_user(
                user_id=resolved_user_id,
                name=resolved_name,
                username=resolved_username,
            )
            await db.record_attempt(
                quiz_id=qid,
                user_id=resolved_user_id,
                name=resolved_name,
                score=computed_score,
                correct=correct,
                wrong=wrong,
                unattempted=unattempted,
                time_taken=float(payload.time_taken),
                username=resolved_username,
                mode=payload.mode,
            )

        leaderboard = await db.get_quiz_leaderboard(qid, limit=10)
        rank = next(
            (idx for idx, entry in enumerate(leaderboard, start=1) if int(entry.get("user_id", -1)) == resolved_user_id),
            None,
        )

        return {
            "status": "recorded",
            "validated_telegram": bool(verified_data),
            "quiz_id": qid,
            "score": computed_score,
            "accuracy": accuracy,
            "correct": correct,
            "wrong": wrong,
            "unattempted": unattempted,
            "time_taken": round(float(payload.time_taken), 2),
            "avg_time_per_question": avg_time_per_q,
            "rank": rank,
            "leaderboard": leaderboard,
        }

    @app.post("/api/report", response_class=JSONResponse)
    async def report_question_endpoint(payload: ReportQuestionPayload) -> Dict[str, Any]:
        qid = payload.quiz_id.strip().upper()
        q_idx = int(payload.question_index)
        quiz_doc = await db.get_quiz(qid)
        if not quiz_doc:
            raise HTTPException(status_code=404, detail=f"Quiz '{qid}' not found.")

        questions = quiz_doc.get("questions", [])
        q_preview = ""
        if 0 <= q_idx < len(questions):
            q_obj = questions[q_idx]
            opts = q_obj.get("options", [])
            ans_i = int(q_obj.get("answer_idx", 0))
            opt_lines = "\n".join(
                f"  ({OPTION_LETTERS[i]}) {html.escape(str(opts[i]))}"
                for i in range(min(4, len(opts)))
            )
            q_preview = (
                f"\n\n<b>Question #{q_idx + 1}:</b> {html.escape(str(q_obj.get('q', '')))}\n"
                f"{opt_lines}\n"
                f"<b>Marked Answer:</b> ({OPTION_LETTERS[ans_i]})"
            )

        if config.ADMIN_ID and config.BOT_TOKEN:
            alert_text = (
                "🚩 <b>CBT WEBAPP QUESTION REPORT</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"🆔 <b>Quiz ID:</b> <code>{html.escape(qid)}</code> ({html.escape(quiz_doc.get('title', ''))})\n"
                f"🔢 <b>Question Index:</b> Q{q_idx + 1} (0-based: <code>{q_idx}</code>)\n"
                f"👤 <b>Reporter:</b> {html.escape(payload.user_name)} (<code>{payload.user_id}</code>)\n"
                f"📝 <b>Reason:</b> {html.escape(payload.reason)}"
                f"{q_preview}"
            )
            tg_url = f"https://api.telegram.org/bot{config.BOT_TOKEN}/sendMessage"
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    await client.post(
                        tg_url,
                        json={
                            "chat_id": config.ADMIN_ID,
                            "text": alert_text,
                            "parse_mode": "HTML",
                        },
                    )
            except Exception as exc:
                logger.error(f"Failed forwarding WebApp report to ADMIN_ID: {exc}")

        return {"status": "reported", "quiz_id": qid, "question_index": q_idx}

    return app


app = create_fastapi_app()
