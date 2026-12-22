"""index/reiki.db を使ったハイブリッド検索（全文検索 + ベクトル検索 → RRF で合成）.

  python -m reiki.search "県職員の育児休業はいつまで取れる？"
  python -m reiki.search "専決処分" --type 条例 -k 5
  python -m reiki.search "手数料 旅券" --no-vec
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from dataclasses import dataclass, field

from .build_index import DB_PATH
from .textutil import extract_keywords, fts_phrase

QUERY_PREFIX = "検索クエリ: "
RRF_K = 60
# 附則・別表は件数が多くノイズになりやすいので少し下げる
KIND_WEIGHT = {"article": 1.0, "preamble": 0.9, "other": 0.9, "appendix": 0.8, "supplement": 0.6}


@dataclass
class Hit:
    chunk_id: int
    ordinance_id: str
    title: str
    number: str | None
    kind: str
    path: str | None
    heading: str | None
    article: str | None
    text: str
    source: str
    score: float = 0.0
    ranks: dict = field(default_factory=dict)

    @property
    def citation(self) -> str:
        return f"{self.title} {self.heading or ''}".strip()


class Searcher:
    def __init__(self, db_path=DB_PATH, use_vec: bool = True):
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.use_vec = use_vec
        self._model = None
        if use_vec:
            import sqlite_vec

            self.db.enable_load_extension(True)
            sqlite_vec.load(self.db)
            self.db.enable_load_extension(False)
            has_vec = self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='chunks_vec'").fetchone()
            if not has_vec:
                print("（ベクトル索引がないので全文検索だけを使います）", file=sys.stderr)
                self.use_vec = False

    # --- 個別の検索 ---
    def fts(self, keywords: list[str], limit: int) -> list[int]:
        phrases = [p for p in (fts_phrase(k) for k in keywords) if p]
        if not phrases:
            return []
        q = " OR ".join(phrases)
        # 題名・見出しに出てくる語は本文より重く見る
        rows = self.db.execute(
            "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ?"
            " ORDER BY bm25(chunks_fts, 3.0, 2.0, 1.0) LIMIT ?", (q, limit)).fetchall()
        return [r[0] for r in rows]

    def embed_query(self, query: str):
        if self._model is None:
            from .build_index import load_embedder
            self._model = load_embedder()
        return self._model.encode([QUERY_PREFIX + query], normalize_embeddings=True,
                                  convert_to_numpy=True)[0].astype("float32")

    def vec(self, query: str, limit: int) -> list[int]:
        v = self.embed_query(query)
        rows = self.db.execute(
            "SELECT rowid FROM chunks_vec WHERE embedding MATCH ? AND k = ? ORDER BY distance",
            (v.tobytes(), limit)).fetchall()
        return [r[0] for r in rows]

    # --- 合成 ---
    def search(self, query: str, k: int = 10, keywords: list[str] | None = None,
               types: list[str] | None = None, ordinance_id: str | None = None,
               kinds: list[str] | None = None, pool: int = 100) -> list[Hit]:
        keywords = keywords if keywords is not None else extract_keywords(query)
        filtered = bool(types or ordinance_id or kinds)
        n = pool * (5 if filtered else 1)
        lists = {"fts": self.fts(keywords, n)}
        if self.use_vec:
            lists["vec"] = self.vec(query, n)

        scores: dict[int, float] = {}
        ranks: dict[int, dict] = {}
        for name, ids in lists.items():
            for r, cid in enumerate(ids):
                scores[cid] = scores.get(cid, 0.0) + 1.0 / (RRF_K + r + 1)
                ranks.setdefault(cid, {})[name] = r + 1
        if not scores:
            return []

        ids = list(scores)
        rows = self.db.execute(
            f"SELECT c.id, c.ordinance_id, o.title, o.number, o.type, c.kind, c.path, c.heading,"
            f" c.article, c.text, o.source FROM chunks c JOIN ordinances o ON o.id = c.ordinance_id"
            f" WHERE c.id IN ({','.join('?' * len(ids))})", ids).fetchall()
        hits = []
        for cid, oid, title, number, otype, kind, path, heading, article, text, source in rows:
            if types and otype not in types:
                continue
            if ordinance_id and oid != ordinance_id:
                continue
            if kinds and kind not in kinds:
                continue
            h = Hit(cid, oid, title, number, kind, path, heading, article, text, source,
                    scores[cid] * KIND_WEIGHT.get(kind, 1.0), ranks[cid])
            hits.append(h)
        hits.sort(key=lambda h: -h.score)
        return hits[:k]

    # --- 取得 ---
    def get_article(self, ordinance_id: str, article: str) -> list[str]:
        rows = self.db.execute(
            "SELECT text FROM chunks WHERE ordinance_id = ? AND article = ? ORDER BY seq, part",
            (ordinance_id, article)).fetchall()
        return [r[0] for r in rows]

    def find_ordinance(self, title_part: str, limit: int = 10) -> list[tuple[str, str, str]]:
        return self.db.execute(
            "SELECT id, title, number FROM ordinances WHERE title LIKE ? ORDER BY length(title) LIMIT ?",
            (f"%{title_part}%", limit)).fetchall()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("query")
    ap.add_argument("-k", type=int, default=8)
    ap.add_argument("--type", action="append", help="種別で絞り込み（条例・規則など。複数可）")
    ap.add_argument("--no-vec", action="store_true")
    ap.add_argument("--full", action="store_true", help="本文を全部表示")
    args = ap.parse_args()

    s = Searcher(use_vec=not args.no_vec)
    print("検索語:", extract_keywords(args.query))
    for i, h in enumerate(s.search(args.query, k=args.k, types=args.type), 1):
        body = h.text if args.full else h.text[:160].replace("\n", " ") + ("…" if len(h.text) > 160 else "")
        print(f"\n[{i}] {h.citation}  ({h.number})  score={h.score:.4f} {h.ranks}")
        if h.path:
            print(f"    {h.path}")
        print(f"    {body}")
        print(f"    {h.source}")


if __name__ == "__main__":
    main()
