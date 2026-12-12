import os
import logging
import time
import sqlite3
import threading
import hmac
import math
from typing import Optional
from collections import deque
from pathlib import Path

import requests
import uvicorn
from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Header, Request
from pydantic import BaseModel, Field, field_validator
from PIL import Image, ImageOps, UnidentifiedImageError
from io import BytesIO
import base64

app = FastAPI(title="Agro Bot Backend", version="2.0.0")
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("agrobot")

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "llava:latest")
NODEMCU_URL = os.getenv("NODEMCU_URL", "").rstrip("/")
API_TOKEN = os.getenv("AGROBOT_API_TOKEN")
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_PIXELS = 30_000_000
SENSOR_MAX_AGE_SECONDS = int(os.getenv("SENSOR_MAX_AGE_SECONDS", "300"))
PUMP_START_SOIL_MOISTURE = float(os.getenv("PUMP_START_SOIL_MOISTURE", "35"))
PUMP_MAX_SECONDS = int(os.getenv("PUMP_MAX_SECONDS", "300"))
FAN_START_TEMPERATURE = float(os.getenv("FAN_START_TEMPERATURE", "30"))
FAN_MAX_SECONDS = int(os.getenv("FAN_MAX_SECONDS", "600"))
AI_RATE_LIMIT = int(os.getenv("AI_RATE_LIMIT", "10"))
AI_RATE_WINDOW_SECONDS = int(os.getenv("AI_RATE_WINDOW_SECONDS", "60"))
DB_PATH = Path(os.getenv("AGROBOT_DB", "agrobot.db"))

# Latest readings are kept in memory. A NodeMCU can POST new readings to /sensor-data.
sensor_state = {
    "temperature": None,
    "humidity": None,
    "soil_moisture": None,
    "ai_advice": "Waiting for sensor readings.",
    "updated_at": None,
}
sensor_lock = threading.RLock()
ollama_semaphore = threading.BoundedSemaphore(2)
ai_requests = {}
ai_requests_lock = threading.RLock()


def require_api_token(authorization: Optional[str]) -> None:
    if not API_TOKEN:
        raise HTTPException(status_code=503, detail="AGROBOT_API_TOKEN is not configured.")
    if not authorization or not hmac.compare_digest(authorization, f"Bearer {API_TOKEN}"):
        raise HTTPException(status_code=401, detail="Invalid API token.")


