import io
import os
import time
import logging

from flask import Flask, request, jsonify, send_file, Response
from google import genai
from google.genai import types
from gtts import gTTS

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()

client = genai.Client(api_key=API_KEY) if API_KEY else None


@app.get("/")
def home():
    return jsonify({"status": "online", "server": "ESP32 AI Robot", "model": MODEL})


@app.get("/health")
def health():
    return jsonify({"status": "ok", "ai_key_configured": client is not None, "model": MODEL})

@app.get("/player")
def player():
    html = """<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Тест аудиогида — плеер</title>
  <style>
    body { font-family: Arial, sans-serif; max-width: 520px; margin: 28px auto; padding: 0 16px; }
    button, input { margin: 8px 0; font-size: 15px; }
    button { padding: 10px 16px; cursor: pointer; }
    #status { margin-top: 10px; color: #333; }
  </style>
</head>
<body>
  <h2>Проверка озвучки экспоната</h2>
  <p>Выберите фото в формате JPEG и нажмите кнопку — запрос уйдёт на <code>/vision</code>.</p>
  <input id="photoInput" type="file" accept="image/jpeg,image/*"><br>
  <button id="sendBtn" type="button">Озвучить фото</button>
  <div id="status">Ожидание файла...</div>
  <audio id="audioPlayer" controls style="width: 100%; margin-top: 14px;"></audio>

  <script>
    const input = document.getElementById("photoInput");
    const btn = document.getElementById("sendBtn");
    const statusEl = document.getElementById("status");
    const player = document.getElementById("audioPlayer");

    btn.addEventListener("click", async () => {
      if (!input.files || !input.files[0]) {
        statusEl.textContent = "Сначала выберите изображение.";
        return;
      }

      const formData = new FormData();
      formData.append("image", input.files[0]);

      btn.disabled = true;
      statusEl.textContent = "Отправка на /vision и генерация MP3...";

      try {
        const resp = await fetch("/vision", { method: "POST", body: formData });
        if (!resp.ok) {
          const errText = await resp.text();
          statusEl.textContent = "Ошибка " + resp.status + ": " + errText;
          return;
        }

        const blob = await resp.blob();
        const url = URL.createObjectURL(blob);
        player.src = url;
        await player.play().catch(() => {});
        statusEl.textContent = "Готово! Получено " + blob.size + " байт MP3.";
      } catch (e) {
        statusEl.textContent = "Сбой запроса: " + e.message;
      } finally {
        btn.disabled = false;
      }
    });
  </script>
</body>
</html>"""
    return Response(html, mimetype="text/html; charset=utf-8")

def analyze_image(image_bytes):
    prompt = (
        "Ты голосовой помощник в музее для незрячего посетителя. "
        "Опиши предмет или экспонат на фотографии на русском языке, "
        "понятно и кратко — не более двух предложений. Не выдумывай детали."
    )

    last_error = None
    for attempt in range(3):
        try:
            response = client.models.generate_content(
                model=MODEL,
                contents=[
                    types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"),
                    prompt,
                ],
            )
            answer = (response.text or "").strip()
            if not answer:
                raise ValueError("Gemini вернул пустой ответ")
            return answer
        except Exception as exc:
            last_error = exc
            error_text = str(exc)
            logger.warning("Gemini attempt %d/3 failed: %s", attempt + 1, error_text[:300])
            temporary = any(
                m in error_text for m in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED", "500", "504")
            )
            if not temporary or attempt == 2:
                raise
            time.sleep(2 ** attempt)
    raise last_error


@app.post("/vision")
def vision():
    if client is None:
        return jsonify({"status": "error", "error": "GEMINI_API_KEY не настроен"}), 503

    image = request.files.get("image")
    if image is None:
        return jsonify({"status": "error", "error": "Отправьте фото в поле image"}), 400

    image_bytes = image.read()
    if not image_bytes or not image_bytes.startswith(b"\xff\xd8\xff"):
        return jsonify({"status": "error", "error": "Ожидается корректный JPEG"}), 400

    try:
        answer = analyze_image(image_bytes)
        logger.info("Gemini ответ: %s", answer)

        tts = gTTS(text=answer, lang="ru")
        mp3_fp = io.BytesIO()
        tts.write_to_fp(mp3_fp)
        mp3_fp.seek(0)

        return send_file(
            mp3_fp,
            mimetype="audio/mpeg",
            as_attachment=False,
            download_name="speech.mp3",
        )
    except Exception:
        logger.exception("Ошибка обработки фото или синтеза речи")
        return jsonify({"status": "error", "error": "Ошибка сервера при генерации аудио"}), 502
