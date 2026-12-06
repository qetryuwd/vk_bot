"""
VK Server Monitor Bot
- Flask webhook слушает команды от VK Callback API
- Фоновый поток каждые 5 минут проверяет память и шлёт алерты
"""

import os
import time
import random
import logging
import threading
from datetime import datetime

import psutil
import requests
from flask import Flask, request, abort

# ---------------------------------------------------------------------------
# Настройки — через переменные окружения (задаются в systemd unit)
# ---------------------------------------------------------------------------
VK_GROUP_TOKEN      = os.environ.get("VK_GROUP_TOKEN", "")
VK_CONFIRMATION     = os.environ.get("VK_CONFIRMATION", "")
VK_SECRET           = os.environ.get("VK_SECRET", "")
USER_ID             = os.environ.get("VK_USER_ID", "491397514")

MEMORY_THRESHOLD_PCT = float(os.environ.get("MEMORY_THRESHOLD_PCT", "15"))
MONITOR_INTERVAL     = int(os.environ.get("MONITOR_INTERVAL_SEC", "300"))
PORT                 = int(os.environ.get("BOT_PORT", "443"))

# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)

app = Flask(__name__)

# ---------------------------------------------------------------------------
# VK API
# ---------------------------------------------------------------------------

def vk_send(user_id: str, text: str) -> None:
    url = "https://api.vk.com/method/messages.send"
    params = {
        "access_token": VK_GROUP_TOKEN,
        "v": "5.131",
        "user_id": user_id,
        "message": text,
        "random_id": random.randint(1, 2**31),
    }
    try:
        r = requests.post(url, data=params, timeout=10)
        data = r.json()
        if "error" in data:
            log.error("VK API error: %s", data["error"])
    except Exception as e:
        log.error("Ошибка отправки VK: %s", e)

# ---------------------------------------------------------------------------
# Метрики
# ---------------------------------------------------------------------------

def get_memory_info() -> dict:
    m = psutil.virtual_memory()
    return {
        "total_gb":      m.total / 1024**3,
        "used_gb":       (m.total - m.available) / 1024**3,
        "available_gb":  m.available / 1024**3,
        "cached_gb":     m.cached / 1024**3,
        "available_pct": m.available / m.total * 100,
        "used_pct":      (m.total - m.available) / m.total * 100,
    }


def get_cpu_info() -> dict:
    freq = psutil.cpu_freq()
    return {
        "percent": psutil.cpu_percent(interval=1),
        "cores":   psutil.cpu_count(logical=False),
        "threads": psutil.cpu_count(logical=True),
        "freq_mhz": round(freq.current) if freq else None,
    }


def get_users_info() -> str:
    users = psutil.users()
    if not users:
        return "👤 Нет подключённых пользователей"
    lines = ["👥 Подключённые пользователи:"]
    for i, u in enumerate(users, 1):
        t = datetime.fromtimestamp(u.started).strftime("%H:%M:%S %d.%m")
        lines.append(f"  {i}. {u.name} (вошёл: {t})")
    return "\n".join(lines)

# ---------------------------------------------------------------------------
# Команды
# ---------------------------------------------------------------------------

def cmd_status() -> str:
    mem = get_memory_info()
    cpu = get_cpu_info()
    now = datetime.now().strftime("%H:%M:%S %d.%m.%Y")
    lines = [
        f"📊 Статус сервера — {now}",
        "",
        "🧠 Память:",
        f"  Использовано: {mem['used_gb']:.1f} / {mem['total_gb']:.1f} ГБ ({mem['used_pct']:.1f}%)",
        f"  Свободно:     {mem['available_gb']:.1f} ГБ ({mem['available_pct']:.1f}%)",
        f"  Кэш:          {mem['cached_gb']:.1f} ГБ",
        "",
        "⚙️  CPU:",
        f"  Загрузка: {cpu['percent']}%",
        f"  Ядра / потоки: {cpu['cores']} / {cpu['threads']}",
    ]
    if cpu["freq_mhz"]:
        lines.append(f"  Частота: {cpu['freq_mhz']} МГц")
    lines += ["", get_users_info()]
    return "\n".join(lines)


def cmd_help() -> str:
    return (
        "🤖 Доступные команды:\n"
        "\n"
        "/status — статистика сервера (RAM, CPU, пользователи)\n"
        "/help   — это сообщение"
    )


COMMANDS = {
    "/status": cmd_status,
    "/help":   cmd_help,
}

# ---------------------------------------------------------------------------
# Обработка входящего сообщения
# ---------------------------------------------------------------------------

def handle_message(user_id: str, text: str) -> None:
    cmd = text.strip().lower().split()[0] if text.strip() else ""
    handler = COMMANDS.get(cmd)
    if handler:
        reply = handler()
    else:
        reply = (
            f"❓ Неизвестная команда: «{text.strip()[:50]}»\n"
            "Напишите /help для списка команд."
        )
    vk_send(user_id, reply)

# ---------------------------------------------------------------------------
# Flask — VK Callback API
# ---------------------------------------------------------------------------

@app.post("/vk/callback")
def vk_callback():
    data = request.get_json(silent=True)
    if not data:
        abort(400)

    if VK_SECRET and data.get("secret") != VK_SECRET:
        abort(403)

    event = data.get("type")

    if event == "confirmation":
        return VK_CONFIRMATION, 200, {"Content-Type": "text/plain"}

    if event == "message_new":
        msg     = data.get("object", {}).get("message", {})
        user_id = str(msg.get("from_id", ""))
        text    = msg.get("text", "")
        if user_id and text:
            threading.Thread(
                target=handle_message,
                args=(user_id, text),
                daemon=True,
            ).start()

    return "ok", 200


@app.get("/healthz")
def healthz():
    return {"status": "ok", "ts": datetime.utcnow().isoformat()}

# ---------------------------------------------------------------------------
# Фоновый мониторинг памяти
# ---------------------------------------------------------------------------

def monitoring_loop() -> None:
    log.info("Мониторинг памяти запущен (интервал %s с, порог %s%%)",
             MONITOR_INTERVAL, MEMORY_THRESHOLD_PCT)
    while True:
        try:
            mem = get_memory_info()
            if mem["available_pct"] < MEMORY_THRESHOLD_PCT:
                now = datetime.now().strftime("%H:%M:%S")
                alert = (
                    f"⚠️ МАЛО ПАМЯТИ — {now}\n"
                    f"Свободно: {mem['available_gb']:.1f} ГБ ({mem['available_pct']:.1f}%)\n"
                    f"Кэш: {mem['cached_gb']:.1f} ГБ\n"
                    f"Всего: {mem['total_gb']:.1f} ГБ"
                )
                log.warning("Алерт памяти → %s", USER_ID)
                vk_send(USER_ID, alert)
        except Exception as e:
            log.error("Ошибка мониторинга: %s", e)
        time.sleep(MONITOR_INTERVAL)

# ---------------------------------------------------------------------------

if __name__ == "__main__":
    threading.Thread(target=monitoring_loop, daemon=True).start()
    log.info("Запуск на порту %s", PORT)
    app.run(host="0.0.0.0", port=PORT)