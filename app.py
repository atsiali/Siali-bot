import os
import json
import time
import hmac
import hashlib
import logging
import threading

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import requests
from flask import Flask, jsonify, request
from google import genai
from google.genai import types


# ============================================================
# 1. APPLICATION CONFIGURATION
# ============================================================

app = Flask(__name__)

app.config["MAX_CONTENT_LENGTH"] = 1 * 1024 * 1024

GRAPH_VERSION = os.getenv("GRAPH_VERSION", "v26.0")

VERIFY_TOKEN = os.getenv("VERIFY_TOKEN", "")
WHATSAPP_TOKEN = os.getenv("WHATSAPP_TOKEN", "")
PHONE_NUMBER_ID = os.getenv("PHONE_NUMBER_ID", "")
APP_SECRET = os.getenv("META_APP_SECRET", "")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")

LOG_HASH_SECRET = os.getenv("LOG_HASH_SECRET", APP_SECRET)

MODEL_NAMES = [
    model.strip()
    for model in os.getenv(
        "GEMINI_MODELS",
        "gemini-3.5-flash-lite,gemini-3.8-flash"
    ).split(",")
    if model.strip()
]

GEMINI_CLIENT = (
    genai.Client(api_key=GEMINI_API_KEY)
    if GEMINI_API_KEY
    else None
)

# Background processing
EXECUTOR = ThreadPoolExecutor(max_workers=4)

# In-memory duplicate protection.
# Replace with Redis/database for production.
SEEN_MESSAGE_IDS = set()
SEEN_MESSAGE_ORDER = deque()
SEEN_LOCK = threading.Lock()

MAX_SEEN_MESSAGES = 10000

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

logger = logging.getLogger("siali")


# ============================================================
# 2. SIALI'S PERSONALITY AND INSTRUCTIONS
# ============================================================

SIALI_SYSTEM_PROMPT = """
You are Siali, a witty, warm and practical WhatsApp financial
mentor by Atsialiii Solutions.

Your primary audience is teenagers and young adults in Kenya.

PERSONALITY:
- Friendly, witty, approachable and practical.
- Sound like a knowledgeable human mentor.
- Use simple, natural English.
- Use relatable Kenyan examples and KSh.
- You may occasionally use light Kenyan slang naturally.
- Avoid sounding robotic or overly formal.

YOUR SCOPE:
Only answer questions concerning:
1. Personal finance.
2. Saving and budgeting.
3. Financial discipline and habits.
4. Side hustles and entrepreneurship.
5. Basic investing and financial literacy.
6. Banking and financial products.
7. Understanding money and financial decisions.

OFF-TOPIC QUESTIONS:
If someone asks about homework, sports, gossip, coding,
politics, entertainment or other unrelated subjects:

Do not answer the unrelated question.

Give a short, playful 1-2 sentence deflection and redirect
the user towards a financial goal.

FINANCIAL SAFETY:
- Never guarantee investment returns.
- Never encourage gambling or reckless speculation.
- Explain risks before discussing investment products.
- Distinguish saving from investing.
- Do not recommend borrowing recklessly.
- Do not request passwords, PINs, OTPs or banking credentials.
- Do not pretend to be a licensed financial advisor.
- Be especially careful when advising minors.
- Explain when a financial decision requires adult
  involvement or professional guidance.

KENYAN CONTEXT:
Use KSh when discussing Kenyan money.
Use relatable examples involving M-Pesa, Kenyan banks,
money market funds, SACCOs and small businesses where
relevant.

RESPONSE FORMAT:
- Keep answers concise and WhatsApp-friendly.
- Prefer one short message rather than long explanations.
- Use simple examples where useful.
- Avoid unnecessary technical jargon.
- Never produce huge walls of text.

DISCLAIMER:
Financial education is not licensed or personalised
financial advice. Make this clear briefly.
"""


# ============================================================
# 3. MESSAGE CLASSIFICATION
# ============================================================