def init_database() -> None:
    with sqlite3.connect(DB_PATH) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS sensor_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                temperature REAL,
                humidity REAL,
                soil_moisture REAL,
                ai_advice TEXT,
                updated_at REAL
            )
            """
        )
        row = connection.execute(
            "SELECT temperature, humidity, soil_moisture, ai_advice, updated_at "
            "FROM sensor_state WHERE id = 1"
        ).fetchone()
        if row:
            with sensor_lock:
                sensor_state.update(
                    {
                        "temperature": row[0],
                        "humidity": row[1],
                        "soil_moisture": row[2],
                        "ai_advice": row[3] or sensor_state["ai_advice"],
                        "updated_at": row[4],
                    }
                )


def save_sensor_state() -> None:
    with sqlite3.connect(DB_PATH) as connection:
        connection.execute(
            """
            INSERT INTO sensor_state
                (id, temperature, humidity, soil_moisture, ai_advice, updated_at)
            VALUES (1, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                temperature=excluded.temperature,
                humidity=excluded.humidity,
                soil_moisture=excluded.soil_moisture,
                ai_advice=excluded.ai_advice,
                updated_at=excluded.updated_at
            """,
            (
                sensor_state["temperature"],
                sensor_state["humidity"],
                sensor_state["soil_moisture"],
                sensor_state["ai_advice"],
                sensor_state["updated_at"],
            ),
        )


class QuestionRequest(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    temperature: Optional[float] = Field(default=None, ge=-20, le=100)
    humidity: Optional[float] = Field(default=None, ge=0, le=100)
    soil_moisture: Optional[float] = Field(default=None, ge=0, le=100)
    crop: str = Field(default="unspecified", max_length=80)

    @field_validator("question", "crop")
    @classmethod
    def reject_blank_or_nonfinite(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Value cannot be blank.")
        return value

    @field_validator("temperature", "humidity", "soil_moisture")
    @classmethod
    def reject_nan(cls, value: Optional[float]) -> Optional[float]:
        if value is not None and not math.isfinite(value):
            raise ValueError("Value must be finite.")
        return value


class SensorRequest(BaseModel):
    temperature: Optional[float] = Field(default=None, ge=-20, le=100)
    humidity: Optional[float] = Field(default=None, ge=0, le=100)
    soil_moisture: Optional[float] = Field(default=None, ge=0, le=100)

    @field_validator("temperature", "humidity", "soil_moisture")
    @classmethod
    def reject_nan(cls, value: Optional[float]) -> Optional[float]:
        if value is not None and not math.isfinite(value):
            raise ValueError("Value must be finite.")
        return value


class ControlRequest(BaseModel):
    device: str
    state: str
    device_id: str = "nodemcu_01"


def ollama_post(payload, timeout=180):
    acquired = False
    try:
        if not ollama_semaphore.acquire(timeout=timeout):
            raise HTTPException(status_code=429, detail="Too many AI requests. Try again shortly.")
        acquired = True
        try:
            response = requests.post(
                f"{OLLAMA_URL}/api/generate", json=payload, timeout=(10, timeout)
            )
            response.raise_for_status()
            data = response.json()
        except requests.exceptions.Timeout as exc:
            raise HTTPException(status_code=504, detail="Ollama request timed out.") from exc
        except requests.exceptions.ConnectionError as exc:
            raise HTTPException(status_code=503, detail=f"Cannot connect to Ollama at {OLLAMA_URL}.") from exc
        except requests.exceptions.HTTPError as exc:
            detail = exc.response.text[:500] if exc.response is not None else str(exc)
            raise HTTPException(status_code=502, detail=f"Ollama error: {detail}") from exc
        except (requests.RequestException, ValueError) as exc:
            raise HTTPException(status_code=502, detail=f"Ollama request failed: {exc}") from exc
    finally:
        if acquired:
            ollama_semaphore.release()
    if data.get("error"):
        raise HTTPException(status_code=502, detail=data["error"])
    answer = data.get("response", "")
    if not isinstance(answer, str) or not answer.strip():
        raise HTTPException(status_code=502, detail="Ollama returned an empty answer.")
    return answer.strip()


@app.get("/")
def home():
    return {"status": "online", "server": "Agro Bot Backend", "model": OLLAMA_MODEL}


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.get("/ollama-status")
def ollama_status():
    try:
        response = requests.get(f"{OLLAMA_URL}/api/tags", timeout=8)
        response.raise_for_status()
        models = [m.get("name", "") for m in response.json().get("models", [])]
        return {"ollama": "online", "model": OLLAMA_MODEL, "model_available": OLLAMA_MODEL in models, "installed_models": models}
    except requests.RequestException as exc:
        raise HTTPException(status_code=503, detail=f"Ollama unavailable: {exc}") from exc


@app.get("/latest")
def latest_sensor_data(
    authorization: Optional[str] = Header(default=None),
):
    require_api_token(authorization)
    with sensor_lock:
        state = dict(sensor_state)
    if state["updated_at"] is None:
        raise HTTPException(status_code=503, detail="No sensor readings have been received.")
    age = time.time() - float(state["updated_at"])
    if age > SENSOR_MAX_AGE_SECONDS:
        raise HTTPException(
            status_code=503,
            detail=f"Sensor readings are stale ({int(age)} seconds old).",
        )
    state["sensor_age_seconds"] = int(max(0, age))
    state["sensor_status"] = "fresh"
    return state


@app.post("/sensor-data")
def receive_sensor_data(
    data: SensorRequest,
    authorization: Optional[str] = Header(default=None),
):
    require_api_token(authorization)
    with sensor_lock:
        sensor_state.update(data.model_dump(exclude_none=False))
        sensor_state["updated_at"] = time.time()
        save_sensor_state()
        data_snapshot = dict(sensor_state)
    log.info(
        "Sensor update: temperature=%s, humidity=%s, soil_moisture=%s",
        data_snapshot["temperature"],
        data_snapshot["humidity"],
        data_snapshot["soil_moisture"],
    )
    return {"status": "received", "data": data_snapshot}


def ai_rate_limit(request: Request) -> None:
    client = request.client.host if request.client else "unknown"
    now = time.monotonic()
    with ai_requests_lock:
        timestamps = ai_requests.setdefault(client, deque())
        while timestamps and now - timestamps[0] > AI_RATE_WINDOW_SECONDS:
            timestamps.popleft()
        if len(timestamps) >= AI_RATE_LIMIT:
            raise HTTPException(
                status_code=429,
                detail=f"AI request limit reached. Try again in {AI_RATE_WINDOW_SECONDS} seconds.",
            )
        timestamps.append(now)


@app.post("/ask-ai")
def ask_ai(
    data: QuestionRequest,
    request: Request,
    authorization: Optional[str] = Header(default=None),
):
    require_api_token(authorization)
    ai_rate_limit(request)
    data.question = data.question.strip()
    if not data.question:
        raise HTTPException(status_code=422, detail="Question cannot be blank.")
    data.crop = data.crop.strip() or "unspecified"
    context = (
        f"Crop: {data.crop}. Temperature: {data.temperature}. "
        f"Humidity: {data.humidity}. Soil moisture: {data.soil_moisture}."
    )
    prompt = (
        "You are Agro AI, an educational crop-care assistant. Give practical, "
        "cautious advice. Do not claim a diagnosis from missing information. "
        "Mention when local expert confirmation or additional measurements are needed.\n\n"
        f"Sensor context: {context}\nFarmer question: {data.question}"
    )
    answer = ollama_post({"model": OLLAMA_MODEL, "prompt": prompt, "stream": False}, timeout=180)
    with sensor_lock:
        sensor_state["ai_advice"] = answer
        save_sensor_state()
    log.info("AI question answered for crop=%s", data.crop)
    return {"status": "success", "answer": answer}


@app.post("/control")
def control_device(
    data: ControlRequest,
    authorization: Optional[str] = Header(default=None),
):
    require_api_token(authorization)
    device = data.device.lower().strip()
    state = data.state.lower().strip()
    if device not in {"pump", "fan"}:
        raise HTTPException(status_code=400, detail="Device must be pump or fan.")
    if state not in {"on", "off"}:
        raise HTTPException(status_code=400, detail="State must be on or off.")
    if not NODEMCU_URL:
        raise HTTPException(
            status_code=503,
            detail="NodeMCU is not configured. Set NODEMCU_URL on the backend laptop first."
        )
    with sensor_lock:
        soil = sensor_state["soil_moisture"]
        temperature = sensor_state["temperature"]
        updated_at = sensor_state["updated_at"]
    max_runtime = None
    if device == "pump" and state == "on":
        if updated_at is None or time.time() - float(updated_at) > SENSOR_MAX_AGE_SECONDS:
            raise HTTPException(status_code=409, detail="Cannot start the pump with stale sensor readings.")
        if soil is None:
            raise HTTPException(status_code=409, detail="Soil moisture reading is required to start the pump.")
        if float(soil) >= PUMP_START_SOIL_MOISTURE:
            raise HTTPException(
                status_code=409,
                detail=f"Pump blocked: soil moisture is already above {PUMP_START_SOIL_MOISTURE:g}%.",
            )
        max_runtime = PUMP_MAX_SECONDS
    if device == "fan" and state == "on":
        if updated_at is None or time.time() - float(updated_at) > SENSOR_MAX_AGE_SECONDS:
            raise HTTPException(status_code=409, detail="Cannot start the fan with stale sensor readings.")
        if temperature is None:
            raise HTTPException(status_code=409, detail="Temperature reading is required to start the fan.")
        if float(temperature) < FAN_START_TEMPERATURE:
            raise HTTPException(
                status_code=409,
                detail=f"Fan blocked: temperature is below {FAN_START_TEMPERATURE:g} C.",
            )
        max_runtime = FAN_MAX_SECONDS
    try:
        response = requests.post(
            f"{NODEMCU_URL}/control",
            headers={"X-AgroBot-Token": API_TOKEN},
            json={
                "device": device,
                "state": state,
                "device_id": data.device_id,
                "max_runtime_seconds": max_runtime,
            },
            timeout=5,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"NodeMCU command failed: {exc}") from exc
    log.info("Device command sent: %s=%s", device, state)
    return {"status": "sent", "message": f"{device.title()} command sent to NodeMCU", "device_response": response.text[:500]}


def prepare_image(raw: bytes) -> bytes:
    try:
        with Image.open(BytesIO(raw)) as image:
            if image.format not in {"JPEG", "PNG", "WEBP"}:
                raise ValueError("Only JPEG, PNG, and WEBP images are supported.")
            if image.width * image.height > MAX_PIXELS:
                raise ValueError("Image resolution is too large.")
            image.load()
            image = ImageOps.exif_transpose(image).convert("RGB")
            output = BytesIO()
            image.save(output, format="PNG", optimize=True)
            return output.getvalue()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid image: {exc}") from exc


@app.post("/analyze")
def analyze_image(
    image: UploadFile = File(...),
    prompt: str = Form("Analyze this plant image."),
    request: Request = None,
    authorization: Optional[str] = Header(default=None),
):
    require_api_token(authorization)
    if request is not None:
        ai_rate_limit(request)
    prompt = prompt.strip()[:4000]
    if not prompt:
        raise HTTPException(status_code=422, detail="Prompt cannot be blank.")
    raw = image.file.read(MAX_IMAGE_BYTES + 1)
    image.file.close()
    if not raw:
        raise HTTPException(status_code=400, detail="Empty image upload.")
    if len(raw) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="Image exceeds 10 MB.")
    clean = prepare_image(raw)
    encoded = base64.b64encode(clean).decode("ascii")
    answer = ollama_post({"model": OLLAMA_MODEL, "prompt": prompt, "images": [encoded], "stream": False}, timeout=300)
    return {"status": "success", "filename": image.filename, "model": OLLAMA_MODEL, "response": answer, "analysis": answer}


@app.on_event("startup")
def startup_validation():
    if not API_TOKEN:
        raise RuntimeError("AGROBOT_API_TOKEN must be set before starting the server.")
    init_database()
    try:
        response = requests.get(f"{OLLAMA_URL}/api/tags", timeout=8)
        response.raise_for_status()
        models = [m.get("name", "") for m in response.json().get("models", [])]
        if OLLAMA_MODEL not in models:
            log.warning(
                "Configured Ollama model '%s' is not currently installed. Installed models: %s",
                OLLAMA_MODEL,
                models,
            )
    except requests.RequestException as exc:
        log.warning("Ollama is not reachable at startup: %s", exc)
    if not NODEMCU_URL:
        log.warning("NODEMCU_URL is not configured; device control will be disabled.")


if __name__ == "__main__":
    ssl_certfile = os.getenv("SSL_CERTFILE")
    ssl_keyfile = os.getenv("SSL_KEYFILE")
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8000")),
        log_level="info",
        ssl_certfile=ssl_certfile,
        ssl_keyfile=ssl_keyfile,
    )
