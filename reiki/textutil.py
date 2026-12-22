"""検索用のテキスト処理（索引作りと検索の両方で同じものを使う）."""

from __future__ import annotations

import html
import re
import unicodedata

# 語の連なり（漢字・かな・英数字）。句読点や括弧で区切る
RUN_RE = re.compile(r"[\w々〆ヶー]+")
# 自然文から検索語を取り出すときに使う（漢字・カタカナ・英数字の連なり）
KEYWORD_RE = re.compile(r"[一-龥々〆ヶ\u30A0-\u30FFー0-9A-Za-z]{2,}")
# 検索語として意味の薄い語
STOP_KEYWORDS = {"について", "何歳", "何日", "何年", "教えて", "場合", "とき", "規定", "どこ", "ルール"}


def normalize(s: str) -> str:
    """全角英数字・記号を半角に、空白を1つに."""
    s = unicodedata.normalize("NFKC", s)
    return re.sub(r"\s+", " ", s).strip()


def plain_text(md: str) -> str:
    """Markdown/HTML を検索・埋め込み用の素の文字列にする."""
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", md)          # 画像
    s = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", s)         # リンク → 文字だけ
    s = re.sub(r"<br\s*/?>", " ", s)
    s = re.sub(r"</t[dh]>", " ", s)
    s = re.sub(r"<[^>]+>", "", s)                          # HTML タグ
    s = html.unescape(s)
    s = re.sub(r"^\s*\|?-{3}.*$", "", s, flags=re.M)        # 表の区切り行
    s = s.replace("|", " ").replace("**", "")
    return normalize(s)


def bigrams(run: str) -> list[str]:
    if len(run) <= 2:
        return [run]
    return [run[i:i + 2] for i in range(len(run) - 1)]


def bigram_text(s: str) -> str:
    """「育児休業の期間」→「育児 児休 休業 の期 期間」のような索引用の文字列."""
    s = normalize(s).lower()
    toks: list[str] = []
    for run in RUN_RE.findall(s):
        toks.extend(bigrams(run))
    return " ".join(toks)


def fts_phrase(term: str) -> str | None:
    """検索語を FTS5 の語句検索（"育児 児休 休業"）にする."""
    term = normalize(term).lower()
    runs = RUN_RE.findall(term)
    toks = [t for r in runs for t in bigrams(r)]
    if not toks:
        return None
    return '"' + " ".join(t.replace('"', "") for t in toks) + '"'


def extract_keywords(query: str) -> list[str]:
    """自然文の質問から検索語の候補を取り出す（LLM を使わない簡易版）."""
    q = normalize(query)
    kws = [k for k in KEYWORD_RE.findall(q) if k not in STOP_KEYWORDS]
    # 重複を除いて順番を保つ
    return list(dict.fromkeys(kws))
