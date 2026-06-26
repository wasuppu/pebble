import os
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
messages = []


async def handle_message(update: Update, context) -> None:
    user_msg = {"role": "user", "content": update.message.text}
    messages.append(user_msg)

    response = client.messages.create(
        model=MODEL,
        max_tokens=1024,
        thinking={"type": "disabled"},
        messages=messages,
    )

    assistant_msg = {
        "role": "assistant",
        "content": response.content[0].text,
    }
    messages.append(assistant_msg)

    await update.message.reply_text(response.content[0].text)


app = Application.builder().token(os.environ["TELEGRAM_BOT_TOKEN"]).build()
app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
app.run_polling()
