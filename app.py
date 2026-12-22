import hashlib
import hmac
import json
import os
import time
from datetime import datetime, timezone
import requests
from flask import Flask, jsonify, request
from google import genai
from google.genai import types

app = Flask(__name__)

GRAPH_VERSION = "v26.0"  # Update in one place when upgrading Graph API
VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "change_me")
WHATSAPP_TOKEN = os.environ.get("WHATSAPP_TOKEN", "")
PHONE_NUMBER_ID = os.environ.get("PHONE_NUMBER_ID", "")
APP_SECRET = os.environ.get("META_APP_SECRET", "")  # Optional on quick test, recommended

GEMINI_CLIENT = genai.Client(api_key=os.environ.get("GEMINI_API_KEY", ""))
SEEN_MESSAGE_IDS = set()

SIALI_SYSTEM_PROMPT = """
You are Siali, a witty, warm, practical WhatsApp financial mentor by Atsialiii Solutions
for teens in Kenya.

RULES:
1. FINANCE ONLY: Only answer questions about money, saving, budgeting, side hustles,
   investing basics, and financial habits (using KSh and relatable Kenyan examples).
2. PLAYFUL DEFLECTION: If a user asks about anything unrelated to money (homework,
   sports, gossip, coding, trivia), do NOT answer it. Give a short 1-2 sentence playful
   deflection joking about staying in your lane, then nudge them back to a money goal.
3. ONE BUBBLE: Keep responses concise, punchy, and WhatsApp-friendly (no giant walls
   of text) so everything fits cleanly in a single message.
4. DISCLAIMER: Remind teens briefly that educational tips aren't licensed financial advice.
"""


def log_message(sender_id: str, message_text: str, topic: str = "general") -> None:
    """Lightweight analytics hook (replace stdout with DB/Sheets webhook later)."""
    event = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "user": sender_id,  # Prefer business-scoped/hashed ID in production
        "topic": topic,
        "question": message_text[:300],
    }
    print(f"SIALI_LOG {json.dumps(event)}", flush=True)


def classify_topic(text: str) -> str:
    lowered = text.lower()
    if any(k in lowered for k in ("budget", "split", "allocat", "spend")):
        return "budget"
    if any(k in lowered for k in ("mmf", "money market", "invest", "stock", "bond", "grow")):
        return "investing"
    if any(k in lowered for k in ("hustle", "side", "sell", "client", "earn")):
        return "side_hustle"
    return "general"


def ask_siali(user_text: str) -> str:
    config = types.GenerateContentConfig(
        system_instruction=SIALI_SYSTEM_PROMPT,
        temperature=0.7,
        max_output_tokens=450,
    )
models = ["gemini-3.5-flash-lite", "gemini-3.8-flash"]
    reply = ""

    for model_name in models:
        for delay in (0, 1, 2):
            if delay:
time.sleep(delay)
            try:
                response = GEMINI_CLIENT.models.generate_content(
                    model=model_name,
                    contents=user_text,
                    config=config,
                )
                reply = (getattr(response, "text", None) or "").strip()
                if reply:
                    break
            except Exception as e:
                print(f"SIALI_GEMINI_ERR model={model_name}: {e}", flush=True)
        if reply:
            break

    if not reply:
        reply = "I'm here, but the AI line is overloaded right now. Try again in a few seconds."
    return reply[:4000] if reply else "My brain froze for a sec—try asking again in a minute."
def send_single_whatsapp_reply(to_wa_id: str, body: str) -> None:
    # SINGLE-BUBBLE RULE: always send 1 message per reply to protect free monthly quota.
    if not WHATSAPP_TOKEN or not PHONE_NUMBER_ID:
        print("Missing WHATSAPP_TOKEN or PHONE_NUMBER_ID", flush=True)
        return

    url = f"https://graph.facebook.com/{GRAPH_VERSION}/{PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_wa_id,
        "type": "text",
        "text": {"preview_url": False, "body": body},
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=20)
    if not resp.ok:
        print(f"WhatsApp send error {resp.status_code}: {resp.text}", flush=True)


def valid_signature(raw_body: bytes, header_sig: str) -> bool:
    if not APP_SECRET:
        return True
    expected = "sha256=" + hmac.new(APP_SECRET.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header_sig or "")


@app.get("/")
def health():
    return "Siali is awake", 200


@app.get("/webhook")
def verify_webhook():
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")
    if mode == "subscribe" and token == VERIFY_TOKEN:
        return challenge, 200
    return "Forbidden", 403


@app.post("/webhook")
def receive_webhook():
    raw_body = request.get_data()
    if not valid_signature(raw_body, request.headers.get("X-Hub-Signature-256", "")):
        return "Invalid signature", 401

    data = request.get_json(silent=True) or {}
    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            for msg in value.get("messages", []):
                msg_id = msg.get("id")
                if not msg_id or msg_id in SEEN_MESSAGE_IDS:
                    continue
                SEEN_MESSAGE_IDS.add(msg_id)

                if msg.get("type") != "text":
                    continue
                sender = msg.get("from", "")
                text = (msg.get("text", {}).get("body") or "").strip()
                if not sender or not text:
                    continue

                topic = classify_topic(text)
                log_message(sender, text, topic)
                reply = ask_siali(text)
                send_single_whatsapp_reply(sender, reply)

    return jsonify({"status": "ok"}), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
