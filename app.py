import os
from typing import Literal
from flask import Flask, jsonify, request
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

app = Flask(__name__)

# Инициализация клиента (берет GEMINI_API_KEY из переменных окружения Render)
client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))

# Быстрая модель для оперативного ответа роботу (при необходимости можно поменять)
MODEL_ID = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")


class MushroomCommand(BaseModel):
    detected: bool = Field(description="Есть ли в кадре гриб")
    toxicity: Literal["poisonous", "edible", "unknown", "none"] = Field(
        description="poisonous — ядовитый, edible — съедобный, unknown — неясно, none — гриба нет"
    )
    action: Literal["collect", "ignore", "approach", "search"] = Field(
        description="collect — собрать, ignore — объехать/пропустить, approach — подъехать ближе, search — продолжить поиск"
    )
    offset_x: int = Field(
        description="Горизонтальное смещение объекта от центра кадра от -100 (слева) до +100 (справа); 0 если по центру или нет цели"
    )
    confidence: float = Field(description="Уверенность оценки от 0.0 до 1.0")


SYSTEM_INSTRUCTION = """
Ты — модуль машинного зрения для учебного робота-сборщика грибов.
Проанализируй кадр с камеры перед манипулятором и верни строго JSON по заданной схеме.
Правила принятия решения:
- Если гриб явно ядовитый (например, красный или пантерный мухомор, бледная поганка, ложноопенок) и хорошо виден — toxicity="poisonous", action="collect".
- Если гриб съедобный (например, белый, подосиновик, шампиньон, лисичка) — toxicity="edible", action="ignore".
- Если гриб виден издалека или частично — action="approach" и укажи offset_x.
- Если грибов на кадре нет — detected=false, toxicity="none", action="search", offset_x=0.
Не выдумывай факты при плохом освещении или размытии: ставь toxicity="unknown" и action="search".
"""


def extract_image_bytes(req) -> bytes | None:
    """Поддерживает и сырой JPEG в теле запроса, и multipart/form-data."""
    if "image" in req.files:
        data = req.files["image"].read()
        return data if data else None
    if req.data:
        return req.data
    return None


@app.post("/analyze-mushroom")
def analyze_mushroom():
    image_bytes = extract_image_bytes(request)
    if not image_bytes:
        return jsonify({"error": "Image bytes not provided"}), 400

    mime_type = request.headers.get("Content-Type", "image/jpeg").split(";")[0].strip()
    if mime_type not in ("image/jpeg", "image/png", "image/webp"):
        mime_type = "image/jpeg"

    try:
        response = client.models.generate_content(
            model=MODEL_ID,
            contents=[
                types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
                "Оцени гриб на кадре и выдай команду для робота.",
            ],
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_INSTRUCTION,
                temperature=0.1,
                response_mime_type="application/json",
                response_schema=MushroomCommand,
            ),
        )

        # response.parsed уже является экземпляром MushroomCommand при валидном JSON
        if response.parsed is not None:
            payload = response.parsed.model_dump()
        else:
            payload = MushroomCommand.model_validate_json(response.text).model_dump()

        # Ограничиваем offset_x диапазоном [-100, 100] на случай выхода за границы
        payload["offset_x"] = max(-100, min(100, int(payload["offset_x"])))
        return jsonify(payload), 200

    except Exception as exc:
        app.logger.exception("Ошибка при обращении к Gemini API")
        return jsonify({"error": str(exc)}), 502
