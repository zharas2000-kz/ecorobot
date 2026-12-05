import os
import sqlite3
import uuid
from datetime import datetime
from flask import Blueprint, jsonify, render_template, request, send_from_directory

trash_bp = Blueprint("trash_map", __name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# На Render лучше класть временные файлы в /tmp (если нужно) или в рабочую папку проекта
DB_PATH = os.environ.get("TRASH_DB_PATH", os.path.join(BASE_DIR, "trash_reports.db"))
UPLOAD_DIR = os.environ.get("TRASH_UPLOAD_DIR", os.path.join(BASE_DIR, "trash_uploads"))
os.makedirs(UPLOAD_DIR, exist_ok=True)

WASTE_META = {
    "glass": {
        "label": "Стекло",
        "fire_risk": True,
        "animal_harm": True,
        "soil_harm": False,
        "summary": "Пожароопасно на солнце (эффект линзы) и травмоопасно для животных",
    },
    "plastic": {
        "label": "Пластик",
        "fire_risk": False,
        "animal_harm": True,
        "soil_harm": True,
        "summary": "Опасен для животных (проглатывание/запутывание) и загрязняет почву",
    },
    "metal": {
        "label": "Металл",
        "fire_risk": False,
        "animal_harm": True,
        "soil_harm": True,
        "summary": "Острые края травмируют животных, возможна коррозия",
    },
    "hazardous": {
        "label": "Опасные отходы",
        "fire_risk": True,
        "animal_harm": True,
        "soil_harm": True,
        "summary": "Токсично для почвы, воды и животных; возможен риск возгорания",
    },
    "paper_organic": {
        "label": "Бумага / органика",
        "fire_risk": False,
        "animal_harm": False,
        "soil_harm": False,
        "summary": "Локальное загрязнение, привлекает животных к обочинам и тропам",
    },
}


def parse_bool(val, fallback=False):
    if val is None:
        return fallback
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_trash_db():
    conn = get_db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS trash_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            waste_type TEXT NOT NULL,
            detected_object TEXT NOT NULL,
            fire_risk INTEGER NOT NULL DEFAULT 0,
            animal_harm INTEGER NOT NULL DEFAULT 0,
            soil_harm INTEGER NOT NULL DEFAULT 0,
            risk_summary TEXT NOT NULL,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            gps_fix INTEGER NOT NULL DEFAULT 1,
            source TEXT NOT NULL DEFAULT 'esp32_robot',
            status TEXT NOT NULL DEFAULT 'new',
            image_url TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    count = conn.execute("SELECT COUNT(*) AS cnt FROM trash_reports").fetchone()["cnt"]
    if count == 0:
        demo_rows = [
            (
                "glass",
                "Стеклянная бутылка у лесной тропы",
                1,
                1,
                0,
                WASTE_META["glass"]["summary"],
                52.2587,
                77.0150,
                1,
                "demo",
                "new",
                None,
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            ),
            (
                "plastic",
                "Пластиковая упаковка и пакет",
                0,
                1,
                1,
                WASTE_META["plastic"]["summary"],
                52.2387,
                76.9330,
                1,
                "demo",
                "new",
                None,
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            ),
        ]
        conn.executemany(
            """
            INSERT INTO trash_reports (
                waste_type, detected_object, fire_risk, animal_harm, soil_harm,
                risk_summary, latitude, longitude, gps_fix, source, status,
                image_url, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            demo_rows,
        )
    conn.commit()
    conn.close()


@trash_bp.route("/map")
def map_page():
    return render_template("trash_map.html")


@trash_bp.route("/trash-uploads/<filename>")
def trash_upload_file(filename):
    return send_from_directory(UPLOAD_DIR, filename)


@trash_bp.route("/api/reports", methods=["GET"])
def list_reports():
    waste_type = request.args.get("waste_type", "").strip()
    status = request.args.get("status", "").strip()
    fire_only = parse_bool(request.args.get("fire_risk"), False)
    animal_only = parse_bool(request.args.get("animal_harm"), False)

    sql = "SELECT * FROM trash_reports WHERE 1=1"
    params = []

    if waste_type and waste_type != "all":
        sql += " AND waste_type = ?"
        params.append(waste_type)
    if status and status != "all":
        sql += " AND status = ?"
        params.append(status)
    if fire_only:
        sql += " AND fire_risk = 1"
    if animal_only:
        sql += " AND animal_harm = 1"

    sql += " ORDER BY id DESC"

    conn = get_db()
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    stats = conn.execute(
        """
        SELECT
            COUNT(*) AS total,
            SUM(CASE WHEN status = 'new' THEN 1 ELSE 0 END) AS active_count,
            SUM(CASE WHEN fire_risk = 1 THEN 1 ELSE 0 END) AS fire_count,
            SUM(CASE WHEN animal_harm = 1 THEN 1 ELSE 0 END) AS animal_count
        FROM trash_reports
        """
    ).fetchone()
    conn.close()

    return jsonify(
        {
            "reports": rows,
            "stats": {
                "total": stats["total"] or 0,
                "active": stats["active_count"] or 0,
                "fire_risk": stats["fire_count"] or 0,
                "animal_harm": stats["animal_count"] or 0,
            },
        }
    )


@trash_bp.route("/api/reports", methods=["POST"])
def add_report():
    data = request.get_json(silent=True) if request.is_json else request.form

    waste_type = (data.get("waste_type") or "plastic").strip().lower()
    if waste_type not in WASTE_META:
        waste_type = "plastic"

    meta = WASTE_META[waste_type]
    detected_object = (data.get("detected_object") or meta["label"]).strip()

    fire_risk = int(parse_bool(data.get("fire_risk"), meta["fire_risk"]))
    animal_harm = int(parse_bool(data.get("animal_harm"), meta["animal_harm"]))
    soil_harm = int(parse_bool(data.get("soil_harm"), meta["soil_harm"]))
    risk_summary = (data.get("risk_summary") or meta["summary"]).strip()
    gps_fix = int(parse_bool(data.get("gps_fix"), True))
    source = (data.get("source") or "esp32_robot").strip()

    try:
        lat = float(data.get("latitude"))
        lon = float(data.get("longitude"))
    except (TypeError, ValueError):
        return jsonify({"error": "Неверные latitude или longitude"}), 400

    image_url = None
    if "image" in request.files and request.files["image"].filename:
        f = request.files["image"]
        ext = os.path.splitext(f.filename)[1].lower()
        if ext not in (".jpg", ".jpeg", ".png", ".webp"):
            ext = ".jpg"
        fname = f"{uuid.uuid4().hex}{ext}"
        f.save(os.path.join(UPLOAD_DIR, fname))
        image_url = f"/trash-uploads/{fname}"

    created_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    conn = get_db()
    cur = conn.execute(
        """
        INSERT INTO trash_reports (
            waste_type, detected_object, fire_risk, animal_harm, soil_harm,
            risk_summary, latitude, longitude, gps_fix, source, status,
            image_url, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?)
        """,
        (
            waste_type,
            detected_object,
            fire_risk,
            animal_harm,
            soil_harm,
            risk_summary,
            lat,
            lon,
            gps_fix,
            source,
            image_url,
            created_at,
        ),
    )
    new_id = cur.lastrowid
    conn.commit()
    created = dict(conn.execute("SELECT * FROM trash_reports WHERE id = ?", (new_id,)).fetchone())
    conn.close()

    return jsonify({"id": new_id, "report": created}), 201


@trash_bp.route("/api/reports/<int:report_id>/status", methods=["PATCH"])
def patch_status(report_id):
    payload = request.get_json(silent=True) or {}
    new_status = payload.get("status")
    if new_status not in ("new", "cleaned"):
        return jsonify({"error": "Допустимые статусы: 'new' или 'cleaned'"}), 400

    conn = get_db()
    cur = conn.execute("UPDATE trash_reports SET status = ? WHERE id = ?", (new_status, report_id))
    conn.commit()
    conn.close()

    if cur.rowcount == 0:
        return jsonify({"error": "Отчёт не найден"}), 404

    return jsonify({"id": report_id, "status": new_status})
    
@trash_bp.route("/api/reports/<int:report_id>", methods=["DELETE"])
def delete_report(report_id):
    conn = get_db()
    row = conn.execute("SELECT image_url FROM trash_reports WHERE id = ?", (report_id,)).fetchone()
    if row is None:
        conn.close()
        return jsonify({"error": "Отчёт не найден"}), 404

    # Удаляем прикреплённый файл фото с диска, если он был загружен
    image_url = row["image_url"]
    if image_url and image_url.startswith("/trash-uploads/"):
        fname = os.path.basename(image_url)
        fpath = os.path.join(UPLOAD_DIR, fname)
        if os.path.exists(fpath):
            try:
                os.remove(fpath)
            except OSError:
                pass

    conn.execute("DELETE FROM trash_reports WHERE id = ?", (report_id,))
    conn.commit()
    conn.close()

    return jsonify({"deleted": True, "id": report_id}), 200
