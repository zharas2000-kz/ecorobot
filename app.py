import json
import os
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path

from flask import Flask, jsonify, render_template, request, send_from_directory
from google import genai
from google.genai import types

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("DB_PATH", BASE_DIR / "trash_reports.db"))
UPLOAD_DIR = Path(os.environ.get("UPLOAD_DIR", BASE_DIR / "uploads"))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_LAT = 52.244462
DEFAULT_LON = 76.9488

VALID_WASTE_TYPES = {"glass", "plastic", "metal", "hazardous", "paper_organic"}
VALID_STATUSES = {"new", "cleaned"}

DEFAULT_SUMMARIES = {
    "glass": "Стеклянный объект может сфокусировать солнечный свет и вызвать возгорание, а осколки опасны для животных.",
    "plastic": "Пластик долго разлагается, загрязняет почву и представляет опасность для животных при проглатывании.",
    "metal": "Металлические отходы могут травмировать животных и загрязнять почву при коррозии.",
    "hazardous": "Опасные отходы способны загрязнять почву и грунтовые воды, а также создавать риск возгорания.",
    "paper_organic": "Бумага или органика: в сухую погоду может поддерживать горение, но разлагается быстрее синтетики.",
}

TRASH_ANALYSIS_PROMPT = """
Ты — модуль компьютерного зрения автономного экологического робота для поиска мусора и экологических угроз на природе (в лесу, парке, на берегу, в степи) и на тестовом полигоне.

Проанализируй изображение и строго проверь, есть ли в кадре реальный мусор или выброшенные отходы (бутылки, банки, пакеты, обёртки, одноразовая посуда, бумага/картон, батарейки, стройматериалы или опасные отходы).

ПРАВИЛА ФИЛЬТРАЦИИ ЛОЖНЫХ СРАБАТЫВАНИЙ:
1. Если на фото НЕТ мусора (например: только земля, трава, листья, деревья, снег, пустой пол, стены, мебель, дверь, компьютер, руки/ноги людей, детали самого робота) — ОБЯЗАТЕЛЬНО верни "has_trash": false и "waste_type": "none".
2. Не выдумывай мусор там, где его нет, и не классифицируй как мусор элементы интерьера, одежды или самого робота.
3. Если реальный мусор ЕСТЬ (в том числе если бутылка, банка или пакет лежат на полу/ковре во время демонстрации) — верни "has_trash": true и заполни остальные поля.

Верни ответ СТРОГО в виде JSON без markdown-блоков:
{
  "has_trash": true,
  "is_outdoor": false,
  "waste_type": "glass",
  "detected_object": "краткое название объекта",
  "fire_risk": true,
  "animal_harm": true,
  "soil_harm": false,
  "risk_summary": "краткое описание экологической угрозы"
}
"""

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024  # 10 MB

_gemini_client = None


def get_gemini_client() -> genai.Client:
    global _gemini_client
    if _gemini_client is None:
        api_key = os.environ.get("GEMINI_API_KEY")
        _gemini_client = genai.Client(api_key=api_key) if api_key else genai.Client()
    return _gemini_client


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                waste_type TEXT NOT NULL,
                detected_object TEXT NOT NULL,
                fire_risk INTEGER NOT NULL DEFAULT 0,
                animal_harm INTEGER NOT NULL DEFAULT 0,
                soil_harm INTEGER NOT NULL DEFAULT 0,
                risk_summary TEXT NOT NULL DEFAULT '',
                latitude REAL NOT NULL,
                longitude REAL NOT NULL,
                gps_fix INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'new',
                source TEXT NOT NULL DEFAULT 'robot',
                image_url TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.commit()


def parse_bool(val, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    return str(val).strip().lower() in {"1", "true", "yes", "on"}


def parse_float(val, default: float) -> float:
    try:
        num = float(val)
        return num if num == num else default  # NaN check
    except (TypeError, ValueError):
        return default


def save_uploaded_image(file_storage) -> str | None:
    if not file_storage or not file_storage.filename:
        return None
    ext = Path(file_storage.filename).suffix.lower()
    if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
        ext = ".jpg"
    filename = f"{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}{ext}"
    filepath = UPLOAD_DIR / filename
    file_storage.save(filepath)
    return f"/uploads/{filename}"


def extract_json_object(text: str) -> dict:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


def analyze_image_with_gemini(image_bytes: bytes, mime_type: str = "image/jpeg") -> dict:
    client = get_gemini_client()
    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=[
            types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
            TRASH_ANALYSIS_PROMPT,
        ],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.1,
        ),
    )
    return extract_json_object(response.text or "{}")


