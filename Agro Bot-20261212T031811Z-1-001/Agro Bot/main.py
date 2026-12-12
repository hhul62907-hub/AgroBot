import json
import os
from functools import partial

from kivy.lang import Builder
from kivy.clock import mainthread
from kivy.network.urlrequest import UrlRequest
from kivy.properties import StringProperty, BooleanProperty
from kivymd.app import MDApp
from kivymd.uix.screen import MDScreen

# Change this to the LAN IPv4 address of the laptop running dataserver.py.
LAPTOP_API = os.getenv("AGROBOT_API_URL", "http://192.168.0.3:8000").rstrip("/")
API_TOKEN = os.getenv("AGROBOT_API_TOKEN", "")
REQUEST_TIMEOUT = 15


class AgroLayout(MDScreen):
    temperature = StringProperty("-- °C")
    humidity = StringProperty("-- %")
    soil_moisture = StringProperty("-- %")
    ai_answer = StringProperty(
        "Ask Agro AI for irrigation, fertilizer, pest, or crop-care advice."
    )
    connection_status = StringProperty("Not connected")
    pump_on = BooleanProperty(False)
    fan_on = BooleanProperty(False)

    def refresh_sensor_data(self):
        self.connection_status = "Connecting to laptop..."
        UrlRequest(
            f"{LAPTOP_API}/latest",
            on_success=self.update_sensor_data,
            on_failure=self.connection_failed,
            on_error=self.connection_failed,
            req_headers={"Authorization": f"Bearer {API_TOKEN}"},
            timeout=REQUEST_TIMEOUT,
            method="GET",
        )

    @mainthread
    def update_sensor_data(self, request, result):
        self.temperature = self._format_value(result.get("temperature"), "°C")
        self.humidity = self._format_value(result.get("humidity"), "%")
        self.soil_moisture = self._format_value(result.get("soil_moisture"), "%")
        if result.get("ai_advice"):
            self.ai_answer = str(result["ai_advice"])
        self.connection_status = "Connected to laptop"

    @staticmethod
    def _format_value(value, unit):
        return f"{value} {unit}" if value is not None else f"-- {unit}"

    @mainthread
    def connection_failed(self, request, result):
        self.connection_status = "Cannot reach laptop server"

    def ask_ai(self):
        question = self.ids.question_input.text.strip()
        if not question:
            self.ai_answer = "Please enter a question first."
            return

        self.ai_answer = "Agro AI is thinking..."
        payload = {
            "question": question,
            "temperature": self._number_or_none(self.temperature),
            "humidity": self._number_or_none(self.humidity),
            "soil_moisture": self._number_or_none(self.soil_moisture),
            "crop": "tomato",
        }
        UrlRequest(
            f"{LAPTOP_API}/ask-ai",
            req_body=json.dumps(payload),
            req_headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {API_TOKEN}",
            },
            method="POST",
            on_success=self.show_ai_answer,
            on_failure=self.show_ai_error,
            on_error=self.show_ai_error,
            timeout=180,
        )

    @staticmethod
    def _number_or_none(value):
        try:
            return float(value.split()[0])
        except (ValueError, IndexError, AttributeError):
            return None

    @mainthread
    def show_ai_answer(self, request, result):
        self.ai_answer = result.get("answer", "No answer received.")

    @mainthread
    def show_ai_error(self, request, result):
        detail = ""
        try:
            detail = result.get("detail", "") if isinstance(result, dict) else str(result)
        except Exception:
            pass
        self.ai_answer = "Could not get an AI response. " + str(detail)

    def toggle_pump(self, active):
        self._send_device_command("pump", active)

    def toggle_fan(self, active):
        self._send_device_command("fan", active)

    def _send_device_command(self, device, active):
        desired_state = "on" if active else "off"
        self.connection_status = f"Sending {device} command..."
        payload = {
            "device": device,
            "state": desired_state,
            "device_id": "nodemcu_01",
        }
        UrlRequest(
            f"{LAPTOP_API}/control",
            req_body=json.dumps(payload),
            req_headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {API_TOKEN}",
            },
            method="POST",
            on_success=partial(self.command_sent, device, active),
            on_failure=partial(self.command_failed, device, active),
            on_error=partial(self.command_failed, device, active),
            timeout=10,
        )

    @mainthread
    def command_sent(self, device, active, request, result):
        if device == "pump":
            self.pump_on = active
        elif device == "fan":
            self.fan_on = active
        self.connection_status = result.get("message", f"{device.title()} command sent")

    @mainthread
    def command_failed(self, device, active, request, result):
        # Return the switch to its previous state if the server/device rejected it.
        if device == "pump":
            self.ids.pump_switch.active = self.pump_on
        elif device == "fan":
            self.ids.fan_switch.active = self.fan_on
        detail = result.get("detail", "Check laptop and NodeMCU connection.") if isinstance(result, dict) else "Check laptop and NodeMCU connection."
        self.connection_status = f"{device.title()} command failed: {detail}"


class AgroBot(MDApp):
    title = "Agro AI"

    def build(self):
        Builder.load_file("agro.kv")
        return AgroLayout()

    def on_start(self):
        self.root.refresh_sensor_data()


if __name__ == "__main__":
    AgroBot().run()
