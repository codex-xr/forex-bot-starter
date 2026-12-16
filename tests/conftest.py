import os

# Provide an isolated test admin ID when running pytest in environments without .env
os.environ.setdefault("TELEGRAM_CHAT_ID", "999000111")
