"""Ollama の HTTP API を呼ぶ小さなクライアント.

環境変数
  OLLAMA_HOST       既定 http://localhost:11434
  REIKI_LLM_MODEL   既定 qwen3:4b-instruct（約2.5GB。CPU だけでも1回15秒程度）
  REIKI_NUM_CTX     既定 8192
  REIKI_CPU=1       GPU を使わず CPU だけで動かす
  REIKI_THINK=1     考えてから答えさせる（遅いが正確になることがある。考えた内容は表示しない）
"""

from __future__ import annotations

import json
import os
from typing import Iterator

import requests

OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
if not OLLAMA_HOST.startswith("http"):
    OLLAMA_HOST = "http://" + OLLAMA_HOST
MODEL = os.environ.get("REIKI_LLM_MODEL", "qwen3:4b-instruct")
NUM_CTX = int(os.environ.get("REIKI_NUM_CTX", "8192"))
CPU_ONLY = os.environ.get("REIKI_CPU") == "1"
THINK = os.environ.get("REIKI_THINK") == "1"


class OllamaError(RuntimeError):
    pass


def _body(model: str, messages: list[dict], stream: bool, temperature: float, num_ctx: int) -> dict:
    options = {"temperature": temperature, "num_ctx": num_ctx}
    if CPU_ONLY:
        options["num_gpu"] = 0
    return {
        "model": model,
        "messages": messages,
        "stream": stream,
        # think=True にすると、考えた内容は message.thinking に分けて返る（本文に混ざらない）
        "think": THINK,
        "options": options,
        "keep_alive": "30m",
    }


def _post(body: dict, stream: bool):
    try:
        r = requests.post(f"{OLLAMA_HOST}/api/chat", json=body, stream=stream, timeout=(5, 900))
    except requests.ConnectionError as e:
        raise OllamaError(f"Ollama に接続できません（{OLLAMA_HOST}）。`ollama serve` を起動してください。") from e
    if r.status_code == 404:
        raise OllamaError(f"モデル {body['model']} がありません。`ollama pull {body['model']}` を実行してください。")
    if r.status_code != 200:
        raise OllamaError(f"Ollama のエラー: HTTP {r.status_code} {r.text[:300]}")
    return r


def chat(messages: list[dict], *, model: str = MODEL, schema: dict | None = None,
         temperature: float = 0.1, num_ctx: int = NUM_CTX) -> str:
    """1回で返答を受け取る。schema（JSON Schema）を渡すと、その形の JSON で返させる."""
    body = _body(model, messages, False, temperature, num_ctx)
    if schema:
        body["format"] = schema
    return strip_think(_post(body, stream=False).json()["message"]["content"])


def strip_think(text: str) -> str:
    """考える版のモデルが本文に思考を出してしまった場合に取り除く."""
    if "</think>" in text:
        text = text.rsplit("</think>", 1)[1]
    return text.replace("<think>", "").strip()


def chat_stream(messages: list[dict], *, model: str = MODEL, temperature: float = 0.1,
                num_ctx: int = NUM_CTX) -> Iterator[str]:
    """返答を少しずつ受け取る（画面に流す用）."""
    r = _post(_body(model, messages, True, temperature, num_ctx), stream=True)
    for line in r.iter_lines():
        if not line:
            continue
        msg = json.loads(line)
        if "error" in msg:
            raise OllamaError(msg["error"])
        piece = msg.get("message", {}).get("content", "")
        if piece:
            yield piece
        if msg.get("done"):
            break
