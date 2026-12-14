from __future__ import annotations

import io
import json
import os
import secrets
import sqlite3
import time
from pathlib import Path

import qrcode
from flask import Blueprint, Response, jsonify, render_template, request, send_file, url_for

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = os.environ.get("GAME7_DB", str(BASE_DIR / "game7_knowledge_arena.db"))
QUESTION_SECONDS = 20
MAX_PLAYERS = 50
ROOM_TTL = 8 * 60 * 60

with open(BASE_DIR / "game7_questions.json", "r", encoding="utf-8") as f:
    QUESTIONS = json.load(f)

knowledge_arena_bp = Blueprint("knowledge_arena", __name__)


def db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    with db() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS knowledge_rooms (
                code TEXT PRIMARY KEY,
                teacher_token TEXT NOT NULL,
                created_at REAL NOT NULL,
                phase TEXT NOT NULL DEFAULT 'lobby',
                question_index INTEGER NOT NULL DEFAULT -1,
                starts_at REAL,
                ends_at REAL
            );
            CREATE TABLE IF NOT EXISTS knowledge_players (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_code TEXT NOT NULL,
                name TEXT NOT NULL,
                token TEXT NOT NULL UNIQUE,
                joined_at REAL NOT NULL,
                UNIQUE(room_code, name)
            );
            CREATE TABLE IF NOT EXISTS knowledge_answers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_code TEXT NOT NULL,
                question_index INTEGER NOT NULL,
                player_id INTEGER NOT NULL,
                choice INTEGER NOT NULL,
                received_at REAL NOT NULL,
                elapsed_ms INTEGER NOT NULL,
                correct INTEGER NOT NULL,
                UNIQUE(room_code, question_index, player_id)
            );
            """
        )


init_db()


def clean_name(value: str) -> str:
    return " ".join((value or "").strip().split())[:60]


def new_code() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    for _ in range(50):
        code = "".join(secrets.choice(alphabet) for _ in range(6))
        with db() as c:
            if not c.execute("SELECT 1 FROM knowledge_rooms WHERE code=?", (code,)).fetchone():
                return code
    raise RuntimeError("Không thể tạo mã phòng")


def room_row(conn, code: str | None):
    code = (code or "").strip().upper()
    return conn.execute("SELECT * FROM knowledge_rooms WHERE code=?", (code,)).fetchone()


def teacher_ok(room) -> bool:
    if not room:
        return False
    token = request.headers.get("X-Knowledge-Teacher", "")
    return bool(token) and secrets.compare_digest(token, room["teacher_token"])


def player_for_token(conn, room):
    if not room:
        return None
    token = request.headers.get("X-Knowledge-Player", "")
    if not token:
        return None
    return conn.execute(
        "SELECT * FROM knowledge_players WHERE room_code=? AND token=?",
        (room["code"], token),
    ).fetchone()


def refresh_room(conn, room):
    if room is None:
        return None
    now = time.time()
    if now - room["created_at"] > ROOM_TTL:
        return None
    if room["phase"] == "question" and room["ends_at"] and now >= room["ends_at"]:
        conn.execute("UPDATE knowledge_rooms SET phase='review' WHERE code=?", (room["code"],))
        room = room_row(conn, room["code"])
    return room


def ranking(conn, room):
    players = [dict(r) for r in conn.execute(
        "SELECT id,name,joined_at FROM knowledge_players WHERE room_code=? ORDER BY joined_at,id",
        (room["code"],),
    )]
    answers = [dict(r) for r in conn.execute(
        "SELECT player_id,question_index,elapsed_ms,correct FROM knowledge_answers WHERE room_code=?",
        (room["code"],),
    )]
    by_player = {p["id"]: [] for p in players}
    for ans in answers:
        by_player.setdefault(ans["player_id"], []).append(ans)
    rows = []
    for p in players:
        correct_answers = [a for a in by_player.get(p["id"], []) if a["correct"]]
        rows.append({
            "name": p["name"],
            "correct": len(correct_answers),
            "time_ms": sum(a["elapsed_ms"] for a in correct_answers),
            "answered": len(by_player.get(p["id"], [])),
            "_joined": p["joined_at"],
        })
    rows.sort(key=lambda r: (-r["correct"], r["time_ms"], r["_joined"], r["name"].lower()))
    for idx, row in enumerate(rows, 1):
        row["rank"] = idx
        row.pop("_joined", None)
    return rows


def current_fastest(conn, room):
    if room["question_index"] < 0:
        return None
    row = conn.execute(
        """SELECT p.name, a.elapsed_ms
           FROM knowledge_answers a
           JOIN knowledge_players p ON p.id=a.player_id
           WHERE a.room_code=? AND a.question_index=? AND a.correct=1
           ORDER BY a.elapsed_ms ASC, a.received_at ASC, p.id ASC LIMIT 1""",
        (room["code"], room["question_index"]),
    ).fetchone()
    return {"name": row["name"], "elapsed_ms": row["elapsed_ms"]} if row else None


@knowledge_arena_bp.get("/dau-truong-tri-thuc-17-18-19")
def teacher_page():
    return render_template("knowledge_arena_teacher.html")


@knowledge_arena_bp.get("/dau-truong-tri-thuc-17-18-19/join")
def student_page():
    return render_template("knowledge_arena_student.html")


@knowledge_arena_bp.post("/api/knowledge-arena/create")
def create_room():
    code = new_code()
    teacher_token = secrets.token_urlsafe(24)
    with db() as c:
        c.execute(
            "INSERT INTO knowledge_rooms(code,teacher_token,created_at,phase,question_index) VALUES(?,?,?,?,?)",
            (code, teacher_token, time.time(), "lobby", -1),
        )
    join_url = url_for("knowledge_arena.student_page", room=code, _external=True)
    return jsonify({
        "ok": True,
        "code": code,
        "teacher_token": teacher_token,
        "join_url": join_url,
        "max_players": MAX_PLAYERS,
    })


@knowledge_arena_bp.post("/api/knowledge-arena/<code>/join")
def join_room(code):
    body = request.get_json(silent=True) or {}
    name = clean_name(str(body.get("name") or ""))
    if len(name) < 2:
        return jsonify({"ok": False, "error": "Hãy nhập đầy đủ họ và tên."}), 400
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        room = refresh_room(c, room_row(c, code))
        if room is None:
            return jsonify({"ok": False, "error": "Không tìm thấy phòng."}), 404
        if room["phase"] != "lobby":
            return jsonify({"ok": False, "error": "Cuộc chơi đã bắt đầu, không thể tham gia thêm."}), 409
        count = c.execute("SELECT COUNT(*) FROM knowledge_players WHERE room_code=?", (room["code"],)).fetchone()[0]
        if count >= MAX_PLAYERS:
            return jsonify({"ok": False, "error": "Phòng đã đủ 50 học sinh."}), 409
        if c.execute("SELECT 1 FROM knowledge_players WHERE room_code=? AND lower(name)=lower(?)", (room["code"], name)).fetchone():
            return jsonify({"ok": False, "error": "Họ tên này đã có trong phòng. Hãy kiểm tra lại."}), 409
        token = secrets.token_urlsafe(18)
        c.execute(
            "INSERT INTO knowledge_players(room_code,name,token,joined_at) VALUES(?,?,?,?)",
            (room["code"], name, token, time.time()),
        )
    return jsonify({"ok": True, "player_token": token, "name": name})


@knowledge_arena_bp.post("/api/knowledge-arena/<code>/next")
def next_question(code):
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        room = refresh_room(c, room_row(c, code))
        if room is None:
            return jsonify({"ok": False, "error": "Không tìm thấy phòng."}), 404
        if not teacher_ok(room):
            return jsonify({"ok": False, "error": "Không có quyền giáo viên."}), 403
        if room["phase"] not in ("lobby", "review"):
            return jsonify({"ok": False, "error": "Chưa thể chuyển câu lúc này."}), 409
        player_count = c.execute("SELECT COUNT(*) FROM knowledge_players WHERE room_code=?", (room["code"],)).fetchone()[0]
        if room["phase"] == "lobby" and player_count < 1:
            return jsonify({"ok": False, "error": "Cần ít nhất 1 học sinh để bắt đầu."}), 409
        next_idx = room["question_index"] + 1
        if next_idx >= len(QUESTIONS):
            c.execute("UPDATE knowledge_rooms SET phase='finished', starts_at=NULL, ends_at=NULL WHERE code=?", (room["code"],))
            return jsonify({"ok": True, "phase": "finished"})
        start = time.time()
        end = start + QUESTION_SECONDS
        c.execute(
            "UPDATE knowledge_rooms SET phase='question', question_index=?, starts_at=?, ends_at=? WHERE code=?",
            (next_idx, start, end, room["code"]),
        )
    return jsonify({"ok": True, "phase": "question", "question_number": next_idx + 1, "ends_at_ms": round(end * 1000)})


@knowledge_arena_bp.post("/api/knowledge-arena/<code>/answer")
def answer(code):
    body = request.get_json(silent=True) or {}
    choice = body.get("choice")
    if isinstance(choice, bool) or not isinstance(choice, int) or choice not in range(4):
        return jsonify({"ok": False, "error": "Đáp án không hợp lệ."}), 400
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        room = refresh_room(c, room_row(c, code))
        if room is None:
            return jsonify({"ok": False, "error": "Không tìm thấy phòng."}), 404
        player = player_for_token(c, room)
        if player is None:
            return jsonify({"ok": False, "error": "Phiên học sinh không hợp lệ."}), 403
        now = time.time()
        if room["phase"] != "question" or not room["starts_at"] or not room["ends_at"] or now >= room["ends_at"]:
            return jsonify({"ok": False, "error": "Câu hỏi đã kết thúc."}), 409
        exists = c.execute(
            "SELECT 1 FROM knowledge_answers WHERE room_code=? AND question_index=? AND player_id=?",
            (room["code"], room["question_index"], player["id"]),
        ).fetchone()
        if exists:
            return jsonify({"ok": False, "error": "Bạn đã chốt đáp án và không thể chọn lại."}), 409
        elapsed_ms = max(0, round((now - room["starts_at"]) * 1000))
        correct = int(choice == QUESTIONS[room["question_index"]]["answer"])
        c.execute(
            """INSERT INTO knowledge_answers(room_code,question_index,player_id,choice,received_at,elapsed_ms,correct)
               VALUES(?,?,?,?,?,?,?)""",
            (room["code"], room["question_index"], player["id"], choice, now, elapsed_ms, correct),
        )
    return jsonify({"ok": True, "locked": True, "elapsed_ms": elapsed_ms})


@knowledge_arena_bp.get("/api/knowledge-arena/<code>/state")
def state(code):
    with db() as c:
        room = refresh_room(c, room_row(c, code))
        if room is None:
            return jsonify({"ok": False, "error": "Không tìm thấy phòng hoặc phòng đã hết hạn."}), 404
        teacher_requested = bool(request.headers.get("X-Knowledge-Teacher"))
        player_requested = bool(request.headers.get("X-Knowledge-Player"))
        teacher = teacher_requested and teacher_ok(room)
        player = player_for_token(c, room) if player_requested else None
        if teacher_requested and not teacher:
            return jsonify({"ok": False, "error": "Phiên giáo viên không hợp lệ."}), 403
        if player_requested and player is None:
            return jsonify({"ok": False, "error": "Phiên học sinh không hợp lệ."}), 403

        player_count = c.execute("SELECT COUNT(*) FROM knowledge_players WHERE room_code=?", (room["code"],)).fetchone()[0]
        answered_count = 0
        if room["question_index"] >= 0:
            answered_count = c.execute(
                "SELECT COUNT(*) FROM knowledge_answers WHERE room_code=? AND question_index=?",
                (room["code"], room["question_index"]),
            ).fetchone()[0]

        payload = {
            "ok": True,
            "code": room["code"],
            "phase": room["phase"],
            "server_now_ms": round(time.time() * 1000),
            "question_number": room["question_index"] + 1,
            "total_questions": len(QUESTIONS),
            "starts_at_ms": round(room["starts_at"] * 1000) if room["starts_at"] else None,
            "ends_at_ms": round(room["ends_at"] * 1000) if room["ends_at"] else None,
            "question_seconds": QUESTION_SECONDS,
            "player_count": player_count,
            "max_players": MAX_PLAYERS,
            "answered_count": answered_count,
            "unanswered_count": max(0, player_count - answered_count) if room["phase"] in ("question", "review") else 0,
            "teacher": bool(teacher),
            "my_name": player["name"] if player else None,
        }

        if teacher and room["phase"] == "lobby":
            payload["players"] = [r["name"] for r in c.execute(
                "SELECT name FROM knowledge_players WHERE room_code=? ORDER BY joined_at,id",
                (room["code"],),
            )]

        if room["question_index"] >= 0 and (teacher or player):
            q = QUESTIONS[room["question_index"]]
            payload["question"] = {
                "number": q["number"],
                "topic": q["topic"],
                "question": q["question"],
                "options": q["options"],
            }
            if player:
                ans = c.execute(
                    "SELECT choice,elapsed_ms,correct FROM knowledge_answers WHERE room_code=? AND question_index=? AND player_id=?",
                    (room["code"], room["question_index"], player["id"]),
                ).fetchone()
                payload["my_answer"] = ans["choice"] if ans else None
                payload["my_elapsed_ms"] = ans["elapsed_ms"] if ans else None

        if room["phase"] in ("review", "finished") and room["question_index"] >= 0 and (teacher or player):
            q = QUESTIONS[room["question_index"]]
            correct_count = c.execute(
                "SELECT COUNT(*) FROM knowledge_answers WHERE room_code=? AND question_index=? AND correct=1",
                (room["code"], room["question_index"]),
            ).fetchone()[0]
            wrong_count = max(0, player_count - correct_count)
            payload["review"] = {
                "answer": q["answer"],
                "answer_text": q["options"][q["answer"]],
                "explanation": q["explanation"],
                "correct": correct_count,
                "wrong": wrong_count,
                "answered": answered_count,
                "unanswered": max(0, player_count - answered_count),
                "fastest": current_fastest(c, room),
            }
            payload["leaderboard"] = ranking(c, room)
            if player:
                ans = c.execute(
                    "SELECT choice,correct,elapsed_ms FROM knowledge_answers WHERE room_code=? AND question_index=? AND player_id=?",
                    (room["code"], room["question_index"], player["id"]),
                ).fetchone()
                payload["my_result"] = {
                    "answered": bool(ans),
                    "correct": bool(ans and ans["correct"]),
                    "choice": ans["choice"] if ans else None,
                    "elapsed_ms": ans["elapsed_ms"] if ans else None,
                }

        if room["phase"] == "finished" and (teacher or player):
            board = ranking(c, room)
            total_correct = c.execute(
                "SELECT COUNT(*) FROM knowledge_answers WHERE room_code=? AND correct=1",
                (room["code"],),
            ).fetchone()[0]
            possible = player_count * len(QUESTIONS)
            payload["final"] = {
                "leaderboard": board,
                "top3": board[:3],
                "winner": board[0] if board else None,
                "total_correct": total_correct,
                "possible": possible,
                "correct_percent": round((total_correct / possible) * 100, 1) if possible else 0,
                "question_count": len(QUESTIONS),
                "player_count": player_count,
            }
        return jsonify(payload)


@knowledge_arena_bp.get("/dau-truong-tri-thuc-17-18-19/qr.png")
def qr_png():
    code = (request.args.get("room") or "").strip().upper()
    with db() as c:
        if room_row(c, code) is None:
            return Response("Không tìm thấy phòng", status=404)
    target = url_for("knowledge_arena.student_page", room=code, _external=True)
    img = qrcode.make(target)
    bio = io.BytesIO()
    img.save(bio, format="PNG")
    bio.seek(0)
    return send_file(bio, mimetype="image/png", max_age=20)
