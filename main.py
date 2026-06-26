import os
import json
import anthropic
from telegram import Update
from telegram.ext import Application, MessageHandler, filters
from dotenv import load_dotenv

load_dotenv()
MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-v4-flash")
client = anthropic.Anthropic(
    api_key=os.environ["DEEPSEEK_API_KEY"],
    base_url="https://api.deepseek.com/anthropic",
)
SESSIONS_DIR = "./sessions"
SOUL_PATH = "./SOUL.md"
os.makedirs(SESSIONS_DIR, exist_ok=True)


def load_soul():
    with open(SOUL_PATH, "r", encoding="utf-8") as f:
        return f.read()


SOUL = load_soul()


def get_session_path(user_id):
    return os.path.join(SESSIONS_DIR, f"{user_id}.jsonl")


def load_session(user_id):
    """Load conversation history from disk."""
    path = get_session_path(user_id)
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def append_to_session(user_id, message):
    """Append a single message to the session file."""
    with open(get_session_path(user_id), "a", encoding="utf-8") as f:
        f.write(json.dumps(message, ensure_ascii=False) + "\n")


async def handle_message(update: Update, context) -> None:
    user_id = str(update.effective_user.id)

    # Load existing conversation
    messages = load_session(user_id)

    # Add new user message
    user_msg = {"role": "user", "content": update.message.text}
    messages.append(user_msg)
    append_to_session(user_id, user_msg)

    # Call the AI with full history
    response = client.messages.create(
        model=MODEL,
        max_tokens=4096,
        system=SOUL,
        thinking={"type": "disabled"},
        messages=messages,
    )

    assistant_msg = {
        "role": "assistant",
        "content": response.content[0].text,
    }
    append_to_session(user_id, assistant_msg)

    await update.message.reply_text(response.content[0].text)


app = Application.builder().token(os.environ["TELEGRAM_BOT_TOKEN"]).build()
app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
app.run_polling()
