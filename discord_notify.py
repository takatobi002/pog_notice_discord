"""
Discord Webhook にメッセージを投稿する。
"""

import os

import requests
from dotenv import load_dotenv

load_dotenv()

WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")

# Discordの1メッセージの上限は2000文字
MAX_LEN = 2000


def split_message(content: str, limit: int = MAX_LEN) -> list[str]:
    """空行（レースの区切り）で分割し、上限を超えないように複数メッセージにまとめる"""
    chunks: list[str] = []
    current = ""
    for block in content.split("\n\n"):
        # 1ブロック単体が上限を超える場合は行単位で切る（通常は起きない）
        pieces = [block] if len(block) <= limit else [
            block[i:i + limit] for i in range(0, len(block), limit)
        ]
        for piece in pieces:
            candidate = f"{current}\n\n{piece}" if current else piece
            if len(candidate) <= limit:
                current = candidate
            else:
                chunks.append(current)
                current = piece
    if current:
        chunks.append(current)
    return chunks


def post(content: str) -> None:
    if not WEBHOOK_URL:
        raise RuntimeError("DISCORD_WEBHOOK_URL が設定されていません。.env を確認してください。")

    for chunk in split_message(content):
        resp = requests.post(
            WEBHOOK_URL,
            json={"content": chunk},
            timeout=10,
        )
        resp.raise_for_status()