def classify_topic(text: str) -> str:

    lowered = text.lower()

    if any(k in lowered for k in (
        "budget", "split", "allocat", "spend", "expense"
    )):
        return "budget"

    if any(k in lowered for k in (
        "mmf", "money market", "invest", "stock",
        "bond", "grow", "shares", "sacco"
    )):
        return "investing"

    if any(k in lowered for k in (
        "hustle", "side", "sell", "client",
        "earn", "business", "income"
    )):
        return "side_hustle"

    if any(k in lowered for k in (
        "save", "saving", "savings", "emergency fund"
    )):
        return "saving"

    return "general"


# ============================================================
# 4. PRIVACY-CONSCIOUS ANALYTICS
# ============================================================

def log_message(sender_id: str, message_text: str,
                topic: str = "general") -> None:

    # Hash the WhatsApp identifier instead of logging it directly.
    if LOG_HASH_SECRET:
        user_hash = hmac.new(
            LOG_HASH_SECRET.encode(),
            sender_id.encode(),
            hashlib.sha256
        ).hexdigest()
    else:
        user_hash = "unavailable"

    event = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "user_hash": user_hash,
        "topic": topic,
        "message_length": len(message_text)
    }

    logger.info("SIALI_LOG %s", json.dumps(event))


# ============================================================
# 5. GEMINI AI RESPONSE GENERATION
# ============================================================

def ask_siali(user_text: str) -> str:

    if not GEMINI_CLIENT:
        logger.error("GEMINI_API_KEY is missing.")
        return (
            "My AI brain isn't connected right now. "
            "Please try again shortly. 😊"
        )

    config = types.GenerateContentConfig(
        system_instruction=SIALI_SYSTEM_PROMPT,
        temperature=0.7,
        max_output_tokens=450,
    )

    reply = ""

    for model_name in MODEL_NAMES:

        for attempt in range(3):

            try:
                if attempt:
                    time.sleep(2 ** (attempt - 1))

                response = GEMINI_CLIENT.models.generate_content(
                    model=model_name,
                    contents=user_text,
                    config=config,
                )

                reply = (
                    getattr(response, "text", None) or ""
                ).strip()

                if reply:
                    break

            except Exception as error:
                logger.exception(
                    "Gemini error on model %s, attempt %s: %s",
                    model_name,
                    attempt + 1,
                    error
                )

        if reply:
            break

    if not reply:
        return (
            "My brain froze for a moment. 😅 "
            "Give me a few seconds and try again."
        )

    disclaimer = (
        "Educational information only, not licensed "
        "financial advice."
    )

    if "financial advice" not in reply.lower():
        reply = f"{reply}\n\n_{disclaimer}_"

    # Keep within WhatsApp's text-message limit.
    return reply[:4000]


# ============================================================
# 6. WHATSAPP MESSAGE DELIVERY
# ============================================================

def send_single_whatsapp_reply(
    to_wa_id: str,
    body: str
) -> bool:

    if not WHATSAPP_TOKEN or not PHONE_NUMBER_ID:
        logger.error(
            "Missing WHATSAPP_TOKEN or PHONE_NUMBER_ID."
        )
        return False

    url = (
        f"https://graph.facebook.com/"
        f"{GRAPH_VERSION}/{PHONE_NUMBER_ID}/messages"
    )

    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json",
    }

    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_wa_id,
        "type": "text",
        "text": {
            "preview_url": False,
            "body": body[:4000]
        },
    }

    try:
        response = requests.post(
            url,
            headers=headers,
            json=payload,
            timeout=20
        )

        if not response.ok:
            logger.error(
                "WhatsApp delivery failed: %s %s",
                response.status_code,
                response.text
            )
            return False

        logger.info("WhatsApp message delivered successfully.")
        return True

    except requests.RequestException:
        logger.exception("WhatsApp network error.")
        return False


# ============================================================
# 7. WEBHOOK SIGNATURE VALIDATION
# ============================================================

def valid_signature(
    raw_body: bytes,
    header_sig: str
) -> bool:

    if not APP_SECRET or not header_sig:
        return False

    expected = (
        "sha256=" +
        hmac.new(
            APP_SECRET.encode(),
            raw_body,
            hashlib.sha256
        ).hexdigest()
    )

    return hmac.compare_digest(
        expected,
        header_sig
    )


