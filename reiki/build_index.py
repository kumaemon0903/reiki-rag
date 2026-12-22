"""data/*.md を検索用の SQLite（index/reiki.db）に取り込む.

テーブル
  ordinances   例規ごとの情報（題名・種別・体系・公布日・URL など）
  chunks       検索の単位。原則「1条 = 1チャンク」。附則・別表などは見出しごと
  chunks_fts   全文検索（FTS5）。日本語は2文字ずつ区切った bigram で索引
  chunks_vec   ベクトル（sqlite-vec, ruri-v3-310m, 768次元）

使い方
  python -m reiki.build_index            # 取り込み＋全文検索＋ベクトル
  python -m reiki.build_index --no-vec   # ベクトルを作らない（速い）
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import time
from pathlib import Path

import yaml

from .crawl import ROOT
from .textutil import bigram_text, plain_text

DATA = ROOT / "data"
DB_PATH = ROOT / "index" / "reiki.db"
EMBED_MODEL = "cl-nagoya/ruri-v3-310m"
EMBED_DIM = 768
DOC_PREFIX = "検索文書: "

MAX_CHUNK_CHARS = 2000   # これより長い条・附則は段落で分割する
EMBED_CHARS = 1500       # 埋め込みに使う先頭の文字数（見出しを含む）

# 区分見出しの階層（数字が小さいほど上位）
LEVELS = [("編", 0), ("章", 1), ("節", 2), ("款", 3), ("目", 4)]
DIVISION_RE = re.compile(r"^第[\d一二三四五六七八九十百]+(?:の[\d]+)?(編|章|節|款|目)")

SCHEMA = """
CREATE TABLE ordinances (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  type TEXT,
  number TEXT,
  promulgated TEXT,
  version_enforced TEXT,
  last_revised TEXT,
  taikei TEXT,          -- "第5編 福祉 / 第8章 その他の福祉"
  source TEXT,
  as_of TEXT,
  n_chars INTEGER
);
CREATE TABLE chunks (
  id INTEGER PRIMARY KEY,
  ordinance_id TEXT NOT NULL REFERENCES ordinances(id),
  seq INTEGER NOT NULL,         -- 例規内での順番
  kind TEXT NOT NULL,           -- article / supplement / appendix / preamble / other
  path TEXT,                    -- "第2章 普通税 > 第1節 県民税"
  heading TEXT,                 -- "第18条（納税義務者等）" / "附則（平成14年3月26日条例第41号）"
  article TEXT,                 -- "第18条"（条のときだけ）
  part INTEGER DEFAULT 0,       -- 長い条を分割したときの番号
  text TEXT NOT NULL            -- Markdown のまま
);
CREATE INDEX chunks_ord ON chunks(ordinance_id, seq);
CREATE INDEX chunks_article ON chunks(ordinance_id, article);
CREATE VIRTUAL TABLE chunks_fts USING fts5(title, heading, body, tokenize='unicode61 remove_diacritics 0');
"""


def read_md(path: Path) -> tuple[dict, str]:
    s = path.read_text("utf-8")
    _, fm, body = s.split("---\n", 2)
    return yaml.safe_load(fm), body


def split_block(block: str, limit: int) -> list[str]:
    """1つの段落が長すぎるとき、表なら行ごと、文なら「。」で分ける."""
    if len(block) <= limit:
        return [block]
    if block.startswith("<table"):
        rows = re.findall(r"<tr>.*?</tr>", block, flags=re.S)
        groups, cur = [], ""
        for r in rows:
            if cur and len(cur) + len(r) > limit:
                groups.append(cur)
                cur = ""
            cur += r
        if cur:
            groups.append(cur)
        return [f"<table>{g}</table>" for g in groups] or [block]
    if block.startswith("|"):
        lines = block.split("\n")
        head, rows = lines[:2], lines[2:]
        groups, cur = [], []
        for r in rows:
            if cur and sum(map(len, cur)) + len(r) > limit:
                groups.append(cur)
                cur = []
            cur.append(r)
        if cur:
            groups.append(cur)
        return ["\n".join(head + g) for g in groups]
    sents = re.split(r"(?<=。)", block)
    out, cur = [], ""
    for s in sents:
        if cur and len(cur) + len(s) > limit:
            out.append(cur)
            cur = ""
        cur += s
    if cur:
        out.append(cur)
    return [x[i:i + limit] for x in out for i in range(0, len(x), limit)]


def split_long(text: str, limit: int) -> list[str]:
    """段落の切れ目で limit 文字以下に分ける."""
    paras = [b for p in text.split("\n\n") for b in split_block(p, limit)]
    out, cur = [], ""
    for p in paras:
        if cur and len(cur) + len(p) + 2 > limit:
            out.append(cur)
            cur = p
        else:
            cur = f"{cur}\n\n{p}" if cur else p
    if cur:
        out.append(cur)
    return out


def chunk_ordinance(fm: dict, body: str) -> list[dict]:
    """Markdown を条・附則・別表などの単位に分ける."""
    divisions: list[tuple[int, str]] = []  # 現在の 編/章/節 のスタック
    chunks: list[dict] = []
    cur: dict | None = None
    section_kind = "preamble"
    section_heading = None

    def flush():
        nonlocal cur
        if cur and cur["lines"]:
            text = "\n\n".join(cur["lines"]).strip()
            if text:
                cur["text"] = text
                chunks.append(cur)
        cur = None

    def new_chunk(kind, heading, article=None):
        nonlocal cur
        flush()
        cur = {
            "kind": kind,
            "path": " > ".join(n for _, n in divisions) or None,
            "heading": heading,
            "article": article,
            "lines": [],
        }

    new_chunk("preamble", None)
    for block in body.split("\n\n"):
        block = block.strip("\n")
        if not block or block.startswith("# "):
            continue
        if block.startswith("## "):
            h = block[3:].strip()
            m = DIVISION_RE.match(h)
            if m and section_kind not in ("supplement",):
                lvl = dict(LEVELS)[m.group(1)]
                divisions[:] = [(l, n) for l, n in divisions if l < lvl] + [(lvl, h)]
                section_kind = "body"
                new_chunk("other", None)
                continue
            divisions.clear()
            if h == "目次":
                section_kind = "toc"
            elif h.startswith(("附則", "付則")):
                section_kind = "supplement"
            elif re.match(r"^(別表|別記|様式|別紙|付表|附表|附則別表|\(別記\)|（別記）)", h) or "様式" in h[:12]:
                section_kind = "appendix"
            elif h.startswith("○"):
                section_kind = "supplement"  # 末尾に収録された改正条例
            else:
                section_kind = "other"
            section_heading = h
            new_chunk(section_kind, h)
            continue
        if block.startswith("### "):
            h = block[4:].strip()
            m = re.match(r"^(第[\d]+条(?:の[\d]+)*)", h)
            kind = "article" if section_kind in ("body", "other", "preamble") else section_kind
            heading = h if kind == "article" else f"{section_heading} {h}"
            new_chunk(kind, heading, m.group(1) if (m and kind == "article") else None)
            continue
        if section_kind == "toc":
            continue  # 目次は索引に入れない
        cur["lines"].append(block)
    flush()

    # 長いものを分割
    out = []
    for c in chunks:
        parts = split_long(c["text"], MAX_CHUNK_CHARS) if len(c["text"]) > MAX_CHUNK_CHARS else [c["text"]]
        for i, t in enumerate(parts):
            out.append({**c, "text": t, "part": i})
    return out


def chunk_header(title: str, number: str | None, c: dict) -> str:
    parts = [f"{title}（{number}）" if number else title]
    if c.get("path"):
        parts.append(c["path"])
    if c.get("heading"):
        parts.append(c["heading"])
    return " > ".join(parts)


def build(with_vec: bool, batch_size: int):
    DB_PATH.parent.mkdir(exist_ok=True)
    tmp = DB_PATH.with_suffix(".tmp.db")
    tmp.unlink(missing_ok=True)
    db = sqlite3.connect(tmp)
    db.executescript(SCHEMA)

    files = sorted(p for p in DATA.glob("k*.md"))
    t0 = time.time()
    n_chunks = 0
    for path in files:
        fm, body = read_md(path)
        taikei = " / ".join(fm["taikei"][0]) if fm.get("taikei") else None
        db.execute(
            "INSERT INTO ordinances VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (fm["id"], fm["title"], fm.get("type"), fm.get("number"), fm.get("promulgated"),
             fm.get("version_enforced"), fm.get("last_revised"), taikei, fm.get("source"),
             fm.get("as_of"), len(body)),
        )
        for seq, c in enumerate(chunk_ordinance(fm, body)):
            cur = db.execute(
                "INSERT INTO chunks (ordinance_id, seq, kind, path, heading, article, part, text)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (fm["id"], seq, c["kind"], c["path"], c["heading"], c["article"], c["part"], c["text"]),
            )
            db.execute(
                "INSERT INTO chunks_fts (rowid, title, heading, body) VALUES (?,?,?,?)",
                (cur.lastrowid, bigram_text(fm["title"]),
                 bigram_text(" ".join(x for x in [c["path"], c["heading"]] if x)),
                 bigram_text(plain_text(c["text"]))),
            )
            n_chunks += 1
    db.commit()
    print(f"取り込み: 例規 {len(files)} 件 / チャンク {n_chunks} 件（{time.time() - t0:.0f} 秒）")

    if with_vec:
        embed_all(db, batch_size)

    db.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('optimize')")
    db.commit()
    db.execute("VACUUM")
    db.close()
    tmp.replace(DB_PATH)
    print(f"→ {DB_PATH}  ({DB_PATH.stat().st_size / 1e6:.0f} MB)")


def load_embedder():
    """GPU があれば GPU、メモリが足りない・REIKI_EMBED_CPU=1 のときは CPU で読み込む."""
    import os

    import torch
    from sentence_transformers import SentenceTransformer

    if torch.cuda.is_available() and os.environ.get("REIKI_EMBED_CPU") != "1":
        try:
            return SentenceTransformer(EMBED_MODEL, device="cuda").half()
        except torch.OutOfMemoryError:
            torch.cuda.empty_cache()
            print("（GPU のメモリが足りないので、埋め込みは CPU で行います）")
    return SentenceTransformer(EMBED_MODEL, device="cpu")


def embed_all(db: sqlite3.Connection, batch_size: int):
    import numpy as np
    import sqlite_vec

    db.enable_load_extension(True)
    sqlite_vec.load(db)
    db.enable_load_extension(False)
    db.execute(f"CREATE VIRTUAL TABLE chunks_vec USING vec0(embedding float[{EMBED_DIM}] distance_metric=cosine)")

    rows = db.execute(
        "SELECT c.id, o.title, o.number, c.path, c.heading, c.text"
        " FROM chunks c JOIN ordinances o ON o.id = c.ordinance_id"
    ).fetchall()
    texts = []
    for cid, title, number, path, heading, text in rows:
        header = chunk_header(title, number, {"path": path, "heading": heading})
        texts.append(DOC_PREFIX + (header + "\n" + plain_text(text))[:EMBED_CHARS])

    # 長さ順に並べてバッチ内のパディングを減らす
    order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
    model = load_embedder()
    t0 = time.time()
    for start in range(0, len(order), batch_size):
        idx = order[start:start + batch_size]
        vecs = model.encode([texts[i] for i in idx], batch_size=batch_size,
                            normalize_embeddings=True, convert_to_numpy=True)
        db.executemany(
            "INSERT INTO chunks_vec (rowid, embedding) VALUES (?, ?)",
            [(rows[i][0], v.astype(np.float32).tobytes()) for i, v in zip(idx, vecs)],
        )
        if (start // batch_size) % 20 == 0:
            done = start + len(idx)
            print(f"  埋め込み {done}/{len(order)}  {time.time() - t0:.0f} 秒", flush=True)
    db.commit()
    print(f"埋め込み: {len(order)} 件（{time.time() - t0:.0f} 秒）")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-vec", action="store_true", help="ベクトルを作らない")
    ap.add_argument("--batch-size", type=int, default=32)
    args = ap.parse_args()
    build(not args.no_vec, args.batch_size)


if __name__ == "__main__":
    main()
