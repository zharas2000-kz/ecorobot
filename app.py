import json
import os
import uuid
from flask import Flask, jsonify, render_template, request
from google import genai
from google.genai import types

from trash_map import WASTE_META, init_trash_db, trash_bp

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TEMP_IMG_DIR = os.path.join(BASE_DIR, "temp_scans")
os.makedirs(TEMP_IMG_DIR, exist_ok=True)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024  # до 10 МБ

# Инициализируем таблицу SQLite и подключаем маршруты карты (/map и /api/reports)
init_trash_db()
app.register_blueprint(trash_bp)

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
MODEL_NAME = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")

client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


def guess_mime_type(filename: str) -> str:
    ext = os.path.splitext(filename or "")[1].lower()
    if ext in (".jpg", ".jpeg"):
        return "image/jpeg"
    if ext == ".png":
        return "image/png"
    if ext == ".webp":
        return "image/webp"
    return "image/jpeg"


def analyze_waste_image(image_bytes: bytes, mime_type: str) -> dict:
    """Распознаёт объект на фото и формирует классификацию + текстовый ответ."""
    if not client:
        return {
            "waste_type": "plastic",
            "detected_object": "Объект на фото (резервный режим без API-ключа)",
            "fire_risk": False,
            "animal_harm": True,
            "soil_harm": True,
            "text_response": (
                "Не задан GEMINI_API_KEY. По умолчанию отмечен как пластик: "
                "может вредить животным и загрязнять почву."
            ),
        }

    prompt = (
        "Ты экологический помощник проекта FIRST по мониторингу мусора и биоразнообразия. "
        "Посмотри на фото и определи, какой объект или вид мусора изображён. "
        "Ответь строго в формате JSON без markdown-оформления с полями:\n"
        '{\n'
        '  "waste_type": "glass | plastic | metal | hazardous | paper_organic",\n'
        '  "detected_object": "краткое название объекта на русском",\n'
        '  "fire_risk": true или false,\n'
        '  "animal_harm": true или false,\n'
        '  "soil_harm": true или false,\n'
        '  "text_response": "чёткий текстовый ответ на русском: что распознано, '
        'пожароопасно ли (например стекло на солнце), вредно ли для животных и почвы, '
        'и что лучше сделать"\n'
        "}"
    )

    response = client.models.generate_content(
        model=MODEL_NAME,
        contents=[
            types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
            prompt,
        ],
    )

    raw_text = (response.text or "").strip()

    # Пытаемся распарсить JSON, если модель вернула его в чистом виде или внутри блока ```json
    cleaned = raw_text
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        cleaned = "\n".join(line for line in lines if not line.strip().startswith("```")).strip()

    try:
        parsed = json.loads(cleaned)
        waste_type = str(parsed.get("waste_type", "plastic")).strip().lower()
        if waste_type not in WASTE_META:
            waste_type = "plastic"

        meta = WASTE_META[waste_type]
        detected_object = str(parsed.get("detected_object") or meta["label"]).strip()
        fire_risk = bool(parsed.get("fire_risk", meta["fire_risk"]))
        animal_harm = bool(parsed.get("animal_harm", meta["animal_harm"]))
        soil_harm = bool(parsed.get("soil_harm", meta["soil_harm"]))
        text_response = str(parsed.get("text_response") or "").strip()

        if not text_response:
            text_response = (
                f"Распознано: {detected_object} (категория: {meta['label']}). "
                f"Пожароопасность: {'да' if fire_risk else 'нет'}. "
                f"Вред животным: {'да' if animal_harm else 'нет'}. "
                f"{meta['summary']}."
            )

        return {
            "waste_type": waste_type,
            "detected_object": detected_object,
            "fire_risk": fire_risk,
            "animal_harm": animal_harm,
            "soil_harm": soil_harm,
            "text_response": text_response,
        }
    except Exception:
        # Если модель вернула обычный текст вместо JSON — отдаём его напрямую
        return {
            "waste_type": "plastic",
            "detected_object": "Распознанный объект",
            "fire_risk": False,
            "animal_harm": True,
            "soil_harm": True,
            "text_response": raw_text or "Не удалось распознать объект на изображении.",
        }


@app.route("/")
def home():
    # Если у вас уже есть свой шаблон главной страницы, оставьте его рендер
    return render_template("trash_map.html")


@app.route("/health")
def health():
    return jsonify({"status": "ok", "model": MODEL_NAME})

@app.route("/api/recognize", methods=["GET", "POST"])
def recognize_photo():
    if request.method == "GET":
        return """
        <h3>Проверка /api/recognize</h3>
        <form method="post" enctype="multipart/form-data">
          <input type="file" name="image" accept="image/*" required />
          <button type="submit">Распознать</button>
        </form>
        """
@app.route("/api/recognize", methods=["POST"])
def recognize_photo():
    """Принимает фото (поле 'image') и возвращает текстовый ответ + классификацию."""
    if "image" not in request.files or not request.files["image"].filename:
        return jsonify({"error": "Передайте файл изображения в поле 'image'"}), 400

    file = request.files["image"]
    image_bytes = file.read()
    if not image_bytes:
        return jsonify({"error": "Пустой файл изображения"}), 400

    mime_type = file.mimetype or guess_mime_type(file.filename)

    # При необходимости сохраняем временный файл для отладки
    tmp_name = f"{uuid.uuid4().hex}.jpg"
    with open(os.path.join(TEMP_IMG_DIR, tmp_name), "wb") as f:
        f.write(image_bytes)

    result = analyze_waste_image(image_bytes, mime_type)

    # Если клиент запросил только plain text (?format=text), отдаём чистый текст
    if request.args.get("format") == "text":
        return result["text_response"], 200, {"Content-Type": "text/plain; charset=utf-8"}

    return jsonify(
        {
            "text": result["text_response"],
            "waste_type": result["waste_type"],
            "detected_object": result["detected_object"],
            "fire_risk": result["fire_risk"],
            "animal_harm": result["animal_harm"],
            "soil_harm": result["soil_harm"],
        }
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=True)
