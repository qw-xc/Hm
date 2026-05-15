"""
MiniChat - анонимный голосовой и текстовый P2P-чат.

Никаких IP, никаких аккаунтов, никакой истории.
Сообщения и аудио шифруются E2E ключом, выведенным из общего кода комнаты.
Брокер видит только зашифрованный шум.
"""
import base64
import hashlib
import json
import queue
import secrets
import threading
import tkinter as tk
import uuid
from tkinter import messagebox, scrolledtext, ttk

import paho.mqtt.client as mqtt
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

# --- голос опционален: если sounddevice/numpy не стоят, текст всё равно работает ---
try:
    import numpy as np
    import sounddevice as sd
    VOICE_OK = True
    VOICE_ERR = ""
except Exception as _e:
    VOICE_OK = False
    VOICE_ERR = str(_e)


# ---------- НАСТРОЙКИ ----------
BROKER_HOST = "broker.hivemq.com"
BROKER_PORT = 1883
SALT = b"minichat-v1-salt"
ITERATIONS = 200_000

VOICE_SR = 16000          # частота дискретизации
VOICE_BLOCK = 960         # размер блока (60 мс)
VOICE_MAX_QUEUE = 30      # макс. буфер на воспроизведение


# ---------- КРИПТО ----------
def derive_key(code: str) -> bytes:
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32,
                     salt=SALT, iterations=ITERATIONS)
    return base64.urlsafe_b64encode(kdf.derive(code.encode("utf-8")))


def derive_topic(code: str) -> str:
    h = hashlib.sha256(("topic|" + code).encode("utf-8")).hexdigest()[:24]
    return f"minichat/v1/{h}"


def generate_code() -> str:
    return "-".join(secrets.token_hex(2) for _ in range(3))


# ---------- ГОЛОС ----------
class VoiceManager:
    """Захват микрофона + воспроизведение полученного аудио."""

    def __init__(self, app):
        self.app = app
        self.input_device = None     # None = устройство по умолчанию
        self.output_device = None
        self.mic_volume = 1.0
        self.speaker_volume = 1.0
        self.transmitting = False    # True = микрофон включён

        self._in_stream = None
        self._out_stream = None
        self._play_queue = queue.Queue(maxsize=VOICE_MAX_QUEUE)
        self._play_thread = None
        self._play_running = False

    # --- список устройств ---
    @staticmethod
    def list_devices():
        if not VOICE_OK:
            return [], []
        try:
            devs = sd.query_devices()
        except Exception:
            return [], []
        inputs, outputs = [], []
        for i, d in enumerate(devs):
            try:
                name = d.get("name", f"device {i}")
                if d.get("max_input_channels", 0) > 0:
                    inputs.append((i, name))
                if d.get("max_output_channels", 0) > 0:
                    outputs.append((i, name))
            except Exception:
                continue
        return inputs, outputs

    # --- захват микрофона ---
    def start_capture(self):
        if not VOICE_OK or self._in_stream is not None:
            return
        try:
            def callback(indata, frames, time_info, status):
                # Берём сырой моно и применяем громкость
                data = indata[:, 0].astype(np.float32) * self.mic_volume
                data = np.clip(data, -32768, 32767).astype(np.int16)
                pcm_bytes = data.tobytes()

                # Режим теста: пишем в буфер эха (без отправки в сеть)
                if self.app.mic_test_active:
                    try:
                        self.app._mic_test_buffer.put_nowait(pcm_bytes)
                    except queue.Full:
                        pass
                    return

                # Обычный режим: передаём собеседнику только если включён мик
                if self.transmitting:
                    self.app.publish_voice(pcm_bytes)

            self._in_stream = sd.InputStream(
                samplerate=VOICE_SR, channels=1, dtype="int16",
                blocksize=VOICE_BLOCK, device=self.input_device,
                callback=callback,
            )
            self._in_stream.start()
        except Exception as e:
            self.app.log_system(f"Микрофон не запустился: {e}")
            self._in_stream = None

    def stop_capture(self):
        s, self._in_stream = self._in_stream, None
        if s:
            try:
                s.stop()
                s.close()
            except Exception:
                pass

    # --- воспроизведение ---
    def start_playback(self):
        if not VOICE_OK or self._out_stream is not None:
            return
        try:
            self._out_stream = sd.RawOutputStream(
                samplerate=VOICE_SR, channels=1, dtype="int16",
                blocksize=VOICE_BLOCK, device=self.output_device,
            )
            self._out_stream.start()
            self._play_running = True
            self._play_thread = threading.Thread(target=self._play_loop, daemon=True)
            self._play_thread.start()
        except Exception as e:
            self.app.log_system(f"Динамики не запустились: {e}")
            self._out_stream = None

    def stop_playback(self):
        self._play_running = False
        s, self._out_stream = self._out_stream, None
        if s:
            try:
                s.stop()
                s.close()
            except Exception:
                pass

    def _play_loop(self):
        while self._play_running:
            try:
                data = self._play_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if not self._out_stream:
                continue
            try:
                arr = np.frombuffer(data, dtype=np.int16).astype(np.float32)
                arr = np.clip(arr * self.speaker_volume, -32768, 32767).astype(np.int16)
                self._out_stream.write(arr.tobytes())
            except Exception:
                break

    def push_audio(self, data: bytes):
        if not self._out_stream:
            return
        if self._play_queue.full():
            try:
                self._play_queue.get_nowait()
            except queue.Empty:
                pass
        try:
            self._play_queue.put_nowait(data)
        except queue.Full:
            pass

    # --- применение настроек ---
    def apply_devices(self, in_idx, out_idx):
        # перезапуск стримов с новыми устройствами
        was_transmitting = self.transmitting
        self.transmitting = False
        self.stop_capture()
        self.stop_playback()
        self.input_device = in_idx
        self.output_device = out_idx
        self.start_playback()
        self.start_capture()
        self.transmitting = was_transmitting


