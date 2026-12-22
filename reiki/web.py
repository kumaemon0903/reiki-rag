"""ウェブ画面のサーバー.

  python -m reiki.web                 # http://127.0.0.1:8000
  python -m reiki.web --port 8080
  python -m reiki.web --host 0.0.0.0  # 同じネットワークの別の端末から使う場合
"""

from __future__ import annotations

import argparse
import json
import threading
from pathlib import Path

import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import llm
from .answer import DISCLAIMER, answer_events
from .search import Searcher

STATIC = Path(__file__).resolve().parent / "static"

app = FastAPI(title="和歌山県例規集 質問")
app.mount("/static", StaticFiles(directory=STATIC), name="static")

_searcher: Searcher | None = None
_lock = threading.Lock()  # 1台の PC で動かす前提なので、回答は1件ずつ作る


def searcher() -> Searcher:
    global _searcher
    if _searcher is None:
        _searcher = Searcher()
    return _searcher


class Ask(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    rewrite: bool = True


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/status")
def status():
    s = searcher()
    n_ord, as_of = s.db.execute("SELECT count(*), max(as_of) FROM ordinances").fetchone()
    n_chunks = s.db.execute("SELECT count(*) FROM chunks").fetchone()[0]
    try:
        tags = requests.get(f"{llm.OLLAMA_HOST}/api/tags", timeout=2).json()
        models = [m["name"] for m in tags.get("models", [])]
        ollama = {"ok": True, "models": models, "has_model": llm.MODEL in models}
    except requests.RequestException:
        ollama = {"ok": False, "models": [], "has_model": False}
    return {"ordinances": n_ord, "chunks": n_chunks, "as_of": as_of, "model": llm.MODEL,
            "ollama": ollama, "disclaimer": DISCLAIMER}


@app.post("/api/ask")
def ask(req: Ask):
    question = req.question.strip()
    if not question:
        raise HTTPException(400, "質問を入力してください")

    def stream():
        # Server-Sent Events: 1行ずつ "data: {...}\n\n"
        with _lock:
            try:
                for ev in answer_events(question, searcher(), llm.MODEL, req.rewrite):
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
            except llm.OllamaError as e:
                yield f"data: {json.dumps({'type': 'error', 'message': str(e)}, ensure_ascii=False)}\n\n"
            except Exception as e:  # 画面にエラーを出す
                msg = f"内部エラー: {type(e).__name__}: {e}"
                yield f"data: {json.dumps({'type': 'error', 'message': msg}, ensure_ascii=False)}\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/article/{ordinance_id}")
def ordinance_markdown(ordinance_id: str):
    """例規の全文（Markdown）。資料カードから全文を見るときに使う."""
    s = searcher()
    row = s.db.execute("SELECT title, number, source FROM ordinances WHERE id = ?", (ordinance_id,)).fetchone()
    if not row:
        raise HTTPException(404, "例規がありません")
    chunks = s.db.execute(
        "SELECT kind, path, heading, text FROM chunks WHERE ordinance_id = ? ORDER BY seq, part",
        (ordinance_id,)).fetchall()
    return {"title": row[0], "number": row[1], "url": row[2],
            "chunks": [{"kind": k, "path": p, "heading": h, "text": t} for k, p, h, t in chunks]}


def main():
    import uvicorn

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()
    searcher()  # 起動時に索引と埋め込みモデルを読み込んでおく
    searcher().embed_query("準備")
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
