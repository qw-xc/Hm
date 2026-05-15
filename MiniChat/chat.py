"""
MiniChat - анонимный P2P-чат через публичный MQTT-брокер.

Никаких IP, никаких аккаунтов, никакой истории.
Сообщения шифруются E2E ключом, выведенным из общего кода комнаты.
Брокер видит только зашифрованный шум.
"""
import base64
import hashlib
import json
import secrets
import threading
import tkinter as tk
import uuid
from tkinter import messagebox, scrolledtext

import paho.mqtt.client as mqtt
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

# ---------- НАСТРОЙКИ ----------
BROKER_HOST = "broker.hivemq.com"   # публичный, бесплатный, без аккаунтов
BROKER_PORT = 1883
SALT = b"minichat-v1-salt"
ITERATIONS = 200_000


# ---------- КРИПТО ----------
def derive_key(code: str) -> bytes:
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=SALT,
        iterations=ITERATIONS,
    )
    raw = kdf.derive(code.encode("utf-8"))
    return base64.urlsafe_b64encode(raw)


def derive_topic(code: str) -> str:
    h = hashlib.sha256(("topic|" + code).encode("utf-8")).hexdigest()[:24]
    return f"minichat/v1/{h}"


def generate_code() -> str:
    return "-".join(secrets.token_hex(2) for _ in range(3))  # типа a3f1-bc92-de44


