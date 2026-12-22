"""raw/honbun/*.html を data/*.md（フロントマター付き Markdown）に変換する.

- ファイルは例規ID単位でフラットに置く（data/k501RG00000521.md）
- 例規内の階層は見出しで保持する
    ## 第1章 総則 / ## 附則 …   （編・章・節・款・附則・別表など）
    ### 第1条（設置）           （条）
    項・号は本文の行（号は全角スペースで字下げ）
- 体系（編/章/節）や沿革はフロントマターに持たせる
- 体系別の目次 data/_index_taikei.md も作る
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import urljoin

import yaml
from bs4 import BeautifulSoup, NavigableString, Tag

from .crawl import BASE, CATALOG, FETCH_LOG, RAW_HONBUN, ROOT

DATA = ROOT / "data"

ERA = {"明治": 1867, "大正": 1911, "昭和": 1925, "平成": 1988, "令和": 2018}
WAREKI_RE = re.compile(r"(明治|大正|昭和|平成|令和)\s*(元|\d+)年\s*(\d+)月\s*(\d+)日")
Z2H = str.maketrans("０１２３４５６７８９", "0123456789")

# 例規の種別（種別番号から「第○号」を除いたもの。例: 教育委員会規則第3号 → 教育委員会規則）
TYPE_RE = re.compile(r"^(.+?)(?:第[\d０-９]+号.*)?$")

# 区分の見出し（編・章・節・款・目、別表・様式）はすべて "##"、条は "###" にそろえる
HEADING_CLASSES = {"part", "chapter", "section", "subsection", "division", "table_section", "form_section"}
# 本文の段落として出すもの
TEXT_CLASSES = {"announcement", "enactment", "preamble", "clause", "p", "revise_provisions", "text"}
# 出力しないもの
SKIP_CLASSES = {"front", "hl", "main_rules"}

unknown_classes: Counter = Counter()


def wareki_to_iso(s: str) -> str | None:
    m = WAREKI_RE.search(s.translate(Z2H))
    if not m:
        return None
    era, y, mo, d = m.groups()
    year = ERA[era] + (1 if y == "元" else int(y))
    return f"{year:04d}-{int(mo):02d}-{int(d):02d}"


def clean(s: str) -> str:
    s = s.replace("\xa0", " ").replace("\r", "")
    s = re.sub(r"[ \t\n]+", " ", s)
    return s.strip()


def inline_text(el: Tag, base_url: str) -> str:
    """段落内の文字列。画像は代替テキスト＋リンク、外部ファイルへのリンクは URL を残す."""
    parts: list[str] = []
    for node in el.descendants:
        if isinstance(node, NavigableString):
            if node.parent.name in ("script", "style", "rt", "rp"):
                continue
            parts.append(str(node))
        elif node.name == "img":
            src = node.get("src", "")
            alt = clean(node.get("alt", "")) or "画像"
            parts.append(f"![{alt}]({urljoin(base_url, src)})")
        elif node.name == "br":
            parts.append("\n")
        elif node.name == "a":
            href = node.get("href", "")
            m = re.search(r"fileDownloadAction\d*\('([^']+)'\)", node.get("onclick", ""))
            if m:  # 様式ファイル（RTF など）は JavaScript 経由のダウンロード
                parts.append(f" [ファイル]({urljoin(base_url, m.group(1))}) ")
            elif href and not href.startswith(("#", "javascript:")) and re.search(r"\.(pdf|docx?|xlsx?|jtd)$", href, re.I):
                parts.append(f" [{clean(node.get_text())} ファイル]({urljoin(base_url, href)}) ")
    text = "".join(parts)
    # ruby の親文字だけ残る（rt を除外済み）
    lines = [clean(x) for x in text.split("\n")]
    return "\n".join(x for x in lines if x)


def table_to_md(table: Tag, base_url: str) -> str:
    """表を Markdown の表にする。結合セルは崩れるので、結合が多い表は HTML のまま残す."""
    rows = []
    spans = 0
    for tr in table.find_all("tr"):
        cells = tr.find_all(["td", "th"], recursive=False)
        row = []
        for c in cells:
            if int(c.get("colspan", 1)) > 1 or int(c.get("rowspan", 1)) > 1:
                spans += 1
            row.append(inline_text(c, base_url).replace("\n", "<br>").replace("|", "｜"))
        if row:
            rows.append(row)
    while rows and not any(c.strip() for c in rows[0]):
        rows.pop(0)  # 空のヘッダ行
    if not rows:
        return ""
    if spans:
        # 構造を壊さないよう、余計な属性を落とした HTML の表として残す
        t = BeautifulSoup(str(table), "lxml").table
        for tag in t.find_all(True):
            keep = {k: v for k, v in tag.attrs.items() if k in ("colspan", "rowspan")}
            tag.attrs = keep
        for img in t.find_all("img"):
            img.replace_with("[画像]")
        html = str(t)
        html = re.sub(r"\s*\n\s*", "", html)
        return html
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    out = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * width]
    out += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(out)


def item_depth(cls: str) -> int | None:
    """号=1、その細分（ア → (ア) → a …）= li1→2, li2→3 …。号でなければ None."""
    if cls == "item":
        return 1
    m = re.fullmatch(r"li(\d+)", cls)
    if m:
        return int(m.group(1)) + 1
    m = re.fullmatch(r"margin-plus(\d+)", cls)  # 字下げされた段落
    if m:
        return int(m.group(1))
    return None


def convert_body(primary: Tag, base_url: str) -> tuple[list[str], dict]:
    out: list[str] = []
    head: dict = {}
    for eline in primary.select("div.eline"):
        kids = [k for k in eline.children if isinstance(k, Tag)]
        if not kids:
            continue
        el = kids[0]
        cls = (el.get("class") or [""])[0]

        if cls == "head":
            p = el.find("p")
            pc = (p.get("class") or [""])[0] if p else ""
            txt = inline_text(el, base_url)
            if pc not in head and not out:
                head[pc] = txt  # 冒頭の題名・公布日・番号はメタデータへ
            elif pc == "title-irregular":
                out.append("## " + txt)  # 末尾に収録された改正条例など
            else:
                out.append(txt)
            continue
        if cls in SKIP_CLASSES:
            continue

        # 目次の行（第1章 総則 (第1条―第4条) など）
        toc_p = el.find("p", class_=re.compile(r"^toc_item"))
        if cls == "toc":
            out.append("## 目次")
            continue
        if toc_p:
            lvl = {"chapter": 0, "section": 1, "subsection": 2, "division": 3}.get(
                toc_p["class"][0].split("-")[-1], 0)
            out.append("　" * lvl + inline_text(el, base_url))
            continue

        # 表は、どの種類の行の中にあっても表として出す
        tables = el.find_all("table")
        if tables:
            for t in tables:
                md = table_to_md(t, base_url)
                t.decompose()
                if md:
                    out.append(md)
            rest = inline_text(el, base_url)
            if rest:
                out.append(rest)
            continue

        # 条以外（附則の項など）に付いた見出し「(経過措置)」は別の行にする
        if cls != "article":
            tp = el.find("p", class_="title")
            if tp and clean(tp.get_text()):
                out.append("**" + clean(tp.get_text()).replace("(", "（").replace(")", "）") + "**")
                tp.decompose()

        depth = item_depth(cls)
        if cls == "article":
            title_p = el.find("p", class_="title")
            num = el.find("span", class_="num")
            heading = clean(num.get_text()) if num else ""
            if title_p:
                heading += clean(title_p.get_text()).replace("(", "（").replace(")", "）")
                title_p.decompose()
            if num:
                num.decompose()
            out.append(f"### {heading}" if heading else "###")
            body = inline_text(el, base_url)
            if body:
                out.append(body)
        elif depth is not None:
            out.append("　" * depth + inline_text(el, base_url))
        elif cls in TEXT_CLASSES:
            out.append(inline_text(el, base_url))
        elif cls in ("revise_record", "note"):
            out.append(f"<small>{inline_text(el, base_url)}</small>")
        elif cls == "s-head":  # 附則
            out.append("## " + inline_text(el, base_url).replace("(", "（").replace(")", "）"))
        elif cls in HEADING_CLASSES:
            txt = inline_text(el, base_url)
            m = re.match(r"^(\[ファイル\]\([^)]+\))\s*(.*)$", txt)
            if m:  # 「## 別記第1号様式 [ファイル](…)」の順にする
                txt = f"{m.group(2)} {m.group(1)}"
            out.append("## " + txt)
        elif cls in ("figure_frame", "xref_frame"):
            out.append(inline_text(el, base_url))
        else:
            unknown_classes[cls] += 1
            txt = inline_text(el, base_url)
            if txt:
                out.append(txt)
    return out, head


def parse_secondary(soup: BeautifulSoup) -> dict:
    info: dict = {}
    sec = soup.find("div", id="secondary")
    if not sec:
        return info
    areas = [clean(p.get_text()) for p in sec.find_all("p", class_="datenumber-area")]
    for a in areas:
        m = re.search(r"\((.+?)施行\)", a)
        if m:
            info["enforced"] = wareki_to_iso(m.group(1)) or m.group(1)
    taikei = [clean(s.get_text()) for s in sec.find_all("span", class_="taikei-item")]
    info["taikei"] = [[x.strip() for x in t.split("/")] for t in taikei]
    history = []
    shoshi = sec.find("div", class_="shoshi")
    if shoshi and shoshi.find("table"):
        for tr in shoshi.find("table").find_all("tr"):
            tds = [clean(td.get_text()) for td in tr.find_all("td")]
            if len(tds) >= 3:
                history.append({
                    "kind": "制定" if tds[0] == "◆" else "改正",
                    "date": wareki_to_iso(tds[1]) or tds[1],
                    "number": tds[2],
                })
    info["history"] = history
    return info


def convert_one(rid: str, catalog_item: dict, as_of: str | None, fetch_info: dict) -> str:
    path = RAW_HONBUN / f"{rid}.html"
    html = path.read_bytes().decode("utf-8", errors="replace")
    soup = BeautifulSoup(html, "lxml")
    url = f"{BASE}reiki_honbun/{rid}.html"
    primary = soup.find("div", id="primaryInner2") or soup.find("div", id="primary")
    lines, head = convert_body(primary, url)
    sec = parse_secondary(soup)

    title = clean(soup.title.get_text()) if soup.title else catalog_item.get("title", "")
    number = head.get("number") or catalog_item.get("number", "")
    m = TYPE_RE.match(number)
    fm = {
        "id": rid,
        "title": title,
        "type": m.group(1) if m else (number or None),
        "number": number,
        "promulgated": wareki_to_iso(head.get("date", "")) or head.get("date") or catalog_item.get("enacted"),
        "version_enforced": sec.get("enforced"),
        "last_revised": sec["history"][-1]["date"] if sec.get("history") and len(sec["history"]) > 1 else None,
        "taikei": sec.get("taikei") or catalog_item.get("taikei", []),
        "history": sec.get("history", []),
        "source": url,
        "as_of": as_of,
        "fetched_at": fetch_info.get("fetched_at"),
    }
    fm = {k: v for k, v in fm.items() if v not in (None, [], "")}
    front = yaml.safe_dump(fm, allow_unicode=True, sort_keys=False, width=1000)

    body = [f"# {title}"]
    meta_line = " ".join(x for x in [head.get("date"), head.get("number")] if x)
    if meta_line:
        body.append(meta_line)
    body += lines
    return f"---\n{front}---\n\n" + "\n\n".join(body) + "\n"


def write_taikei_index(catalog: dict, metas: dict[str, dict]):
    tree: dict = {}
    for rid, item in catalog["items"].items():
        if rid not in metas:
            continue
        for path in metas[rid].get("taikei") or [["(体系なし)"]]:
            node = tree
            for p in path:
                node = node.setdefault(p, {})
            node.setdefault("__items__", []).append((rid, metas[rid]["title"], metas[rid].get("number", "")))

    out = [f"# 和歌山県例規集 体系目次", "", f"内容現在 {catalog.get('as_of')}　／　{len(metas)} 件", ""]

    def walk(node, depth):
        for k, v in node.items():
            if k == "__items__":
                continue
            out.append("#" * min(depth + 1, 6) + " " + k)
            out.append("")
            for rid, t, n in v.get("__items__", []):
                out.append(f"- [{t}]({rid}.md)　{n}")
            if v.get("__items__"):
                out.append("")
            walk(v, depth + 1)

    walk(tree, 1)
    (DATA / "_index_taikei.md").write_text("\n".join(out) + "\n", "utf-8")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--id", action="append", help="指定IDだけ変換")
    args = ap.parse_args()

    catalog = json.loads(CATALOG.read_text("utf-8"))
    fetch_log = json.loads(FETCH_LOG.read_text("utf-8")) if FETCH_LOG.exists() else {}
    DATA.mkdir(exist_ok=True)
    ids = args.id or sorted(p.stem for p in RAW_HONBUN.glob("*.html"))
    metas = {}
    errors = 0
    for rid in ids:
        try:
            md = convert_one(rid, catalog["items"].get(rid, {}), catalog.get("as_of"),
                             fetch_log.get(f"reiki_honbun/{rid}.html", {}))
        except Exception as e:  # 1件の失敗で全体を止めない
            errors += 1
            print(f"  ! {rid}: {e!r}", file=sys.stderr)
            continue
        (DATA / f"{rid}.md").write_text(md, "utf-8")
        fm = yaml.safe_load(md.split("---\n", 2)[1])
        metas[rid] = fm
    if not args.id:
        write_taikei_index(catalog, metas)
    print(f"変換: {len(metas)} 件, 失敗: {errors} 件")
    if unknown_classes:
        print("未対応の行クラス（本文テキストとして出力）:", dict(unknown_classes.most_common(20)))


if __name__ == "__main__":
    main()