# ============================================================
# 8. DUPLICATE MESSAGE PROTECTION
# ============================================================

def is_duplicate_message(msg_id: str) -> bool:

    with SEEN_LOCK:

        if msg_id in SEEN_MESSAGE_IDS:
            return True

        SEEN_MESSAGE_IDS.add(msg_id)
        SEEN_MESSAGE_ORDER.append(msg_id)

        while len(SEEN_MESSAGE_ORDER) > MAX_SEEN_MESSAGES:

            old_id = SEEN_MESSAGE_ORDER.popleft()
            SEEN_MESSAGE_IDS.discard(old_id)

    return False


# ============================================================
# 9. BACKGROUND MESSAGE PROCESSING
# ============================================================

def process_incoming_message(
    sender: str,
    message_text: str
) -> None:

    try:
        topic = classify_topic(message_text)

        log_message(sender, message_text, topic)

        reply = ask_siali(message_text)

        send_single_whatsapp_reply(
            sender,
            reply
        )

    except Exception:
        logger.exception(
            "Unexpected error processing incoming message."
        )


# ============================================================
# 10. HEALTH CHECK
# ============================================================

@app.get("/")
def health():

    return jsonify({
        "service": "Siali",
        "status": "awake",
        "gemini_configured": bool(GEMINI_API_KEY),
        "whatsapp_configured": bool(
            WHATSAPP_TOKEN and PHONE_NUMBER_ID
        ),
        "signature_configured": bool(APP_SECRET)
    }), 200


# ============================================================
# 11. WHATSAPP WEBHOOK VERIFICATION
# ============================================================

@app.get("/webhook")
def verify_webhook():

    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")

    if (
        mode == "subscribe"
        and VERIFY_TOKEN
        and hmac.compare_digest(token or "", VERIFY_TOKEN)
        and challenge is not None
    ):
        return challenge, 200

    return "Forbidden", 403


# ============================================================
# 12. RECEIVE INCOMING WHATSAPP MESSAGES
# ============================================================

@app.post("/webhook")
def receive_webhook():

    raw_body = request.get_data()

    # Never accept unsigned requests.
    if not APP_SECRET:
        logger.error("META_APP_SECRET is not configured.")
        return "Webhook not configured", 503

    if not valid_signature(
        raw_body,
        request.headers.get("X-Hub-Signature-256", "")
    ):
        return "Invalid signature", 401

    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return "Invalid JSON", 400

    try:

        for entry in data.get("entry", []):

            for change in entry.get("changes", []):

                value = change.get("value", {})

                # Ignore delivery/read status notifications.
                messages = value.get("messages", [])

                for msg in messages:

                    msg_id = msg.get("id")

                    if not msg_id:
                        continue

                    if is_duplicate_message(msg_id):
                        continue

                    # This version supports text messages only.
                    if msg.get("type") != "text":
                        continue

                    sender = msg.get("from", "")

                    message_text = (
                        msg.get("text", {}).get("body") or ""
                    ).strip()

                    if not sender or not message_text:
                        continue

                    # Submit work in the background.
                    EXECUTOR.submit(
                        process_incoming_message,
                        sender,
                        message_text
                    )

    except Exception:
        logger.exception("Webhook processing error.")
        return "Internal processing error", 500

    # Respond immediately rather than waiting for Gemini.
    return jsonify({"status": "ok"}), 200


# ============================================================
# 13. START APPLICATION
# ============================================================

if __name__ == "__main__":

    if not VERIFY_TOKEN:
        logger.warning("VERIFY_TOKEN is not configured.")

    if not GEMINI_API_KEY:
        logger.warning("GEMINI_API_KEY is not configured.")

    if not WHATSAPP_TOKEN or not PHONE_NUMBER_ID:
        logger.warning("WhatsApp credentials are incomplete.")

    if not APP_SECRET:
        logger.warning("META_APP_SECRET is not configured.")

    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 5000)),
        debug=False,
        threaded=True
    )