# ---------- ПРИЛОЖЕНИЕ ----------
class ChatApp:
    def __init__(self):
        self.client_id = uuid.uuid4().hex
        self.username = "User"
        self.room_code = ""
        self.fernet = None
        self.topic = ""
        self.client = None
        self.connected = False

        self.root = tk.Tk()
        self.root.title("MiniChat")
        self.root.geometry("540x460")
        self.root.configure(bg="#2b2d31")

        self.show_menu()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.mainloop()

    # ---------- UI ----------
    def _clear(self):
        for w in self.root.winfo_children():
            w.destroy()

    def show_menu(self):
        self._clear()
        bg = "#2b2d31"
        fg = "#ffffff"
        frame = tk.Frame(self.root, bg=bg)
        frame.pack(expand=True, fill="both")

        tk.Label(frame, text="MiniChat", font=("Segoe UI", 28, "bold"),
                 bg=bg, fg=fg).pack(pady=(30, 4))
        tk.Label(frame, text="Анонимный чат с E2E-шифрованием",
                 font=("Segoe UI", 10), bg=bg, fg="#b5bac1").pack(pady=(0, 18))

        # имя
        tk.Label(frame, text="Твоё имя:", bg=bg, fg=fg).pack()
        self.name_entry = tk.Entry(frame, font=("Segoe UI", 12),
                                   justify="center", width=24)
        self.name_entry.insert(0, "User")
        self.name_entry.pack(pady=(2, 14))

        # код
        tk.Label(frame, text="Код комнаты:", bg=bg, fg=fg).pack()
        self.code_entry = tk.Entry(frame, font=("Consolas", 14, "bold"),
                                   justify="center", width=24,
                                   bg="#383a40", fg="white",
                                   insertbackground="white", relief="flat")
        self.code_entry.pack(pady=(2, 6), ipady=6)

        tk.Button(frame, text="Сгенерировать новый код",
                  command=self.gen_code,
                  bg="#404249", fg="white", relief="flat",
                  font=("Segoe UI", 9), cursor="hand2",
                  padx=10, pady=4).pack(pady=(0, 18))

        tk.Button(frame, text="Войти в чат",
                  command=self.connect,
                  width=28, height=2,
                  font=("Segoe UI", 11, "bold"),
                  bg="#5865f2", fg="white",
                  activebackground="#4752c4",
                  relief="flat", cursor="hand2").pack(pady=4)

        tk.Label(frame, text="Введите ОДИНАКОВЫЙ код у обоих —\nи попадёте в одну комнату.",
                 font=("Segoe UI", 9), bg=bg, fg="#80848e",
                 justify="center").pack(pady=(14, 0))

    def gen_code(self):
        self.code_entry.delete(0, "end")
        self.code_entry.insert(0, generate_code())

    def show_chat(self, status_text):
        self._clear()
        self.root.title(f"MiniChat — {self.room_code}")
        bg = "#313338"

        # верхняя плашка с кодом
        top = tk.Frame(self.root, bg="#1e1f22")
        top.pack(fill="x")
        tk.Label(top, text=f"Комната: {self.room_code}",
                 bg="#1e1f22", fg="#b5bac1",
                 font=("Consolas", 10), padx=10, pady=6).pack(side="left")
        tk.Button(top, text="Покинуть", command=self.disconnect_and_back,
                  bg="#1e1f22", fg="#f23f42", relief="flat",
                  font=("Segoe UI", 9), cursor="hand2").pack(side="right", padx=8)

        # окно сообщений
        self.text = scrolledtext.ScrolledText(
            self.root, state="disabled", wrap="word",
            bg=bg, fg="#dbdee1", font=("Segoe UI", 11),
            insertbackground="white", relief="flat"
        )
        self.text.pack(fill="both", expand=True, padx=8, pady=8)

        # ввод
        bottom = tk.Frame(self.root, bg="#2b2d31")
        bottom.pack(fill="x", padx=8, pady=(0, 8))

        self.entry = tk.Entry(bottom, font=("Segoe UI", 11),
                              bg="#383a40", fg="white",
                              insertbackground="white", relief="flat")
        self.entry.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 6))
        self.entry.bind("<Return>", lambda e: self.send_msg())
        self.entry.focus_set()

        tk.Button(bottom, text="Отправить", command=self.send_msg,
                  bg="#5865f2", fg="white", relief="flat",
                  font=("Segoe UI", 10, "bold"), padx=14,
                  cursor="hand2").pack(side="right")

        self.append_msg(status_text, system=True)

    def append_msg(self, msg, system=False):
        def _append():
            self.text.config(state="normal")
            if system:
                self.text.insert("end", f"--- {msg} ---\n")
            else:
                self.text.insert("end", msg + "\n")
            self.text.see("end")
            self.text.config(state="disabled")
        self.root.after(0, _append)

    # ---------- ПОДКЛЮЧЕНИЕ ----------
    def connect(self):
        code = self.code_entry.get().strip()
        if len(code) < 4:
            messagebox.showerror("Ошибка",
                                 "Код должен быть минимум 4 символа.\n"
                                 "Лучше нажми «Сгенерировать новый код».")
            return

        self.username = self.name_entry.get().strip() or "User"
        self.room_code = code
        self.fernet = Fernet(derive_key(code))
        self.topic = derive_topic(code)

        # paho-mqtt 2.x требует callback_api_version, 1.x — нет
        try:
            self.client = mqtt.Client(
                callback_api_version=mqtt.CallbackAPIVersion.VERSION1,
                client_id=self.client_id,
                clean_session=True,
            )
        except (AttributeError, TypeError):
            self.client = mqtt.Client(client_id=self.client_id, clean_session=True)

        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        self.client.on_disconnect = self._on_disconnect

        try:
            self.client.connect(BROKER_HOST, BROKER_PORT, keepalive=30)
        except Exception as e:
            messagebox.showerror("Не удалось подключиться к брокеру",
                                 f"{e}\n\nПроверь интернет-соединение.")
            return

        self.client.loop_start()
        self.show_chat(f"Подключаемся к комнате «{code}»...")

    def disconnect_and_back(self):
        self._safe_disconnect()
        self.show_menu()

    def _safe_disconnect(self):
        self.connected = False
        if self.client:
            try:
                self._publish({"type": "leave", "from": self.username})
            except Exception:
                pass
            try:
                self.client.loop_stop()
                self.client.disconnect()
            except Exception:
                pass
            self.client = None

    # ---------- MQTT CALLBACKS ----------
    def _on_connect(self, client, userdata, flags, rc, *_):
        if rc == 0:
            client.subscribe(self.topic, qos=0)
            self.connected = True
            self.append_msg("Соединение установлено. Жди друга или пиши.",
                            system=True)
            try:
                self._publish({"type": "join", "from": self.username})
            except Exception:
                pass
        else:
            self.append_msg(f"Ошибка брокера, код {rc}", system=True)

    def _on_message(self, client, userdata, msg):
        try:
            data = self.fernet.decrypt(msg.payload)
        except (InvalidToken, Exception):
            return  # чужое или не наш ключ — молча пропускаем
        try:
            payload = json.loads(data.decode("utf-8"))
        except Exception:
            return

        if payload.get("client_id") == self.client_id:
            return  # своё эхо

        ptype = payload.get("type", "msg")
        sender = payload.get("from", "?")
        if ptype == "join":
            self.append_msg(f"{sender} зашёл в чат", system=True)
        elif ptype == "leave":
            self.append_msg(f"{sender} вышел", system=True)
        elif ptype == "msg":
            self.append_msg(f"{sender}: {payload.get('text', '')}")

    def _on_disconnect(self, client, userdata, rc, *_):
        if self.connected:
            self.append_msg("Соединение с брокером потеряно", system=True)
        self.connected = False

    # ---------- ОТПРАВКА ----------
    def _publish(self, payload_dict):
        payload_dict["client_id"] = self.client_id
        data = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")
        token = self.fernet.encrypt(data)
        self.client.publish(self.topic, token, qos=0)

    def send_msg(self):
        text = self.entry.get().strip()
        if not text:
            return
        if not self.connected:
            self.append_msg("Нет соединения", system=True)
            return
        try:
            self._publish({"type": "msg", "from": self.username, "text": text})
            self.append_msg(f"{self.username}: {text}")
            self.entry.delete(0, "end")
        except Exception as e:
            self.append_msg(f"Ошибка отправки: {e}", system=True)

    # ---------- ВЫХОД ----------
    def on_close(self):
        self._safe_disconnect()
        self.root.destroy()


if __name__ == "__main__":
    ChatApp()
