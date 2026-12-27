"""
OSTIN KOSMO — lead proxy (Yandex Cloud Function)
------------------------------------------------
Принимает заявку из формы записи / квиза на сайте и отправляет её
в два места:
  1) ЛС сообщества VK (messages.send, VK_TOKEN / VK_PEER)
  2) Telegram-бот → чат студии (sendMessage, TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)

Схема:
  Браузер (index.html)  →  POST <apigw>.apigw.yandexcloud.net/vk-lead
                        →  Function  →  api.vk.com/method/messages.send
                                    →  api.telegram.org/bot<token>/sendMessage

Почему через серверную функцию, а не напрямую из браузера:
  - api.vk.com не отдаёт CORS, токен нельзя светить в публичном HTML;
  - прямой вызов api.telegram.org из браузера в РФ работает нестабильно
    без VPN, а из Yandex Cloud функция достучается до обоих API;
  - *.yandexcloud.net доступен из РФ без VPN (в отличие от *.workers.dev).
"""
import html
import json
import os
import time
import urllib.parse
import urllib.request

VK_TOKEN = os.environ.get("VK_TOKEN", "")
VK_PEER = os.environ.get("VK_PEER", "11249666")  # владелец группы (@katespanjen)
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "-5284221305")  # группа «brows-call»

ALLOWED_ORIGINS = {"https://www.ostinkosmo.ru", "https://ostinkosmo.ru"}


def _cors(event):
    headers = event.get("headers") or {}
    origin = headers.get("Origin") or headers.get("origin") or ""
    allow_origin = origin if origin in ALLOWED_ORIGINS else "https://www.ostinkosmo.ru"
    return {
        "Access-Control-Allow-Origin": allow_origin,
        "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
        "Access-Control-Max-Age": "86400",
    }


def _resp(status, payload, cors):
    return {
        "statusCode": status,
        "headers": {**cors, "Content-Type": "application/json"},
        "body": json.dumps(payload),
        "isBase64Encoded": False,
    }


def _send_vk(message):
    """Отправляет сообщение в VK от имени сообщества."""
    data = urllib.parse.urlencode({
        "access_token": VK_TOKEN,
        "v": "5.199",
        "peer_id": VK_PEER,
        "random_id": str(int(time.time() * 1000)),
        "message": message,
        "dont_parse_links": "1",
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.vk.com/method/messages.send",
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        vk = json.loads(urllib.request.urlopen(req, timeout=5).read().decode("utf-8"))
    except Exception as e:
        return {"ok": False, "error": "vk_unreachable", "msg": str(e)}

    if vk.get("error"):
        e = vk["error"]
        return {"ok": False, "error": "vk_error", "code": e.get("error_code"), "msg": e.get("error_msg")}
    return {"ok": True, "vk_message_id": vk.get("response")}


def _send_telegram(message):
    """Отправляет сообщение в Telegram-группу студии через старого бота."""
    if not TELEGRAM_BOT_TOKEN:
        return {"ok": False, "error": "tg_not_configured"}
    lines = message.split("\n")
    safe = []
    for i, line in enumerate(lines):
        esc = html.escape(line, quote=False)
        safe.append("<b>" + esc + "</b>" if i == 0 else esc)
    data = urllib.parse.urlencode({
        "chat_id": TELEGRAM_CHAT_ID,
        "text": "\n".join(safe),
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.telegram.org/bot" + TELEGRAM_BOT_TOKEN + "/sendMessage",
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        resp = json.loads(urllib.request.urlopen(req, timeout=5).read().decode("utf-8"))
    except Exception as e:
        detail = ""
        if hasattr(e, "read"):
            try:
                detail = e.read().decode("utf-8", "ignore")[:300]
            except Exception:
                detail = ""
        return {"ok": False, "error": "tg_unreachable", "msg": str(e), "detail": detail}

    if not resp.get("ok"):
        return {"ok": False, "error": "tg_api", "msg": resp.get("description")}
    result = resp.get("result") or {}
    return {"ok": True, "tg_message_id": result.get("message_id")}


def handler(event, context):
    cors = _cors(event)
    method = (event.get("httpMethod") or "POST").upper()

    if method == "OPTIONS":  # CORS preflight от браузера
        return {"statusCode": 204, "headers": cors, "body": "", "isBase64Encoded": False}

    if method != "POST":
        return _resp(405, {"error": "Method not allowed"}, cors)

    # Тело запроса через API Gateway приходит как строка (или base64)
    raw = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        import base64
        raw = base64.b64decode(raw).decode("utf-8", "ignore")
    try:
        body = json.loads(raw)
    except Exception:
        return _resp(400, {"error": "Invalid JSON"}, cors)

    phone = body.get("phone")
    service = body.get("service")
    date = body.get("date")
    channel = body.get("channel")
    name = body.get("name")
    text = body.get("text")

    if not phone and not text:
        return _resp(400, {"error": "Phone or text required"}, cors)

    if text:
        message = text
    else:
        lines = [
            "⚡ Новая заявка с сайта!",
            "Канал: " + (channel or "VK"),
            "Услуга: " + (service or "—"),
        ]
        if date:
            lines.append("Дата: " + date)
        if name:
            lines.append("Имя: " + name)
        lines.append("Телефон: " + phone)
        message = "\n".join(lines)

    # Отправляем в оба канала: если один недоступен, заявка всё равно дойдёт.
    vk_res = _send_vk(message)
    tg_res = _send_telegram(message)

    ok = bool(vk_res.get("ok") or tg_res.get("ok"))
    payload = {"ok": ok, "vk": vk_res, "telegram": tg_res}
    if vk_res.get("vk_message_id") is not None:
        payload["vk_message_id"] = vk_res.get("vk_message_id")
    if not ok:
        return _resp(502, payload, cors)
    return _resp(200, payload, cors)
