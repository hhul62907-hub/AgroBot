import os
from mimetypes import guess_type
import requests

SERVER_URL = os.getenv(
    "AGROBOT_API_URL",
    "http://192.168.0.3:8000",
).rstrip("/") + "/analyze"
API_TOKEN = os.getenv("AGROBOT_API_TOKEN", "")
IMAGE_PATH = "plant.jpg"
PROMPT = "Identify the visible plant if possible, describe visible leaf condition, and give cautious general recommendations. State uncertainty clearly."

headers = {"Authorization": f"Bearer {API_TOKEN}"}
try:
    with open(IMAGE_PATH, "rb") as image:
        mime_type = guess_type(IMAGE_PATH)[0] or "application/octet-stream"
        response = requests.post(
            SERVER_URL,
            headers=headers,
            files={"image": (os.path.basename(IMAGE_PATH), image, mime_type)},
            data={"prompt": PROMPT},
            timeout=(10, 310),
        )
    response.raise_for_status()
    result = response.json()
    print("\nAI Analysis Result:\n")
    print(result.get("response", result.get("analysis", "No analysis returned.")))
except requests.RequestException as exc:
    print(f"Request failed: {exc}")
except (OSError, ValueError) as exc:
    print(f"Error processing image or response: {exc}")
