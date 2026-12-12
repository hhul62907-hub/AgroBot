# Agro Bot - rewritten starter project

## Project parts
- `main.py` and `agro.kv`: KivyMD mobile app (Dashboard, AI Assistant, Controls).
- `dataserver.py`: FastAPI backend for the mobile app, Ollama/LLaVA, sensor readings, and optional NodeMCU forwarding.
- `buildozer.spec`: Android packaging configuration.

## Backend laptop setup
1. Install Ollama and make sure `llava:latest` is installed (`ollama pull llava:latest`).
2. In a Python virtual environment run `python -m pip install -r requirements-server.txt`.
3. Start Ollama, then run `python dataserver.py`.
4. Find the backend laptop IPv4 address with `ipconfig`.
5. Put that address in `LAPTOP_API` near the top of `main.py`.
6. Open `http://BACKEND-IP:8000/docs` from a device on the same trusted Wi-Fi network.

## NodeMCU note
The backend accepts readings at `POST /sensor-data` and serves them at `GET /latest`. To forward pump/fan commands, set the backend environment variable `NODEMCU_URL` to the NodeMCU's HTTP base URL, for example `http://192.168.0.50`. The NodeMCU must implement `POST /control` with JSON fields `device`, `state`, and `device_id`. Until configured, the app reports that NodeMCU is not configured rather than pretending a command succeeded.

Example PowerShell before starting the backend (replace with the NodeMCU's actual IP):
```powershell
$env:NODEMCU_URL = "http://192.168.0.50"
python dataserver.py
```

## Sensor data format
A sensor controller can POST JSON to `/sensor-data`, for example:
```json
{"temperature": 25.4, "humidity": 62, "soil_moisture": 48}
```

## Run mobile app on desktop for a quick test
Install `requirements-mobile.txt`, then run `python main.py`. Android builds require Buildozer in a supported Linux environment; Windows users commonly use WSL2.

## Important
- Both laptop and phone must be on the same trusted Wi-Fi network.
- Allow Python through Windows Firewall on a private network.
- `LAPTOP_API` must use the backend laptop's current LAN IP, not `127.0.0.1`.
- The default image API token is for local development only. Do not expose the backend to the public internet.
- The app's pump/fan switches only work after a compatible NodeMCU endpoint is configured. Use appropriate hardware safeguards and do not rely on AI advice as an automatic safety controller.