def insert_report(payload: dict, image_url: str | None = None) -> dict:
    waste_type = str(payload.get("waste_type", "plastic")).strip()
    if waste_type not in VALID_WASTE_TYPES:
        waste_type = "plastic"

    detected_object = str(payload.get("detected_object", "")).strip() or "Обнаруженный объект"
    fire_risk = 1 if parse_bool(payload.get("fire_risk"), False) else 0
    animal_harm = 1 if parse_bool(payload.get("animal_harm"), False) else 0
    soil_harm = 1 if parse_bool(payload.get("soil_harm"), False) else 0

    risk_summary = str(payload.get("risk_summary", "")).strip()
    if not risk_summary:
        risk_summary = DEFAULT_SUMMARIES.get(waste_type, "Зафиксирован объект загрязнения.")

    latitude = parse_float(payload.get("latitude"), DEFAULT_LAT)
    longitude = parse_float(payload.get("longitude"), DEFAULT_LON)
    gps_fix = 1 if parse_bool(payload.get("gps_fix"), False) else 0

    status = str(payload.get("status", "new")).strip()
    if status not in VALID_STATUSES:
        status = "new"

    source = str(payload.get("source", "robot")).strip() or "robot"
    created_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    with get_db() as conn:
        cur = conn.execute(
            """
            INSERT INTO reports (
                waste_type, detected_object, fire_risk, animal_harm, soil_harm,
                risk_summary, latitude, longitude, gps_fix, status, source,
                image_url, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                waste_type,
                detected_object,
                fire_risk,
                animal_harm,
                soil_harm,
                risk_summary,
                latitude,
                longitude,
                gps_fix,
                status,
                source,
                image_url,
                created_at,
            ),
        )
        conn.commit()
        report_id = cur.lastrowid
        row = conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()

    return serialize_report(row)


def serialize_report(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "waste_type": row["waste_type"],
        "detected_object": row["detected_object"],
        "fire_risk": bool(row["fire_risk"]),
        "animal_harm": bool(row["animal_harm"]),
        "soil_harm": bool(row["soil_harm"]),
        "risk_summary": row["risk_summary"],
        "latitude": row["latitude"],
        "longitude": row["longitude"],
        "gps_fix": bool(row["gps_fix"]),
        "status": row["status"],
        "source": row["source"],
        "image_url": row["image_url"],
        "created_at": row["created_at"],
    }


@app.route("/")
@app.route("/map")
def map_page():
    return render_template("trash_map.html")


@app.route("/uploads/<path:filename>")
def uploaded_file(filename: str):
    return send_from_directory(UPLOAD_DIR, filename)


@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({"ok": True, "db": str(DB_PATH)}), 200


@app.route("/api/reports", methods=["GET"])
def get_reports():
    waste_type = request.args.get("waste_type", "all").strip()
    status = request.args.get("status", "all").strip()
    fire_only = parse_bool(request.args.get("fire_risk"), False)
    animal_only = parse_bool(request.args.get("animal_harm"), False)

    with get_db() as conn:
        all_rows = conn.execute("SELECT * FROM reports ORDER BY id DESC").fetchall()

    all_serialized = [serialize_report(r) for r in all_rows]
    stats = {
        "total": len(all_serialized),
        "active": sum(1 for r in all_serialized if r["status"] != "cleaned"),
        "fire_risk": sum(1 for r in all_serialized if r["fire_risk"]),
        "animal_harm": sum(1 for r in all_serialized if r["animal_harm"]),
    }

    filtered = []
    for r in all_serialized:
        if waste_type and waste_type != "all" and r["waste_type"] != waste_type:
            continue
        if status and status != "all" and r["status"] != status:
            continue
        if fire_only and not r["fire_risk"]:
            continue
        if animal_only and not r["animal_harm"]:
            continue
        filtered.append(r)

    return jsonify({"reports": filtered, "stats": stats}), 200


@app.route("/api/reports", methods=["POST"])
def create_report():
    if request.content_type and "multipart/form-data" in request.content_type:
        data = request.form.to_dict()
        image_url = save_uploaded_image(request.files.get("image"))
    else:
        data = request.get_json(silent=True) or {}
        image_url = data.get("image_url")

    created = insert_report(data, image_url=image_url)
    return jsonify(created), 201


@app.route("/api/reports/<int:report_id>/status", methods=["PATCH", "POST"])
def update_report_status(report_id: int):
    body = request.get_json(silent=True) or {}
    new_status = str(body.get("status", "")).strip()
    if new_status not in VALID_STATUSES:
        return jsonify({"error": "Недопустимый статус"}), 400

    with get_db() as conn:
        cur = conn.execute(
            "UPDATE reports SET status = ? WHERE id = ?",
            (new_status, report_id),
        )
        conn.commit()
        if cur.rowcount == 0:
            return jsonify({"error": "Запись не найдена"}), 404
        row = conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()

    return jsonify(serialize_report(row)), 200


@app.route("/api/recognize", methods=["POST"])
def recognize_and_report():
    image_bytes = None
    mime_type = "image/jpeg"
    saved_image_url = None
    meta = {}

    if request.files and request.files.get("image"):
        img_file = request.files["image"]
        mime_type = img_file.mimetype or "image/jpeg"
        image_bytes = img_file.read()
        img_file.stream.seek(0)
        meta = request.form.to_dict()
    elif request.data:
        image_bytes = request.data
        mime_type = request.mimetype or "image/jpeg"
        meta = request.args.to_dict()
    else:
        body = request.get_json(silent=True) or {}
        meta = body
        if isinstance(body.get("image_bytes"), list):
            image_bytes = bytes(body["image_bytes"])

    if not image_bytes:
        return jsonify({"ok": False, "error": "Изображение не передано"}), 400

    try:
        ai_result = analyze_image_with_gemini(image_bytes, mime_type=mime_type)
    except Exception as exc:
        return jsonify({"ok": False, "saved": False, "error": f"Ошибка Gemini: {exc}"}), 500

    has_trash = parse_bool(ai_result.get("has_trash"), False)
    waste_type = str(ai_result.get("waste_type", "none")).strip()

    if not has_trash or waste_type not in VALID_WASTE_TYPES:
        return jsonify({
            "ok": True,
            "saved": False,
            "has_trash": False,
            "is_outdoor": parse_bool(ai_result.get("is_outdoor"), False),
            "waste_type": "none",
            "detected_object": ai_result.get("detected_object", "Мусор не обнаружен"),
            "risk_summary": ai_result.get("risk_summary", "В кадре не обнаружен мусор."),
        }), 200

    if request.files and request.files.get("image"):
        saved_image_url = save_uploaded_image(request.files["image"])
    else:
        ext = ".jpg" if "jpeg" in mime_type else ".png"
        fname = f"{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}{ext}"
        (UPLOAD_DIR / fname).write_bytes(image_bytes)
        saved_image_url = f"/uploads/{fname}"

    report_payload = {
        "waste_type": waste_type,
        "detected_object": ai_result.get("detected_object") or meta.get("detected_object") or "Мусор",
        "fire_risk": ai_result.get("fire_risk", False),
        "animal_harm": ai_result.get("animal_harm", False),
        "soil_harm": ai_result.get("soil_harm", False),
        "risk_summary": ai_result.get("risk_summary") or meta.get("risk_summary") or "",
        "latitude": meta.get("latitude", DEFAULT_LAT),
        "longitude": meta.get("longitude", DEFAULT_LON),
        "gps_fix": meta.get("gps_fix", False),
        "status": "new",
        "source": meta.get("source", "esp32_ai"),
    }

    created = insert_report(report_payload, image_url=saved_image_url)
    return jsonify({
        "ok": True,
        "saved": True,
        "has_trash": True,
        "is_outdoor": parse_bool(ai_result.get("is_outdoor"), False),
        "report": created,
        "id": created["id"],
        "waste_type": created["waste_type"],
        "detected_object": created["detected_object"],
        "fire_risk": created["fire_risk"],
        "animal_harm": created["animal_harm"],
        "soil_harm": created["soil_harm"],
        "risk_summary": created["risk_summary"],
    }), 201


init_db()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
