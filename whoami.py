"""
Prints every Telegram chat the bot can see, with its numeric id.

Run it once after you add the bot to the friends group and send any
message inside that group, so Telegram has an update to report.
"""

from __future__ import annotations

import os
import sys

from curl_cffi import requests as http


def main() -> int:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print("TELEGRAM_BOT_TOKEN is missing")
        return 2

    resp = http.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=25)
    if resp.status_code != 200:
        print(f"HTTP {resp.status_code}: {resp.text[:300]}")
        return 1

    data = resp.json()
    if not data.get("ok"):
        print(f"Telegram rejected the call: {data.get('description')}")
        return 1

    chats: dict[str, tuple[str, str]] = {}
    for update in data.get("result") or []:
        message = (
            update.get("message")
            or update.get("edited_message")
            or update.get("channel_post")
            or update.get("my_chat_member")
            or {}
        )
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        if chat_id is None:
            continue
        name = (
            chat.get("title")
            or chat.get("username")
            or chat.get("first_name")
            or "(no name)"
        )
        chats[str(chat_id)] = (str(name), str(chat.get("type") or ""))

    if not chats:
        print("No chats found.")
        print("Add the bot to the group, send one message inside the group,")
        print("then run this again.")
        return 0

    print(f"{'chat_id':>16}  {'type':<12}  name")
    print("-" * 60)
    for chat_id, (name, chat_type) in chats.items():
        print(f"{chat_id:>16}  {chat_type:<12}  {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