# ---------- ПРИЛОЖЕНИЕ ----------
class ChatApp:
    def __init__(self):
        self.client_id = uuid.uuid4().hex
        self.username = "User"
        self.room_code = ""
        self.fernet = None
        self.text_topic = ""
        self.voice_topic = ""
        self.client = None
        self.connected = False

        self.voice = VoiceManager(self)
        self.peer_speaking_until = 0  # для индикатора
        self.mic_test_active = False  # режим самотеста микрофона
        self._mic_test_buffer = queue.Queue(maxsize=20)
        self._mic_test_thread = None

        self.root = tk.Tk()
        self.root.title("MiniChat")
        self.root.geometry("560x520")
        self.root.configure(bg="#2b2d31")

        self.show_menu()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.mainloop()

    # ---------- утилиты UI ----------
    def _clear(self):
        for w in self.root.winfo_children():
            w.destroy()

    def log_system(self, msg):
        if hasattr(self, "text") and self.text.winfo_exists():
            self.append_msg(msg, system=True)

    def append_msg(self, msg, system=False):
        def _do():
            self.text.config(state="normal")
            if system:
                self.text.insert("end", f"--- {msg} ---\n")
            else:
                self.text.insert("end", msg + "\n")
            self.text.see("end")
            self.text.config(state="disabled")
        self.root.after(0, _do)

    # ---------- ГЛАВНОЕ МЕНЮ ----------
    def show_menu(self):
        self._clear()
        bg = "#2b2d31"
        fg = "#ffffff"
        frame = tk.Frame(self.root, bg=bg)
        frame.pack(expand=True, fill="both")

        tk.Label(frame, text="MiniChat", font=("Segoe UI", 28, "bold"),
                 bg=bg, fg=fg).pack(pady=(30, 4))
        tk.Label(frame, text="Анонимный голосовой и текстовый чат",
                 font=("Segoe UI", 10), bg=bg, fg="#b5bac1").pack(pady=(0, 14))

        if not VOICE_OK:
            tk.Label(frame,
                     text=("Голос недоступен (нет sounddevice/numpy).\n"
                           "Текст всё равно работает.\n"
                           "Чтобы починить: pip install sounddevice numpy"),
                     bg=bg, fg="#fbbf24", justify="center",
                     font=("Segoe UI", 9)).pack(pady=(0, 10))

        tk.Label(frame, text="Твоё имя:", bg=bg, fg=fg).pack()
        self.name_entry = tk.Entry(frame, font=("Segoe UI", 12),
                                   justify="center", width=24)
        self.name_entry.insert(0, "User")
        self.name_entry.pack(pady=(2, 14))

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

        tk.Label(frame,
                 text="Введите ОДИНАКОВЫЙ код у обоих —\nи попадёте в одну комнату.",
                 font=("Segoe UI", 9), bg=bg, fg="#80848e",
                 justify="center").pack(pady=(14, 0))

    def gen_code(self):
        self.code_entry.delete(0, "end")
        self.code_entry.insert(0, generate_code())

    # ---------- ОКНО ЧАТА ----------
    def show_chat(self, status_text):
        self._clear()
        self.root.title(f"MiniChat — {self.room_code}")
        bg = "#313338"

        # верхняя плашка
        top = tk.Frame(self.root, bg="#1e1f22")
        top.pack(fill="x")
        self.room_label = tk.Label(top, text=f"Комната: {self.room_code}",
                                   bg="#1e1f22", fg="#b5bac1",
                                   font=("Consolas", 10), padx=10, pady=6)
        self.room_label.pack(side="left")

        self.speaking_label = tk.Label(top, text="", bg="#1e1f22", fg="#23a55a",
                                       font=("Segoe UI", 9, "bold"))
        self.speaking_label.pack(side="left", padx=8)

        tk.Button(top, text="Покинуть", command=self.disconnect_and_back,
                  bg="#1e1f22", fg="#f23f42", relief="flat",
                  font=("Segoe UI", 9), cursor="hand2").pack(side="right", padx=8)
        tk.Button(top, text="Настройки", command=self.show_settings,
                  bg="#1e1f22", fg="#b5bac1", relief="flat",
                  font=("Segoe UI", 9), cursor="hand2").pack(side="right")

        # окно сообщений
        self.text = scrolledtext.ScrolledText(
            self.root, state="disabled", wrap="word",
            bg=bg, fg="#dbdee1", font=("Segoe UI", 11),
            insertbackground="white", relief="flat",
        )
        self.text.pack(fill="both", expand=True, padx=8, pady=8)

        # панель управления голосом
        voice_bar = tk.Frame(self.root, bg="#2b2d31")
        voice_bar.pack(fill="x", padx=8, pady=(0, 4))

        self.mic_btn = tk.Button(voice_bar, text="🎤 Включить микрофон",
                                 command=self.toggle_mic,
                                 bg="#404249", fg="white", relief="flat",
                                 font=("Segoe UI", 10, "bold"),
                                 cursor="hand2", padx=12, pady=6)
        self.mic_btn.pack(side="left")

        if not VOICE_OK:
            self.mic_btn.config(state="disabled",
                                text="🎤 Голос недоступен")

        # ввод текста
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
        self._tick_speaking()

    def _tick_speaking(self):
        # обновляет индикатор "собеседник говорит"
        import time
        if not hasattr(self, "speaking_label") or not self.speaking_label.winfo_exists():
            return
        if time.time() < self.peer_speaking_until:
            self.speaking_label.config(text="🔊 говорит...")
        else:
            self.speaking_label.config(text="")
        self.root.after(200, self._tick_speaking)

    def toggle_mic(self):
        if not VOICE_OK:
            return
        self.voice.transmitting = not self.voice.transmitting
        if self.voice.transmitting:
            self.mic_btn.config(text="🔴 Передача... (нажми чтобы выключить)",
                                bg="#5865f2")
        else:
            self.mic_btn.config(text="🎤 Включить микрофон", bg="#404249")

    # ---------- ОКНО НАСТРОЕК ----------
    def show_settings(self):
        win = tk.Toplevel(self.root)
        win.title("Настройки голоса")
        win.geometry("440x360")
        win.configure(bg="#2b2d31")
        win.transient(self.root)

        bg = "#2b2d31"
        fg = "white"

        if not VOICE_OK:
            tk.Label(win, text=f"Голос недоступен:\n{VOICE_ERR}",
                     bg=bg, fg="#fbbf24", justify="center",
                     font=("Segoe UI", 10), pady=20).pack(expand=True)
            return

        inputs, outputs = VoiceManager.list_devices()

        # микрофон
        tk.Label(win, text="Микрофон:", bg=bg, fg=fg,
                 font=("Segoe UI", 10, "bold")).pack(pady=(14, 2), anchor="w", padx=14)
        in_var = tk.StringVar()
        in_names = [f"[{i}] {n}" for i, n in inputs] or ["(нет устройств)"]
        cur_in = next((f"[{i}] {n}" for i, n in inputs if i == self.voice.input_device),
                      in_names[0])
        in_var.set(cur_in)
        in_combo = ttk.Combobox(win, textvariable=in_var, values=in_names,
                                state="readonly", width=50)
        in_combo.pack(padx=14, fill="x")

        # наушники
        tk.Label(win, text="Наушники / Динамики:", bg=bg, fg=fg,
                 font=("Segoe UI", 10, "bold")).pack(pady=(14, 2), anchor="w", padx=14)
        out_var = tk.StringVar()
        out_names = [f"[{i}] {n}" for i, n in outputs] or ["(нет устройств)"]
        cur_out = next((f"[{i}] {n}" for i, n in outputs if i == self.voice.output_device),
                       out_names[0])
        out_var.set(cur_out)
        out_combo = ttk.Combobox(win, textvariable=out_var, values=out_names,
                                 state="readonly", width=50)
        out_combo.pack(padx=14, fill="x")

        # громкость микрофона
        tk.Label(win, text="Громкость микрофона:", bg=bg, fg=fg,
                 font=("Segoe UI", 10, "bold")).pack(pady=(14, 2), anchor="w", padx=14)
        mic_scale = tk.Scale(win, from_=0, to=200, orient="horizontal",
                             bg=bg, fg=fg, troughcolor="#1e1f22",
                             highlightthickness=0,
                             command=lambda v: self._set_mic_vol(v))
        mic_scale.set(int(self.voice.mic_volume * 100))
        mic_scale.pack(padx=14, fill="x")

        # громкость динамиков
        tk.Label(win, text="Громкость собеседника:", bg=bg, fg=fg,
                 font=("Segoe UI", 10, "bold")).pack(pady=(8, 2), anchor="w", padx=14)
        out_scale = tk.Scale(win, from_=0, to=200, orient="horizontal",
                             bg=bg, fg=fg, troughcolor="#1e1f22",
                             highlightthickness=0,
                             command=lambda v: self._set_spk_vol(v))
        out_scale.set(int(self.voice.speaker_volume * 100))
        out_scale.pack(padx=14, fill="x")

        # кнопка применить
        def apply_devices():
            def parse_idx(label):
                try:
                    return int(label.split("]")[0].lstrip("["))
                except Exception:
                    return None
            in_idx = parse_idx(in_var.get()) if inputs else None
            out_idx = parse_idx(out_var.get()) if outputs else None
            self.voice.apply_devices(in_idx, out_idx)
            self.log_system("Аудиоустройства обновлены")
            win.destroy()

        btns = tk.Frame(win, bg=bg)
        btns.pack(pady=14)

        tk.Button(btns, text="Применить устройства",
                  command=apply_devices,
                  bg="#5865f2", fg="white", relief="flat",
                  font=("Segoe UI", 10, "bold"), padx=12, pady=6,
                  cursor="hand2").pack(side="left", padx=4)

        # тест микрофона
        test_btn = tk.Button(btns, text="🎤 Тест микрофона",
                             bg="#404249", fg="white", relief="flat",
                             font=("Segoe UI", 10, "bold"), padx=12, pady=6,
                             cursor="hand2")
        test_btn.config(command=lambda: self.toggle_mic_test(test_btn))
        test_btn.pack(side="left", padx=4)

        tk.Label(win,
                 text="⚠ Тест микрофона: твой голос вернётся тебе в наушники\n"
                      "с задержкой 0.5 сек. Используй ТОЛЬКО в наушниках!",
                 bg=bg, fg="#80848e", font=("Segoe UI", 8),
                 justify="center").pack(pady=(0, 8))

        # выключить тест при закрытии окна настроек
        def on_close_settings():
            self.mic_test_active = False
            win.destroy()
        win.protocol("WM_DELETE_WINDOW", on_close_settings)

    def _set_mic_vol(self, v):
        try:
            self.voice.mic_volume = float(v) / 100.0
        except ValueError:
            pass

    def _set_spk_vol(self, v):
        try:
            self.voice.speaker_volume = float(v) / 100.0
        except ValueError:
            pass

    # ---------- ТЕСТ МИКРОФОНА (echo loopback) ----------
    def toggle_mic_test(self, btn):
        """Включает/выключает режим, в котором микрофон шлёт звук обратно
        в наушники с небольшой задержкой. Полезно для проверки."""
        if not VOICE_OK:
            return

        if self.mic_test_active:
            # выключаем
            self.mic_test_active = False
            btn.config(text="🎤 Тест микрофона",
                       bg="#404249", fg="white")
            return

        # включаем
        self.mic_test_active = True
        btn.config(text="🛑 Остановить тест", bg="#5865f2", fg="white")

        # очищаем буфер
        while not self._mic_test_buffer.empty():
            try:
                self._mic_test_buffer.get_nowait()
            except queue.Empty:
                break

        def worker():
            import time
            time.sleep(0.5)  # задержка ~0.5 сек, чтобы услышать эхо
            while self.mic_test_active:
                try:
                    chunk = self._mic_test_buffer.get(timeout=0.2)
                except queue.Empty:
                    continue
                self.voice.push_audio(chunk)

        self._mic_test_thread = threading.Thread(target=worker, daemon=True)
        self._mic_test_thread.start()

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
        base = derive_topic(code)
        self.text_topic = base + "/text"
        self.voice_topic = base + "/voice"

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

        if VOICE_OK:
            # сразу запускаем воспроизведение, мик включаем по кнопке
            self.voice.start_playback()
            self.voice.start_capture()

    def disconnect_and_back(self):
        self._safe_disconnect()
        self.show_menu()

    def _safe_disconnect(self):
        self.connected = False
        self.voice.transmitting = False
        self.voice.stop_capture()
        self.voice.stop_playback()
        if self.client:
            try:
                self._publish_text({"type": "leave", "from": self.username})
            except Exception:
                pass
            try:
                self.client.loop_stop()
                self.client.disconnect()
            except Exception:
                pass
            self.client = None

    # ---------- MQTT КОЛЛБЭКИ ----------
    def _on_connect(self, client, userdata, flags, rc, *_):
        if rc == 0:
            client.subscribe(self.text_topic, qos=0)
            client.subscribe(self.voice_topic, qos=0)
            self.connected = True
            self.append_msg("Соединение установлено. Жди друга или пиши.",
                            system=True)
            try:
                self._publish_text({"type": "join", "from": self.username})
            except Exception:
                pass
        else:
            self.append_msg(f"Ошибка брокера, код {rc}", system=True)

    def _on_disconnect(self, client, userdata, rc, *_):
        if self.connected:
            self.append_msg("Соединение с брокером потеряно", system=True)
        self.connected = False

    def _on_message(self, client, userdata, msg):
        topic = msg.topic
        try:
            data = self.fernet.decrypt(msg.payload)
        except (InvalidToken, Exception):
            return  # чужое или не наш ключ

        if topic == self.text_topic:
            self._handle_text(data)
        elif topic == self.voice_topic:
            self._handle_voice(data)

    # ---------- ТЕКСТ ----------
    def _handle_text(self, raw: bytes):
        try:
            payload = json.loads(raw.decode("utf-8"))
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

    def _publish_text(self, payload_dict):
        if not self.client:
            return
        payload_dict["client_id"] = self.client_id
        data = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")
        token = self.fernet.encrypt(data)
        self.client.publish(self.text_topic, token, qos=0)

    def send_msg(self):
        text = self.entry.get().strip()
        if not text:
            return
        if not self.connected:
            self.append_msg("Нет соединения", system=True)
            return
        try:
            self._publish_text({"type": "msg", "from": self.username, "text": text})
            self.append_msg(f"{self.username}: {text}")
            self.entry.delete(0, "end")
        except Exception as e:
            self.append_msg(f"Ошибка отправки: {e}", system=True)

    # ---------- ГОЛОС ----------
    def _handle_voice(self, raw: bytes):
        # формат: 16 байт client_id + raw int16 PCM
        if len(raw) <= 16:
            return
        sender_id = raw[:16].hex()
        if sender_id == self.client_id[:32]:
            return  # своё эхо
        pcm = raw[16:]
        import time
        self.peer_speaking_until = time.time() + 0.4
        self.voice.push_audio(pcm)

    def publish_voice(self, pcm_bytes: bytes):
        if not self.client or not self.connected or not self.fernet:
            return
        # короткий идентификатор отправителя в начале
        prefix = bytes.fromhex(self.client_id[:32])  # 16 байт
        try:
            token = self.fernet.encrypt(prefix + pcm_bytes)
            self.client.publish(self.voice_topic, token, qos=0)
        except Exception:
            pass

    # ---------- ВЫХОД ----------
    def on_close(self):
        self._safe_disconnect()
        self.root.destroy()


if __name__ == "__main__":
    ChatApp()
