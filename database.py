import asyncio
import json
import logging
import random
import string
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import aiosqlite
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ASCENDING, DESCENDING

import config

logger = logging.getLogger("QuizBotDatabase")


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _generate_quiz_id() -> str:
    digits = "".join(random.choices(string.digits, k=4))
    return f"QZ{digits}"


class DatabaseManager:
    def __init__(self) -> None:
        self.mongo_client: Optional[AsyncIOMotorClient] = None
        self.db = None
        self.sqlite_conn: Optional[aiosqlite.Connection] = None
        self.use_mongo: bool = False
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        if config.MONGO_URL:
            try:
                client = AsyncIOMotorClient(
                    config.MONGO_URL,
                    serverSelectionTimeoutMS=5000,
                    connectTimeoutMS=5000,
                )
                await client.admin.command("ping")
                self.mongo_client = client
                self.db = client[config.DB_NAME]
                await self._ensure_mongo_indexes()
                self.use_mongo = True
                logger.info("Connected to MongoDB successfully.")
                return
            except Exception as exc:
                logger.error(f"MongoDB connection failed ({exc}). Falling back to SQLite.")

        await self._init_sqlite()

    async def _ensure_mongo_indexes(self) -> None:
        assert self.db is not None
        await self.db.users.create_index([("user_id", ASCENDING)], unique=True)
        await self.db.quizzes.create_index([("quiz_id", ASCENDING)], unique=True)
        await self.db.quizzes.create_index([("creator_id", ASCENDING)])
        await self.db.quizzes.create_index([("is_public", ASCENDING)])
        await self.db.sessions.create_index([("chat_id", ASCENDING)], unique=True)
        await self.db.leaderboard.create_index([("quiz_id", ASCENDING), ("score", DESCENDING), ("time_taken", ASCENDING)])
        await self.db.leaderboard.create_index([("user_id", ASCENDING)])

    async def _init_sqlite(self) -> None:
        self.use_mongo = False
        self.sqlite_conn = await aiosqlite.connect(str(config.SQLITE_DB_PATH))
        self.sqlite_conn.row_factory = aiosqlite.Row
        await self.sqlite_conn.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                username TEXT DEFAULT '',
                is_allowed INTEGER DEFAULT 0,
                total_quizzes INTEGER DEFAULT 0,
                total_correct INTEGER DEFAULT 0,
                total_wrong INTEGER DEFAULT 0,
                avg_time REAL DEFAULT 0.0,
                created_at TEXT,
                updated_at TEXT
            );

            CREATE TABLE IF NOT EXISTS quizzes (
                quiz_id TEXT PRIMARY KEY,
                creator_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                topic TEXT DEFAULT 'General',
                timer INTEGER DEFAULT 30,
                negative_marking REAL DEFAULT 0.0,
                shuffle_q INTEGER DEFAULT 0,
                shuffle_opt INTEGER DEFAULT 0,
                is_public INTEGER DEFAULT 1,
                questions_json TEXT NOT NULL,
                created_at TEXT,
                updated_at TEXT
            );

            CREATE TABLE IF NOT EXISTS sessions (
                chat_id INTEGER PRIMARY KEY,
                session_json TEXT NOT NULL,
                updated_at TEXT
            );

            CREATE TABLE IF NOT EXISTS leaderboard (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                quiz_id TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                username TEXT DEFAULT '',
                score REAL NOT NULL,
                correct INTEGER DEFAULT 0,
                wrong INTEGER DEFAULT 0,
                unattempted INTEGER DEFAULT 0,
                time_taken REAL DEFAULT 0.0,
                mode TEXT DEFAULT 'telegram',
                submitted_at TEXT
            );
            """
        )
        await self.sqlite_conn.commit()
        logger.info(f"Initialized local SQLite fallback DB at {config.SQLITE_DB_PATH}")

    async def close(self) -> None:
        if self.mongo_client:
            self.mongo_client.close()
        if self.sqlite_conn:
            await self.sqlite_conn.close()

    # =========================================================================
    # USERS CRUD
    # =========================================================================

    async def upsert_user(
        self,
        user_id: int,
        name: str,
        username: str = "",
        is_allowed: Optional[bool] = None,
    ) -> Dict[str, Any]:
        now = _utcnow_iso()
        default_allowed = (
            is_allowed
            if is_allowed is not None
            else (user_id == config.ADMIN_ID or user_id in config.ALLOWED_USERS or not config.ALLOWED_USERS_ONLY)
        )

        if self.use_mongo and self.db is not None:
            existing = await self.db.users.find_one({"user_id": user_id}, {"_id": 0})
            if existing:
                update_fields: Dict[str, Any] = {
                    "name": name,
                    "username": username or "",
                    "updated_at": now,
                }
                if is_allowed is not None:
                    update_fields["is_allowed"] = bool(is_allowed)
                await self.db.users.update_one({"user_id": user_id}, {"$set": update_fields})
                existing.update(update_fields)
                return existing

            doc = {
                "user_id": int(user_id),
                "name": name,
                "username": username or "",
                "is_allowed": bool(default_allowed),
                "total_quizzes": 0,
                "total_correct": 0,
                "total_wrong": 0,
                "avg_time": 0.0,
                "created_at": now,
                "updated_at": now,
            }
            await self.db.users.insert_one(dict(doc))
            return doc

        assert self.sqlite_conn is not None
        async with self._lock:
            cur = await self.sqlite_conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
            row = await cur.fetchone()
            if row:
                allowed_val = int(is_allowed) if is_allowed is not None else row["is_allowed"]
                await self.sqlite_conn.execute(
                    """
                    UPDATE users
                    SET name = ?, username = ?, is_allowed = ?, updated_at = ?
                    WHERE user_id = ?
                    """,
                    (name, username or "", allowed_val, now, user_id),
                )
                await self.sqlite_conn.commit()
            else:
                await self.sqlite_conn.execute(
                    """
                    INSERT INTO users (
                        user_id, name, username, is_allowed,
                        total_quizzes, total_correct, total_wrong, avg_time,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 0, 0, 0, 0.0, ?, ?)
                    """,
                    (user_id, name, username or "", int(default_allowed), now, now),
                )
                await self.sqlite_conn.commit()
        return await self.get_user(user_id)  # type: ignore

    async def get_user(self, user_id: int) -> Optional[Dict[str, Any]]:
        if self.use_mongo and self.db is not None:
            return await self.db.users.find_one({"user_id": int(user_id)}, {"_id": 0})

        assert self.sqlite_conn is not None
        cur = await self.sqlite_conn.execute("SELECT * FROM users WHERE user_id = ?", (int(user_id),))
        row = await cur.fetchone()
        if not row:
            return None
        d = dict(row)
        d["is_allowed"] = bool(d["is_allowed"])
        return d

    async def set_user_allowed(self, user_id: int, is_allowed: bool) -> bool:
        user = await self.get_user(user_id)
        if not user:
            await self.upsert_user(user_id=user_id, name=f"User {user_id}", is_allowed=is_allowed)
            return True

        now = _utcnow_iso()
        if self.use_mongo and self.db is not None:
            res = await self.db.users.update_one(
                {"user_id": int(user_id)},
                {"$set": {"is_allowed": bool(is_allowed), "updated_at": now}},
            )
            return res.modified_count > 0

        assert self.sqlite_conn is not None
        async with self._lock:
            await self.sqlite_conn.execute(
                "UPDATE users SET is_allowed = ?, updated_at = ? WHERE user_id = ?",
                (int(is_allowed), now, int(user_id)),
            )
            await self.sqlite_conn.commit()
        return True

    async def is_user_authorized(self, user_id: int) -> bool:
        if user_id == config.ADMIN_ID or user_id in config.ALLOWED_USERS:
            return True
        if not config.ALLOWED_USERS_ONLY:
            return True
        user = await self.get_user(user_id)
        return bool(user and user.get("is_allowed", False))

    async def update_user_stats(
        self,
        user_id: int,
        correct: int,
        wrong: int,
        time_taken: float,
    ) -> Optional[Dict[str, Any]]:
        user = await self.get_user(user_id)
        if not user:
            user = await self.upsert_user(user_id, f"User {user_id}")

        prev_quizzes = int(user.get("total_quizzes", 0))
        prev_avg = float(user.get("avg_time", 0.0))
        new_quizzes = prev_quizzes + 1
        new_correct = int(user.get("total_correct", 0)) + int(correct)
        new_wrong = int(user.get("total_wrong", 0)) + int(wrong)
        new_avg_time = round(((prev_avg * prev_quizzes) + float(time_taken)) / new_quizzes, 2)
        now = _utcnow_iso()

        if self.use_mongo and self.db is not None:
            await self.db.users.update_one(
                {"user_id": int(user_id)},
                {
                    "$set": {
                        "total_quizzes": new_quizzes,
                        "total_correct": new_correct,
                        "total_wrong": new_wrong,
                        "avg_time": new_avg_time,
                        "updated_at": now,
                    }
                },
            )
            return await self.get_user(user_id)

        assert self.sqlite_conn is not None
        async with self._lock:
            await self.sqlite_conn.execute(
                """
                UPDATE users
                SET total_quizzes = ?, total_correct = ?, total_wrong = ?, avg_time = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (new_quizzes, new_correct, new_wrong, new_avg_time, now, int(user_id)),
            )
            await self.sqlite_conn.commit()
        return await self.get_user(user_id)

    async def list_users(self, limit: int = 100) -> List[Dict[str, Any]]:
        if self.use_mongo and self.db is not None:
            cursor = self.db.users.find({}, {"_id": 0}).sort("total_correct", DESCENDING).limit(limit)
            return await cursor.to_list(length=limit)

        assert self.sqlite_conn is not None
        cur = await self.sqlite_conn.execute(
            "SELECT * FROM users ORDER BY total_correct DESC LIMIT ?",
            (limit,),
        )
        rows = await cur.fetchall()
        results = []
        for r in rows:
            d = dict(r)
            d["is_allowed"] = bool(d["is_allowed"])
            results.append(d)
        return results

    # =========================================================================
    # QUIZZES CRUD
    # =========================================================================

    async def _get_unique_quiz_id(self) -> str:
        for _ in range(50):
            candidate = _generate_quiz_id()
            existing = await self.get_quiz(candidate)
            if not existing:
                return candidate
        return f"QZ{random.randint(10000, 99999)}"

    @staticmethod
    def _normalize_questions(questions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        normalized: List[Dict[str, Any]] = []
        for q in questions:
            opts = list(q.get("options", []))
            while len(opts) < 4:
                opts.append("")
            ans_idx = int(q.get("answer_idx", 0))
            if ans_idx < 0 or ans_idx >= len(opts):
                ans_idx = 0
            normalized.append(
                {
                    "q": str(q.get("q", "")).strip(),
                    "options": [str(o).strip() for o in opts[:4]],
                    "answer_idx": ans_idx,
                    "explanation_hi": str(q.get("explanation_hi", "")).strip(),
                    "explanation_en": str(q.get("explanation_en", "")).strip(),
                }
            )
        return normalized

    async def create_quiz(
        self,
        creator_id: int,
        title: str,
        questions: List[Dict[str, Any]],
        topic: str = "General",
        timer: int = 30,
        negative_marking: float = 0.0,
        shuffle_q: bool = False,
        shuffle_opt: bool = False,
        is_public: bool = True,
        quiz_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        qid = quiz_id.strip().upper() if quiz_id else await self._get_unique_quiz_id()
        now = _utcnow_iso()
        norm_questions = self._normalize_questions(questions)

        doc: Dict[str, Any] = {
            "quiz_id": qid,
            "creator_id": int(creator_id),
            "title": title.strip() or f"Quiz {qid}",
            "topic": topic.strip() or "General",
            "timer": max(5, int(timer)),
            "negative_marking": float(negative_marking),
            "shuffle_q": bool(shuffle_q),
            "shuffle_opt": bool(shuffle_opt),
            "is_public": bool(is_public),
            "questions": norm_questions,
            "created_at": now,
            "updated_at": now,
        }

        if self.use_mongo and self.db is not None:
            await self.db.quizzes.replace_one({"quiz_id": qid}, dict(doc), upsert=True)
            return doc

        assert self.sqlite_conn is not None
        async with self._lock:
            await self.sqlite_conn.execute(
                """
                INSERT OR REPLACE INTO quizzes (
                    quiz_id, creator_id, title, topic, timer, negative_marking,
                    shuffle_q, shuffle_opt, is_public, questions_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    qid,
                    doc["creator_id"],
                    doc["title"],
                    doc["topic"],
                    doc["timer"],
                    doc["negative_marking"],
                    int(doc["shuffle_q"]),
                    int(doc["shuffle_opt"]),
                    int(doc["is_public"]),
                    json.dumps(norm_questions, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            await self.sqlite_conn.commit()
        return doc

    async def get_quiz(self, quiz_id: str) -> Optional[Dict[str, Any]]:
        qid = quiz_id.strip().upper()
        if self.use_mongo and self.db is not None:
            return await self.db.quizzes.find_one({"quiz_id": qid}, {"_id": 0})

        assert self.sqlite_conn is not None
        cur = await self.sqlite_conn.execute("SELECT * FROM quizzes WHERE quiz_id = ?", (qid,))
        row = await cur.fetchone()
        if not row:
            return None
        d = dict(row)
        d["shuffle_q"] = bool(d["shuffle_q"])
        d["shuffle_opt"] = bool(d["shuffle_opt"])
        d["is_public"] = bool(d["is_public"])
        d["questions"] = json.loads(d.pop("questions_json", "[]"))
        return d

    async def update_quiz(self, quiz_id: str, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        qid = quiz_id.strip().upper()
        existing = await self.get_quiz(qid)
        if not existing:
            return None

        allowed_fields = {
            "title",
            "topic",
            "timer",
            "negative_marking",
            "shuffle_q",
            "shuffle_opt",
            "is_public",
            "questions",
        }
        clean_updates: Dict[str, Any] = {k: v for k, v in updates.items() if k in allowed_fields}
        if "questions" in clean_updates:
            clean_updates["questions"] = self._normalize_questions(clean_updates["questions"])
        clean_updates["updated_at"] = _utcnow_iso()

        existing.update(clean_updates)
        return await self.create_quiz(
            creator_id=existing["creator_id"],
            title=existing["title"],
            questions=existing["questions"],
            topic=existing["topic"],
            timer=existing["timer"],
            negative_marking=existing["negative_marking"],
            shuffle_q=existing["shuffle_q"],
            shuffle_opt=existing["shuffle_opt"],
            is_public=existing["is_public"],
            quiz_id=qid,
        )

    async def delete_quiz(self, quiz_id: str) -> bool:
        qid = quiz_id.strip().upper()
        if self.use_mongo and self.db is not None:
            res = await self.db.quizzes.delete_one({"quiz_id": qid})
            return res.deleted_count > 0

        assert self.sqlite_conn is not None
        async with self._lock:
            cur = await self.sqlite_conn.execute("DELETE FROM quizzes WHERE quiz_id = ?", (qid,))
            await self.sqlite_conn.commit()
            return cur.rowcount > 0

    async def list_quizzes(
        self,
        creator_id: Optional[int] = None,
        public_only: bool = False,
        search: str = "",
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        if self.use_mongo and self.db is not None:
            query: Dict[str, Any] = {}
            if creator_id is not None:
                query["creator_id"] = int(creator_id)
            if public_only:
                query["is_public"] = True
            if search.strip():
                regex = {"$regex": search.strip(), "$options": "i"}
                query["$or"] = [{"title": regex}, {"topic": regex}, {"quiz_id": regex}]
            cursor = self.db.quizzes.find(query, {"_id": 0}).sort("created_at", DESCENDING).limit(limit)
            return await cursor.to_list(length=limit)

        assert self.sqlite_conn is not None
        clauses: List[str] = []
        params: List[Any] = []
        if creator_id is not None:
            clauses.append("creator_id = ?")
            params.append(int(creator_id))
        if public_only:
            clauses.append("is_public = 1")
        if search.strip():
            clauses.append("(title LIKE ? OR topic LIKE ? OR quiz_id LIKE ?)")
            term = f"%{search.strip()}%"
            params.extend([term, term, term])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM quizzes {where_sql} ORDER BY created_at DESC LIMIT ?"
        params.append(limit)

        cur = await self.sqlite_conn.execute(sql, tuple(params))
        rows = await cur.fetchall()
        results = []
        for r in rows:
            d = dict(r)
            d["shuffle_q"] = bool(d["shuffle_q"])
            d["shuffle_opt"] = bool(d["shuffle_opt"])
            d["is_public"] = bool(d["is_public"])
            d["questions"] = json.loads(d.pop("questions_json", "[]"))
            results.append(d)
        return results

    # =========================================================================
    # ACTIVE GROUP SESSIONS CRUD
    # =========================================================================

    async def save_session(self, chat_id: int, session_data: Dict[str, Any]) -> Dict[str, Any]:
        now = _utcnow_iso()
        payload = dict(session_data)
        payload["chat_id"] = int(chat_id)
        payload["updated_at"] = now

        if self.use_mongo and self.db is not None:
            await self.db.sessions.replace_one({"chat_id": int(chat_id)}, dict(payload), upsert=True)
            return payload

        assert self.sqlite_conn is not None
        async with self._lock:
            await self.sqlite_conn.execute(
                """
                INSERT OR REPLACE INTO sessions (chat_id, session_json, updated_at)
                VALUES (?, ?, ?)
                """,
                (int(chat_id), json.dumps(payload, ensure_ascii=False), now),
            )
            await self.sqlite_conn.commit()
        return payload

    async def get_session(self, chat_id: int) -> Optional[Dict[str, Any]]:
        if self.use_mongo and self.db is not None:
            return await self.db.sessions.find_one({"chat_id": int(chat_id)}, {"_id": 0})

        assert self.sqlite_conn is not None
        cur = await self.sqlite_conn.execute("SELECT session_json FROM sessions WHERE chat_id = ?", (int(chat_id),))
        row = await cur.fetchone()
        if not row:
            return None
        return json.loads(row["session_json"])

    async def delete_session(self, chat_id: int) -> bool:
        if self.use_mongo and self.db is not None:
            res = await self.db.sessions.delete_one({"chat_id": int(chat_id)})
            return res.deleted_count > 0

        assert self.sqlite_conn is not None
        async with self._lock:
            cur = await self.sqlite_conn.execute("DELETE FROM sessions WHERE chat_id = ?", (int(chat_id),))
            await self.sqlite_conn.commit()
            return cur.rowcount > 0

    async def list_active_sessions(self) -> List[Dict[str, Any]]:
        if self.use_mongo and self.db is not None:
            cursor = self.db.sessions.find({}, {"_id": 0})
            return await cursor.to_list(length=500)

        assert self.sqlite_conn is not None
        cur = await self.sqlite_conn.execute("SELECT session_json FROM sessions")
        rows = await cur.fetchall()
        return [json.loads(r["session_json"]) for r in rows]

    # =========================================================================
    # LEADERBOARD HISTORY CRUD
    # =========================================================================

    async def record_attempt(
        self,
        quiz_id: str,
        user_id: int,
        name: str,
        score: float,
        correct: int,
        wrong: int,
        unattempted: int,
        time_taken: float,
        username: str = "",
        mode: str = "telegram",
    ) -> Dict[str, Any]:
        qid = quiz_id.strip().upper()
        now = _utcnow_iso()
        entry: Dict[str, Any] = {
            "quiz_id": qid,
            "user_id": int(user_id),
            "name": name,
            "username": username or "",
            "score": round(float(score), 2),
            "correct": int(correct),
            "wrong": int(wrong),
            "unattempted": int(unattempted),
            "time_taken": round(float(time_taken), 2),
            "mode": mode,
            "submitted_at": now,
        }

        if self.use_mongo and self.db is not None:
            await self.db.leaderboard.insert_one(dict(entry))
        else:
            assert self.sqlite_conn is not None
            async with self._lock:
                await self.sqlite_conn.execute(
                    """
                    INSERT INTO leaderboard (
                        quiz_id, user_id, name, username, score,
                        correct, wrong, unattempted, time_taken, mode, submitted_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        qid,
                        entry["user_id"],
                        entry["name"],
                        entry["username"],
                        entry["score"],
                        entry["correct"],
                        entry["wrong"],
                        entry["unattempted"],
                        entry["time_taken"],
                        entry["mode"],
                        now,
                    ),
                )
                await self.sqlite_conn.commit()

        await self.update_user_stats(
            user_id=int(user_id),
            correct=int(correct),
            wrong=int(wrong),
            time_taken=float(time_taken),
        )
        return entry

    async def get_quiz_leaderboard(self, quiz_id: str, limit: int = 25) -> List[Dict[str, Any]]:
        qid = quiz_id.strip().upper()
        if self.use_mongo and self.db is not None:
            cursor = (
                self.db.leaderboard.find({"quiz_id": qid}, {"_id": 0})
                .sort([("score", DESCENDING), ("time_taken", ASCENDING)])
                .limit(limit)
            )
            return await cursor.to_list(length=limit)

        assert self.sqlite_conn is not None
        cur = await self.sqlite_conn.execute(
            """
            SELECT quiz_id, user_id, name, username, score, correct, wrong, unattempted, time_taken, mode, submitted_at
            FROM leaderboard
            WHERE quiz_id = ?
            ORDER BY score DESC, time_taken ASC
            LIMIT ?
            """,
            (qid, limit),
        )
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_user_history(self, user_id: int, limit: int = 20) -> List[Dict[str, Any]]:
        if self.use_mongo and self.db is not None:
            cursor = (
                self.db.leaderboard.find({"user_id": int(user_id)}, {"_id": 0})
                .sort("submitted_at", DESCENDING)
                .limit(limit)
            )
            return await cursor.to_list(length=limit)

        assert self.sqlite_conn is not None
        cur = await self.sqlite_conn.execute(
            """
            SELECT quiz_id, user_id, name, username, score, correct, wrong, unattempted, time_taken, mode, submitted_at
            FROM leaderboard
            WHERE user_id = ?
            ORDER BY submitted_at DESC
            LIMIT ?
            """,
            (int(user_id), limit),
        )
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    # =========================================================================
    # FULL JSON EXPORT (BACKUP) & ATOMIC JSON RESTORE
    # =========================================================================

    async def export_full_backup(self) -> Dict[str, Any]:
        users = await self.list_users(limit=100_000)
        quizzes = await self.list_quizzes(limit=100_000)
        sessions = await self.list_active_sessions()

        if self.use_mongo and self.db is not None:
            lb_cursor = self.db.leaderboard.find({}, {"_id": 0})
            leaderboard = await lb_cursor.to_list(length=500_000)
        else:
            assert self.sqlite_conn is not None
            cur = await self.sqlite_conn.execute(
                """
                SELECT quiz_id, user_id, name, username, score, correct, wrong, unattempted, time_taken, mode, submitted_at
                FROM leaderboard
                """
            )
            rows = await cur.fetchall()
            leaderboard = [dict(r) for r in rows]

        return {
            "version": "1.0",
            "exported_at": _utcnow_iso(),
            "counts": {
                "users": len(users),
                "quizzes": len(quizzes),
                "sessions": len(sessions),
                "leaderboard": len(leaderboard),
            },
            "data": {
                "users": users,
                "quizzes": quizzes,
                "sessions": sessions,
                "leaderboard": leaderboard,
            },
        }

    async def restore_from_backup(self, backup_payload: Dict[str, Any], wipe_existing: bool = False) -> Dict[str, int]:
        if "data" not in backup_payload or not isinstance(backup_payload["data"], dict):
            raise ValueError("Invalid backup format: missing 'data' object.")

        data = backup_payload["data"]
        users: List[Dict[str, Any]] = data.get("users", [])
        quizzes: List[Dict[str, Any]] = data.get("quizzes", [])
        sessions: List[Dict[str, Any]] = data.get("sessions", [])
        leaderboard: List[Dict[str, Any]] = data.get("leaderboard", [])

        # Validate structure completely before touching DB (atomicity pre-flight)
        validated_quizzes: List[Dict[str, Any]] = []
        for q in quizzes:
            qid = str(q.get("quiz_id", "")).strip().upper()
            if not qid:
                raise ValueError("Backup contains a quiz without a valid 'quiz_id'.")
            validated_quizzes.append(
                {
                    "quiz_id": qid,
                    "creator_id": int(q.get("creator_id", config.ADMIN_ID)),
                    "title": str(q.get("title", f"Quiz {qid}")),
                    "topic": str(q.get("topic", "General")),
                    "timer": max(5, int(q.get("timer", 30))),
                    "negative_marking": float(q.get("negative_marking", 0.0)),
                    "shuffle_q": bool(q.get("shuffle_q", False)),
                    "shuffle_opt": bool(q.get("shuffle_opt", False)),
                    "is_public": bool(q.get("is_public", True)),
                    "questions": self._normalize_questions(q.get("questions", [])),
                    "created_at": str(q.get("created_at", _utcnow_iso())),
                    "updated_at": str(q.get("updated_at", _utcnow_iso())),
                }
            )

        validated_users: List[Dict[str, Any]] = []
        for u in users:
            if "user_id" not in u:
                raise ValueError("Backup contains a user without 'user_id'.")
            validated_users.append(
                {
                    "user_id": int(u["user_id"]),
                    "name": str(u.get("name", f"User {u['user_id']}")),
                    "username": str(u.get("username", "")),
                    "is_allowed": bool(u.get("is_allowed", False)),
                    "total_quizzes": int(u.get("total_quizzes", 0)),
                    "total_correct": int(u.get("total_correct", 0)),
                    "total_wrong": int(u.get("total_wrong", 0)),
                    "avg_time": float(u.get("avg_time", 0.0)),
                    "created_at": str(u.get("created_at", _utcnow_iso())),
                    "updated_at": str(u.get("updated_at", _utcnow_iso())),
                }
            )

        validated_sessions: List[Dict[str, Any]] = []
        for s in sessions:
            if "chat_id" not in s:
                continue
            s_copy = dict(s)
            s_copy["chat_id"] = int(s["chat_id"])
            s_copy.setdefault("updated_at", _utcnow_iso())
            validated_sessions.append(s_copy)

        validated_lb: List[Dict[str, Any]] = []
        for entry in leaderboard:
            if "quiz_id" not in entry or "user_id" not in entry:
                continue
            validated_lb.append(
                {
                    "quiz_id": str(entry["quiz_id"]).strip().upper(),
                    "user_id": int(entry["user_id"]),
                    "name": str(entry.get("name", f"User {entry['user_id']}")),
                    "username": str(entry.get("username", "")),
                    "score": float(entry.get("score", 0.0)),
                    "correct": int(entry.get("correct", 0)),
                    "wrong": int(entry.get("wrong", 0)),
                    "unattempted": int(entry.get("unattempted", 0)),
                    "time_taken": float(entry.get("time_taken", 0.0)),
                    "mode": str(entry.get("mode", "telegram")),
                    "submitted_at": str(entry.get("submitted_at", _utcnow_iso())),
                }
            )

        async with self._lock:
            if self.use_mongo and self.db is not None:
                from pymongo import ReplaceOne

                if wipe_existing:
                    await self.db.users.delete_many({})
                    await self.db.quizzes.delete_many({})
                    await self.db.sessions.delete_many({})
                    await self.db.leaderboard.delete_many({})

                if validated_users:
                    ops = [ReplaceOne({"user_id": u["user_id"]}, u, upsert=True) for u in validated_users]
                    await self.db.users.bulk_write(ops, ordered=True)

                if validated_quizzes:
                    ops = [ReplaceOne({"quiz_id": q["quiz_id"]}, q, upsert=True) for q in validated_quizzes]
                    await self.db.quizzes.bulk_write(ops, ordered=True)

                if validated_sessions:
                    ops = [ReplaceOne({"chat_id": s["chat_id"]}, s, upsert=True) for s in validated_sessions]
                    await self.db.sessions.bulk_write(ops, ordered=True)

                if validated_lb:
                    if not wipe_existing:
                        await self.db.leaderboard.delete_many({})
                    await self.db.leaderboard.insert_many(validated_lb)
            else:
                assert self.sqlite_conn is not None
                await self.sqlite_conn.execute("BEGIN TRANSACTION")
                try:
                    if wipe_existing:
                        await self.sqlite_conn.execute("DELETE FROM users")
                        await self.sqlite_conn.execute("DELETE FROM quizzes")
                        await self.sqlite_conn.execute("DELETE FROM sessions")
                        await self.sqlite_conn.execute("DELETE FROM leaderboard")

                    for u in validated_users:
                        await self.sqlite_conn.execute(
                            """
                            INSERT OR REPLACE INTO users (
                                user_id, name, username, is_allowed,
                                total_quizzes, total_correct, total_wrong, avg_time,
                                created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                u["user_id"],
                                u["name"],
                                u["username"],
                                int(u["is_allowed"]),
                                u["total_quizzes"],
                                u["total_correct"],
                                u["total_wrong"],
                                u["avg_time"],
                                u["created_at"],
                                u["updated_at"],
                            ),
                        )

                    for q in validated_quizzes:
                        await self.sqlite_conn.execute(
                            """
                            INSERT OR REPLACE INTO quizzes (
                                quiz_id, creator_id, title, topic, timer, negative_marking,
                                shuffle_q, shuffle_opt, is_public, questions_json, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                q["quiz_id"],
                                q["creator_id"],
                                q["title"],
                                q["topic"],
                                q["timer"],
                                q["negative_marking"],
                                int(q["shuffle_q"]),
                                int(q["shuffle_opt"]),
                                int(q["is_public"]),
                                json.dumps(q["questions"], ensure_ascii=False),
                                q["created_at"],
                                q["updated_at"],
                            ),
                        )

                    for s in validated_sessions:
                        await self.sqlite_conn.execute(
                            """
                            INSERT OR REPLACE INTO sessions (chat_id, session_json, updated_at)
                            VALUES (?, ?, ?)
                            """,
                            (s["chat_id"], json.dumps(s, ensure_ascii=False), s["updated_at"]),
                        )

                    if validated_lb:
                        if not wipe_existing:
                            await self.sqlite_conn.execute("DELETE FROM leaderboard")
                        await self.sqlite_conn.executemany(
                            """
                            INSERT INTO leaderboard (
                                quiz_id, user_id, name, username, score,
                                correct, wrong, unattempted, time_taken, mode, submitted_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            [
                                (
                                    e["quiz_id"],
                                    e["user_id"],
                                    e["name"],
                                    e["username"],
                                    e["score"],
                                    e["correct"],
                                    e["wrong"],
                                    e["unattempted"],
                                    e["time_taken"],
                                    e["mode"],
                                    e["submitted_at"],
                                )
                                for e in validated_lb
                            ],
                        )

                    await self.sqlite_conn.commit()
                except Exception:
                    await self.sqlite_conn.rollback()
                    raise

        return {
            "users": len(validated_users),
            "quizzes": len(validated_quizzes),
            "sessions": len(validated_sessions),
            "leaderboard": len(validated_lb),
        }


db = DatabaseManager()
