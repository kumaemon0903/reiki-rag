"""回答の正確性を評価する.

eval/questions.json の質問を順に解かせ、次の4点で採点する。

  検索   … 正解の条文が AI に渡した資料に入っているか（何番目か）
  引用   … 回答が正解の条文を根拠として示したか（[n] または例規名＋条番号）
  内容   … 正解に必要な語句（must の各組のどれか1つ）が回答に含まれるか
  判断   … 例規集に無い質問（abstain）には「分からない」と答え、
             ある質問には「分からない」と答えなかったか

結果は eval/results/ に JSON と Markdown（回答の全文つき）で保存する。

  python -m reiki.evaluate                     既定モデルで全問
  python -m reiki.evaluate --model qwen3:1.7b
  python -m reiki.evaluate --retrieval-only    検索だけ（LLM の回答を作らない）
  python -m reiki.evaluate --ids passport,nenkyu
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
import unicodedata
from pathlib import Path

from . import llm
from .answer import answer_events
from .search import Searcher

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "index" / "reiki.db"
QUESTIONS = ROOT / "eval" / "questions.json"
RESULTS = ROOT / "eval" / "results"

ABSTAIN_PHRASES = ["分かりません", "わかりません", "見当たりません", "記載がありません", "記載はありません",
                   "含まれていません", "定められていません", "確認できません", "収録されていません",
                   "ありません。資料"]


def norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text).replace(",", "").replace(" ", "")


def matches(src: dict, exp: dict) -> bool:
    if src["ordinance_id"] != exp["ordinance"]:
        return False
    art = exp.get("article")
    if art is None:
        return True
    heading = norm(src.get("heading") or "")
    art = norm(art)
    # 「第6条」が「第6条の2」に一致しないようにする
    return heading.startswith(art) and not heading[len(art):].startswith("の")


def is_abstain(answer: str, head_only: bool = True) -> bool:
    text = norm(answer)[:200] if head_only else norm(answer)
    return any(norm(p) in text for p in ABSTAIN_PHRASES)


def load_titles() -> list[tuple[str, str]]:
    """(照合に使う名前, 例規ID) の一覧。「和歌山県」を省いた呼び方も入れる."""
    con = sqlite3.connect(DB)
    out = []
    for oid, title in con.execute("select id, title from ordinances"):
        t = norm(title)
        if "…" in t or "..." in t:
            continue
        out.append((t, oid))
        rest = t.removeprefix("和歌山県")
        if rest != t and len(rest) >= 5 and rest[0] not in "営立税民":
            out.append((rest, oid))
    out.sort(key=lambda x: -len(x[0]))
    return out


TITLES: list[tuple[str, str]] = []


def foreign_titles(answer: str, sources: list[dict]) -> list[str]:
    """回答に出てくる例規名のうち、渡した資料に無い例規のもの（資料の本文で触れたものは除く）."""
    global TITLES
    if not TITLES:
        TITLES = load_titles()
    a = norm(answer)
    have = {x["ordinance_id"] for x in sources}
    pool = norm(" ".join(x.get("text", "") for x in sources))
    out = []
    for name, oid in TITLES:          # 長い名前から順に見て、見つけた所は消す
        if name in a:
            a = a.replace(name, "　")
            if oid not in have and name not in pool and name not in out:
                out.append(name)
    return out


def grade(q: dict, sources: list[dict], answer: str | None, cited: list[int]) -> dict:
    exp = q.get("expect", [])
    rank = next((i + 1 for i, s in enumerate(sources) if any(matches(s, e) for e in exp)), None)
    r = {"retrieved": rank is not None if exp else None, "rank": rank}
    if answer is None:
        return r
    a = norm(answer)
    abstained = is_abstain(answer)
    wrong = foreign_titles(answer, sources)
    r["foreign_titles"] = wrong
    if q.get("abstain"):
        r.update(judgement=abstained, facts=None, cited_ok=None, missing=[], contradiction=False)
        r["pass"] = abstained
        return r
    groups = q.get("must", [])
    missing = [g for g in groups if not any(norm(w) in a for w in g)]
    forbidden = [w for w in q.get("forbid", []) if norm(w) in a]
    r["forbidden"] = forbidden
    cited_ok = any(any(matches(s, e) for e in exp) for s in sources if s["no"] in cited)
    r.update(
        judgement=not abstained,
        facts=(len(groups) - len(missing)) / len(groups) if groups else 1.0,
        missing=["／".join(g) for g in missing],
        cited_ok=cited_ok,
    )
    # 答えたうえで最後に「分かりません」とも書く（どちらが結論か読み手に分からない）
    r["contradiction"] = not abstained and is_abstain(answer, head_only=False)
    r["pass"] = (bool(r["retrieved"]) and not missing and not forbidden and not abstained
                 and not r["contradiction"] and not wrong)
    return r


def run_one(q: dict, s: Searcher, model: str, use_rewrite: bool, retrieval_only: bool) -> dict:
    sources, answer, cited, problems, timings = [], None, [], [], {}
    t0 = time.time()
    for ev in answer_events(q["question"], s, model=model, use_rewrite=use_rewrite):
        if ev["type"] == "sources":
            sources = ev["sources"]
            if retrieval_only:
                break
        elif ev["type"] == "done":
            answer, cited, problems, timings = ev["answer"], ev["cited"], ev["problems"], ev["timings"]
    res = grade(q, sources, answer, cited)
    res.update(
        id=q["id"], category=q["category"], question=q["question"], answer=answer,
        cited=cited, problems=problems, timings=timings, seconds=round(time.time() - t0, 2),
        sources=[f'[{x["no"]}] {x["title"]} {x["heading"] or ""}'.strip() for x in sources],
        source_refs=[{k: x[k] for k in ("no", "ordinance_id", "heading", "text")} for x in sources],
    )
    return res


def pct(xs: list) -> str:
    xs = [x for x in xs if x is not None]
    return f"{sum(map(float, xs)) / len(xs) * 100:.0f}%（{len(xs)}問）" if xs else "-"


def summarize(results: list[dict], retrieval_only: bool) -> dict:
    ans = [r for r in results if r.get("answer") is not None]
    summary = {"retrieval": pct([r["retrieved"] for r in results])}
    if not retrieval_only:
        summary.update(
            passed=pct([r["pass"] for r in ans]),
            facts=pct([r["facts"] for r in ans]),
            cited=pct([r["cited_ok"] for r in ans]),
            judgement=pct([r["judgement"] for r in ans]),
            contradiction=pct([r["contradiction"] for r in ans]),
            foreign_titles=pct([bool(r["foreign_titles"]) for r in ans]),
            seconds=round(sum(r["seconds"] for r in results) / len(results), 1),
        )
    by_cat = {}
    for r in results:
        by_cat.setdefault(r["category"], []).append(r)
    summary["by_category"] = {
        c: {"retrieval": pct([r["retrieved"] for r in rs]),
            **({} if retrieval_only else {"passed": pct([r["pass"] for r in rs])})}
        for c, rs in by_cat.items()
    }
    return summary


def mark(v) -> str:
    return "-" if v is None else ("○" if v else "×")


def write_markdown(path: Path, meta: dict, summary: dict, results: list[dict]):
    L = [f"# 評価結果 {meta['started']}", "",
         f"- モデル: `{meta['model']}`　言い換え: {'あり' if meta['rewrite'] else 'なし'}　問題数: {len(results)}",
         f"- 検索で正解の条文が入った割合: {summary['retrieval']}"]
    if "passed" in summary:
        L += [f"- 合格（検索○・必要な語句すべて・判断○）: {summary['passed']}",
              f"- 必要な語句の平均: {summary['facts']}",
              f"- 正解の条文を根拠に示した割合: {summary['cited']}",
              f"- 「分からない」の判断が正しかった割合: {summary['judgement']}",
              f"- 答えつつ「分からない」とも書いた割合（矛盾）: {summary['contradiction']}",
              f"- 資料に無い例規名を書いた割合: {summary['foreign_titles']}",
              f"- 1問あたりの時間: {summary['seconds']}秒"]
    L += ["", "| 分類 | 検索 | 合格 |", "|---|---|---|"]
    L += [f"| {c} | {v['retrieval']} | {v.get('passed', '-')} |" for c, v in summary["by_category"].items()]
    L += ["", "| ID | 分類 | 合格 | 検索(順位) | 引用 | 語句 | 判断 | 矛盾なし | 例規名 | 秒 |",
          "|---|---|---|---|---|---|---|---|---|---|"]
    for r in results:
        facts = "-" if r.get("facts") is None else f"{r['facts'] * 100:.0f}%"
        L.append(f"| {r['id']} | {r['category']} | {mark(r.get('pass'))} | {mark(r['retrieved'])}"
                 f"{'(' + str(r['rank']) + ')' if r['rank'] else ''} | {mark(r.get('cited_ok'))} | {facts} | "
                 f"{mark(r.get('judgement'))} | {mark(None if r.get('contradiction') is None else not r['contradiction'])} | "
                 f"{mark(None if r.get('foreign_titles') is None else not r['foreign_titles'])} | {r['seconds']} |")
    L += ["", "## 各問の回答", ""]
    for r in results:
        L += [f"### {r['id']}　{mark(r.get('pass'))}", "", f"**質問**: {r['question']}", ""]
        if r.get("missing"):
            L += [f"**足りない語句**: {'、'.join(r['missing'])}", ""]
        if r.get("forbidden"):
            L += [f"**誤りの語句**: {'、'.join(r['forbidden'])}", ""]
        if r.get("contradiction"):
            L += ["**矛盾**: 答えたうえで「分からない」とも書いています", ""]
        if r.get("foreign_titles"):
            L += [f"**資料に無い例規名**: {'、'.join(r['foreign_titles'])}", ""]
        if r.get("answer") is not None:
            L += ["**回答**:", "", "> " + r["answer"].strip().replace("\n", "\n> "), ""]
        if r.get("problems"):
            L += ["**自動チェック**: " + "／".join(r["problems"]), ""]
        L += ["<details><summary>渡した資料</summary>", "", *[f"- {x}" for x in r["sources"]], "", "</details>", ""]
    path.write_text("\n".join(L), encoding="utf-8")


def regrade(path: Path, qpath: Path):
    data = json.loads(path.read_text(encoding="utf-8"))
    qs = {q["id"]: q for q in json.loads(qpath.read_text(encoding="utf-8"))}
    results = []
    for old in data["results"]:
        srcs = old["source_refs"]
        new = grade(qs[old["id"]], srcs, old["answer"], old["cited"])
        results.append({**old, **new})
    summary = summarize(results, data["meta"]["retrieval_only"])
    data.update(summary=summary, results=results)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    write_markdown(path.with_suffix(".md"), data["meta"], summary, results)
    print(json.dumps(summary, ensure_ascii=False, indent=1))


def main():
    sys.stdout.reconfigure(line_buffering=True)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", default=llm.MODEL)
    ap.add_argument("--no-rewrite", action="store_true", help="質問の言い換えをしない")
    ap.add_argument("--retrieval-only", action="store_true", help="検索だけを評価する")
    ap.add_argument("--ids", help="一部の質問だけ（カンマ区切りの ID）")
    ap.add_argument("--questions", type=Path, default=QUESTIONS)
    ap.add_argument("--regrade", type=Path, help="保存済みの結果 JSON を、今の questions.json で採点し直す")
    args = ap.parse_args()
    if args.regrade:
        return regrade(args.regrade, args.questions)

    qs = json.loads(args.questions.read_text(encoding="utf-8"))
    if args.ids:
        want = set(args.ids.split(","))
        qs = [q for q in qs if q["id"] in want]
    s = Searcher()
    started = time.strftime("%Y-%m-%d %H:%M")
    results = []
    for i, q in enumerate(qs, 1):
        r = run_one(q, s, args.model, not args.no_rewrite, args.retrieval_only)
        results.append(r)
        print(f"[{i:2}/{len(qs)}] {mark(r.get('pass', r['retrieved']))} {r['id']:<20} "
              f"検索{mark(r['retrieved'])}{r['rank'] or ''} {r['seconds']}秒"
              + (f"  足りない: {'、'.join(r['missing'])}" if r.get("missing") else "")
              + (f"  誤りの語句: {'、'.join(r['forbidden'])}" if r.get("forbidden") else "")
              + ("  矛盾" if r.get("contradiction") else "")
              + (f"  資料に無い例規名: {'、'.join(r['foreign_titles'])}" if r.get("foreign_titles") else ""))

    meta = {"started": started, "model": args.model, "rewrite": not args.no_rewrite,
            "retrieval_only": args.retrieval_only, "questions": str(args.questions.resolve().relative_to(ROOT)) if args.questions.resolve().is_relative_to(ROOT) else args.questions.name}
    summary = summarize(results, args.retrieval_only)
    RESULTS.mkdir(parents=True, exist_ok=True)
    stem = time.strftime("%Y%m%d-%H%M%S") + "_" + args.model.replace(":", "-").replace("/", "-") \
        + ("_retrieval" if args.retrieval_only else "") + ("_norewrite" if args.no_rewrite else "")
    (RESULTS / f"{stem}.json").write_text(
        json.dumps({"meta": meta, "summary": summary, "results": results}, ensure_ascii=False, indent=1),
        encoding="utf-8")
    write_markdown(RESULTS / f"{stem}.md", meta, summary, results)
    print("\n" + json.dumps(summary, ensure_ascii=False, indent=1))
    print(f"\n保存: eval/results/{stem}.md")


if __name__ == "__main__":
    main()
