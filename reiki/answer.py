"""質問 → 検索 → ローカル LLM（Ollama）で回答.

小さいモデルでも動くよう、LLM の仕事は2つだけにしている。
  1. 質問を法令用語の検索語に言い換える（--no-rewrite で省略可）
  2. 渡した条文だけを根拠に回答文を書く
検索・参照条文の追加・引用の照合はプログラム側で行う。

  python -m reiki.answer "県営住宅に入れる人の条件は？"
  python -m reiki.answer               # 対話モード
  REIKI_LLM_MODEL=qwen3:1.7b python -m reiki.answer "…"
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from dataclasses import dataclass

from . import llm
from .search import Hit, Searcher
from .textutil import extract_keywords, normalize

DISCLAIMER = "例規集（内容現在 令和8年4月1日）をもとにした自動回答です。正式な内容は原文を確認してください。"
CONTEXT_CHARS = 5000      # LLM に渡す条文の合計文字数の上限
CHUNK_CHARS = 1500        # 1つの条文の上限
TOP_K = 6                 # 検索結果から使う数
MAX_REFS = 2              # 条文中の「第○条」から追加で読む数

# よくある言い換え（LLM を使わなくても効くように）
SYNONYMS = {
    "パスポート": ["旅券"],
    "育休": ["育児休業"],
    "産休": ["出産", "産前", "産後"],
    "副業": ["営利企業", "兼業"],
    "兼業": ["営利企業"],
    "給料": ["給与"],
    "ボーナス": ["期末手当", "勤勉手当"],
    "残業": ["超過勤務", "時間外勤務"],
    "有給": ["年次休暇"],
    "有休": ["年次休暇"],
    "退職金": ["退職手当"],
    "情報公開": ["開示請求", "公文書の開示"],
    "文書を見": ["公文書の開示", "開示請求"],
    "見せて": ["開示"],
    "罰金": ["罰則", "過料"],
    "ゴミ": ["廃棄物"],
    "ごみ": ["廃棄物"],
    "県営住宅": ["県営住宅", "入居者資格"],
    "税金": ["県税"],
    "滞納": ["延滞金", "督促", "滞納処分"],
    "議員の給料": ["議員報酬"],
    "知事の給料": ["給料", "特別職"],
    "ドローン": ["無人航空機"],
}

REWRITE_SCHEMA = {
    "type": "object",
    "properties": {"keywords": {"type": "array", "items": {"type": "string"}}},
    "required": ["keywords"],
}
REWRITE_PROMPT = """あなたは和歌山県の例規（条例・規則）を検索する担当者です。
質問を、条文に実際に書かれていそうな法令用語の検索語（2〜6語）に言い換えてください。
日常の言葉は法令の言葉に直します。例:
- 「パスポートの手数料は？」→ ["旅券", "手数料"]
- 「育休は何歳まで？」→ ["育児休業", "子", "年齢"]
- 「県の文書を見たい」→ ["公文書", "開示請求", "情報公開"]
- 「職員の副業」→ ["営利企業", "従事", "許可", "兼業"]
JSON で {"keywords": [...]} だけを返してください。"""

ANSWER_PROMPT = """あなたは和歌山県例規集の案内係です。次のルールを守って日本語で答えてください。
- 【資料】に書かれていることだけを根拠にする。資料にないことは書かない。
- 質問に関係しそうな記述があれば、それを示したうえで、資料だけでははっきりしない点を書く。
- 関係する記述が資料に全く無いときだけ「資料からは分かりません」と書く。
- 質問と言葉が違っても、同じものを指す記述は使う（例: パスポート＝旅券、育休＝育児休業、給料＝給与）。
- 資料を1つずつ並べて要約しない。質問に関係する資料だけを使い、答えをまとめて書く。
- 1行目に結論を書く。続けて根拠を箇条書きで3つまで。全体で400字以内。
- 根拠の文の終わりに、資料の番号を [1] のように付ける。
- 例規名と条番号を示す（例: 和歌山県営住宅条例第6条）。"""


@dataclass
class Source:
    no: int
    hit: Hit
    text: str
    via: str  # "検索" / "参照"

    @property
    def label(self) -> str:
        return f"{self.hit.title}（{self.hit.number}） {self.hit.heading or ''}".strip()


def clean_for_llm(md: str) -> str:
    s = re.sub(r"<small>.*?</small>", "", md)            # 改正履歴の注記
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "［画像］", s)
    s = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"<br\s*/?>", " ", s)
    s = re.sub(r"</t[dh]>", "｜", s)
    s = re.sub(r"</tr>", "\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def expand_synonyms(question: str) -> list[str]:
    out = []
    for k, vs in SYNONYMS.items():
        if k in question:
            out.extend(vs)
    return out


def rewrite(question: str, model: str) -> list[str]:
    try:
        import json
        res = llm.chat([{"role": "system", "content": REWRITE_PROMPT},
                        {"role": "user", "content": question}], model=model, schema=REWRITE_SCHEMA,
)  # num_ctx を回答と同じにして、モデルの読み直しを防ぐ
        kws = json.loads(res).get("keywords", [])
        return [normalize(k) for k in kws if isinstance(k, str) and 1 < len(k) <= 20][:6]
    except Exception as e:  # 言い換えに失敗しても検索は続ける
        print(f"（言い換えに失敗: {e}）", file=sys.stderr)
        return []


def retrieve(s: Searcher, question: str, extra: list[str]) -> list[Hit]:
    """元の質問と言い換えた検索語で検索し、順位を合成する."""
    base_kw = extract_keywords(question)
    runs = [s.search(question, k=30, keywords=list(dict.fromkeys(base_kw + extra)))]
    if extra:
        runs.append(s.search(" ".join(extra), k=30, keywords=extra))
    scores: dict[int, float] = {}
    best: dict[int, Hit] = {}
    for hits in runs:
        for r, h in enumerate(hits):
            scores[h.chunk_id] = scores.get(h.chunk_id, 0.0) + 1.0 / (60 + r + 1)
            best.setdefault(h.chunk_id, h)
    order = sorted(scores, key=lambda c: -scores[c])
    return [best[c] for c in order]


REF_RE = re.compile(r"(?<![法令則例])第(\d+)条(の\d+)?")


def excerpt(text: str, keywords: list[str], limit: int) -> str:
    """長い資料は、検索語が一番多く出てくるあたりを limit 文字切り出す."""
    if len(text) <= limit:
        return text
    # 出現が少ない語ほど重く見る（「手数料」より「旅券」）
    pos: list[tuple[int, float]] = []
    for k in keywords:
        if not k:
            continue
        found = [m.start() for m in re.finditer(re.escape(k), text)]
        pos += [(p, 1.0 / len(found)) for p in found]
    if not pos:
        return text[:limit] + "…"
    # 窓の中の重みの合計が最大になる開始位置
    pos.sort()
    best, best_n = pos[0][0], 0.0
    for p, _ in pos:
        n = sum(w for q, w in pos if p <= q < p + limit * 0.8)
        if n > best_n:
            best, best_n = p, n
    start = max(0, min(best - int(limit * 0.2), len(text) - limit))
    # 段落の切れ目にそろえる
    nl = text.rfind("\n", 0, start + 1)
    if nl != -1 and start - nl < 200:
        start = nl + 1
    return ("…" if start > 0 else "") + text[start:start + limit] + ("…" if start + limit < len(text) else "")


def build_sources(s: Searcher, hits: list[Hit], keywords: list[str]) -> list[Source]:
    sources: list[Source] = []
    seen: set[tuple[str, str | None, str | None]] = set()
    total = 0

    def add(hit: Hit, via: str) -> bool:
        nonlocal total
        key = (hit.ordinance_id, hit.heading, hit.text[:50])
        if key in seen:
            return False
        text = excerpt(clean_for_llm(hit.text), keywords, CHUNK_CHARS)
        if total + len(text) > CONTEXT_CHARS and sources:
            return False
        seen.add(key)
        total += len(text)
        sources.append(Source(len(sources) + 1, hit, text, via))
        return True

    for h in hits[:TOP_K]:
        add(h, "検索")

    # 条文中で参照している同じ例規の条（「第5条の規定により」など）を追加
    n_refs = 0
    for src in list(sources)[:2]:  # 上位2件の資料が参照している条だけ
        for m in REF_RE.finditer(src.hit.text):
            if n_refs >= MAX_REFS:
                break
            art = f"第{m.group(1)}条{m.group(2) or ''}"
            if art == src.hit.article:
                continue
            row = s.db.execute(
                "SELECT c.id, c.ordinance_id, o.title, o.number, c.kind, c.path, c.heading, c.article,"
                " c.text, o.source FROM chunks c JOIN ordinances o ON o.id = c.ordinance_id"
                " WHERE c.ordinance_id = ? AND c.article = ? ORDER BY c.part LIMIT 1",
                (src.hit.ordinance_id, art)).fetchone()
            if row and add(Hit(*row), "参照"):
                n_refs += 1
    return sources


def format_context(sources: list[Source]) -> str:
    return "\n\n".join(f"[{x.no}] {x.label}\n{x.text}" for x in sources)


def check_answer(answer: str, sources: list[Source]) -> list[str]:
    """回答の引用番号と「」の引用が資料と合っているかを調べる."""
    problems = []
    nums = {int(n) for n in re.findall(r"\[(\d+)\]", answer)}
    valid = {x.no for x in sources}
    if not nums and "分かりません" not in answer:
        problems.append("回答に根拠の番号 [n] がありません")
    for n in sorted(nums - valid):
        problems.append(f"存在しない資料番号 [{n}] を引用しています")
    corpus = normalize("".join(x.text for x in sources)).replace(" ", "")
    for q in re.findall(r"「([^」]{8,})」", answer):
        if normalize(q).replace(" ", "") not in corpus:
            problems.append(f"資料に無い引用: 「{q[:40]}…」")
    return problems


def cited_sources(answer: str, sources: list[Source]) -> list[int]:
    """回答が使った資料：番号 [n] で示したもの＋「例規名第○条」と書いたもの."""
    nums = {int(n) for n in re.findall(r"\[(\d+)\]", answer)}
    flat = normalize(answer).replace(" ", "")
    for x in sources:
        if x.hit.article and normalize(x.hit.title + x.hit.article).replace(" ", "") in flat:
            nums.add(x.no)
    return sorted(n for n in nums if any(x.no == n for x in sources))


def unsupported_terms(answer: str, question: str, sources: list[Source]) -> list[str]:
    """回答に出てくる語のうち、資料にも質問にも無いもの（推測で書いた可能性がある）."""
    corpus = normalize("".join(x.text + x.label for x in sources) + question)
    ignore = {"資料", "根拠", "規定", "条例", "規則", "場合", "記載", "以下", "通り", "必要", "該当",
              "特定", "状況", "結論", "以上", "以内", "可能", "内容", "記述", "情報", "関係", "明確"}
    body = re.sub(r"\[\d+\]", "", answer)
    body = re.sub(r"第[0-9]+(条|項|号)(の[0-9]+)?", " ", normalize(body))  # 「…条例第6条」を分ける
    terms = extract_keywords(body)
    return [t for t in terms if t not in corpus and t not in ignore and not re.fullmatch(r"[0-9]+", t)]


def source_dict(x: Source) -> dict:
    return {
        "no": x.no, "title": x.hit.title, "number": x.hit.number, "heading": x.hit.heading,
        "path": x.hit.path, "kind": x.hit.kind, "via": x.via, "url": x.hit.source,
        "ordinance_id": x.hit.ordinance_id, "text": x.text,
    }


def answer_events(question: str, s: Searcher, model: str = llm.MODEL, use_rewrite: bool = True):
    """回答の途中経過を順に返す（コマンドラインとウェブで共通）.

    {"type": "keywords", "keywords": [...]}
    {"type": "sources", "sources": [...]}
    {"type": "token", "text": "..."}         回答の断片
    {"type": "done", "answer", "cited", "problems", "timings", "model"}
    """
    t0 = time.time()
    extra = expand_synonyms(question)
    if use_rewrite:
        extra += rewrite(question, model)
    extra = list(dict.fromkeys(extra))
    t1 = time.time()
    hits = retrieve(s, question, extra)
    keywords = list(dict.fromkeys(extract_keywords(question) + extra))
    sources = build_sources(s, hits, keywords)
    t2 = time.time()
    yield {"type": "keywords", "keywords": keywords}
    yield {"type": "sources", "sources": [source_dict(x) for x in sources],
           "context": format_context(sources)}

    messages = [
        {"role": "system", "content": ANSWER_PROMPT},
        {"role": "user", "content": f"【資料】\n{format_context(sources)}\n\n【質問】\n{question}"},
    ]
    parts = []
    for piece in llm.chat_stream(messages, model=model):
        parts.append(piece)
        yield {"type": "token", "text": piece}
    text = llm.strip_think("".join(parts))
    t3 = time.time()

    cited = cited_sources(text, sources)
    problems = check_answer(text, sources)
    if cited and problems and problems[0].startswith("回答に根拠の番号"):
        problems.pop(0)  # 番号は無いが「…条例第6条」と例規名で示している
    extra_terms = unsupported_terms(text, question, sources)
    if extra_terms:
        problems.append("資料に無い語が回答に含まれています（推測の可能性）: " + "、".join(extra_terms[:10]))
    yield {
        "type": "done", "answer": text, "model": model, "problems": problems,
        "cited": cited,
        "timings": {"rewrite": round(t1 - t0, 2), "search": round(t2 - t1, 2), "answer": round(t3 - t2, 2)},
    }


def answer(question: str, s: Searcher, model: str, use_rewrite: bool, show_context: bool,
           out=sys.stdout) -> dict:
    """コマンドライン用：途中経過を表示する."""
    result: dict = {}
    sources: list[dict] = []
    for ev in answer_events(question, s, model, use_rewrite):
        if ev["type"] == "keywords":
            print(f"検索語: {ev['keywords']}", file=out)
        elif ev["type"] == "sources":
            sources = ev["sources"]
            if show_context:
                print("----- LLM に渡す資料 -----\n" + ev["context"] + "\n-------------------------", file=out)
            print(file=out)
        elif ev["type"] == "token":
            print(ev["text"], end="", flush=True, file=out)
        elif ev["type"] == "done":
            result = ev
    print("\n\n■ 根拠にした資料", file=out)
    for x in sources:
        mark = "★" if x["no"] in result["cited"] else "　"
        print(f" {mark}[{x['no']}] {x['title']}（{x['number']}） {x['heading'] or ''}（{x['via']}）\n      {x['url']}", file=out)
    if result["problems"]:
        print("\n⚠ 確認が必要な点", file=out)
        for p in result["problems"]:
            print("  - " + p, file=out)
    t = result["timings"]
    print(f"\n（言い換え {t['rewrite']:.1f}s / 検索 {t['search']:.1f}s / 回答 {t['answer']:.1f}s　モデル {model}）", file=out)
    print(f"※ {DISCLAIMER}", file=out)
    return result


def main():
    sys.stdout.reconfigure(line_buffering=True)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("question", nargs="?")
    ap.add_argument("--model", default=llm.MODEL)
    ap.add_argument("--no-rewrite", action="store_true", help="LLM による質問の言い換えをしない")
    ap.add_argument("--show-context", action="store_true", help="LLM に渡す資料を表示")
    args = ap.parse_args()

    s = Searcher()
    if args.question:
        answer(args.question, s, args.model, not args.no_rewrite, args.show_context)
        return
    print("和歌山県例規集に質問してください（空行で終了）")
    while True:
        try:
            q = input("\n質問> ").strip()
        except EOFError:
            break
        if not q:
            break
        try:
            answer(q, s, args.model, not args.no_rewrite, args.show_context)
        except llm.OllamaError as e:
            print(f"エラー: {e}")


if __name__ == "__main__":
    main()
