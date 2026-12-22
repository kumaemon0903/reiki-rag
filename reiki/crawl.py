"""和歌山県例規集（Reiki-Base インターネット版）のクローラ.

1. 目次（体系・五十音）を巡回して例規の一覧 catalog.json を作る
2. 各例規の本文HTMLを raw/honbun/ に保存する

- 間隔は既定 1.5 秒（--interval で変更）
- 2回目以降は ETag / Last-Modified による条件付き取得で、変更のあったページだけ取り直す
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

import warnings

import requests
from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

BASE = "https://www.pref.wakayama.lg.jp/prefg/010100/reiki/"
TAIKEI_TOP = BASE + "reiki_taikei/taikei_default.html"
KANA_TOP = BASE + "reiki_kana/kana_default.html"
USER_AGENT = "wakayama-reiki-rag-crawler/0.1 (+personal research; low rate)"

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "raw"
RAW_INDEX = RAW / "index"
RAW_HONBUN = RAW / "honbun"
FETCH_LOG = RAW / "fetch_log.json"
CATALOG = ROOT / "catalog.json"

HONBUN_RE = re.compile(r"reiki_honbun/(k\d+RG\d+)\.html")


def text_of(el) -> str:
    """要素の文字列を取り出し、空白を整える（tk-space などの字間調整を潰す）."""
    s = el.get_text("", strip=False)
    s = s.replace("\xa0", " ")
    return re.sub(r"\s+", " ", s).strip()


class Fetcher:
    def __init__(self, interval: float):
        self.interval = interval
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self._last = 0.0
        self.log: dict = json.loads(FETCH_LOG.read_text("utf-8")) if FETCH_LOG.exists() else {}

    def _wait(self):
        dt = time.monotonic() - self._last
        if dt < self.interval:
            time.sleep(self.interval - dt)
        self._last = time.monotonic()

    def get(self, url: str, dest: Path, conditional: bool = True) -> tuple[str, bytes | None]:
        """url を取得して dest に保存する.

        戻り値: (status, body)  status は "new" / "changed" / "unchanged" / "missing"
        """
        key = url[len(BASE):]
        prev = self.log.get(key, {})
        headers = {}
        if conditional and dest.exists():
            if prev.get("etag"):
                headers["If-None-Match"] = prev["etag"]
            if prev.get("last_modified"):
                headers["If-Modified-Since"] = prev["last_modified"]

        for attempt in range(4):
            self._wait()
            try:
                r = self.session.get(url, headers=headers, timeout=30)
            except requests.RequestException as e:
                print(f"  ! {url}: {e} (retry {attempt + 1})", file=sys.stderr)
                time.sleep(5 * (attempt + 1))
                continue
            if r.status_code >= 500:
                print(f"  ! {url}: HTTP {r.status_code} (retry {attempt + 1})", file=sys.stderr)
                time.sleep(5 * (attempt + 1))
                continue
            break
        else:
            raise RuntimeError(f"failed to fetch {url}")

        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if r.status_code == 304:
            prev["checked_at"] = now
            self.log[key] = prev
            return "unchanged", dest.read_bytes()
        # 存在しないページはサイト共通のエラーページ（HTTP 200 の場合もある）になる
        if r.status_code == 404 or "<title>エラー | 和歌山県</title>" in r.text[:3000]:
            return "missing", None
        r.raise_for_status()

        body = r.content
        digest = hashlib.sha256(body).hexdigest()
        status = "new" if not dest.exists() else ("unchanged" if prev.get("sha256") == digest else "changed")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if status != "unchanged":
            dest.write_bytes(body)
        self.log[key] = {
            "etag": r.headers.get("ETag"),
            "last_modified": r.headers.get("Last-Modified"),
            "sha256": digest,
            "fetched_at": now if status != "unchanged" else prev.get("fetched_at", now),
            "checked_at": now,
        }
        return status, body

    def save_log(self):
        FETCH_LOG.parent.mkdir(parents=True, exist_ok=True)
        FETCH_LOG.write_text(json.dumps(self.log, ensure_ascii=False, indent=1, sort_keys=True), "utf-8")


def parse_list_table(html: str) -> list[dict]:
    """目次ページの例規一覧の表（例規名称 | 制定年月日 | 種別番号）を読む."""
    soup = BeautifulSoup(html, "lxml")
    table = soup.find("table", id="scrollable01")
    rows = []
    if not table:
        return rows
    for tr in table.find_all("tr"):
        a = tr.find("a", href=HONBUN_RE)
        if not a:
            continue
        tds = tr.find_all("td")
        rid = HONBUN_RE.search(a["href"]).group(1)
        rows.append({
            "id": rid,
            "title": text_of(a),
            "enacted": text_of(tds[1]).lstrip("◆◇") if len(tds) > 1 else "",
            "number": text_of(tds[2]) if len(tds) > 2 else "",
        })
    return rows


def parse_as_of(html: str) -> str | None:
    m = re.search(r"内容現在\s*([^<&]+?)\s*(?:&|<)", html)
    return m.group(1).strip() if m else None


def crawl_index(f: Fetcher) -> dict:
    catalog: dict[str, dict] = {}

    # --- 体系目次 ---
    _, body = f.get(TAIKEI_TOP, RAW_INDEX / "taikei_default.html", conditional=False)
    html = body.decode("utf-8")
    as_of = parse_as_of(html)
    soup = BeautifulSoup(html, "lxml")
    nav = soup.find("ul", id="navigation")
    nodes = []  # (page_id, [編, 章, 節] の名前のパス)

    def walk(ul, path):
        for li in ul.find_all("li", recursive=False):
            a = li.find("a", recursive=False)
            if not a:
                continue
            name = text_of(a)
            cur = path + [name]
            nodes.append((a["href"], cur))
            child = li.find("ul", recursive=False)
            if child:
                walk(child, cur)

    walk(nav, [])
    print(f"体系: {len(nodes)} ページ")
    for i, (href, path) in enumerate(nodes, 1):
        url = urljoin(TAIKEI_TOP, href)
        _, body = f.get(url, RAW_INDEX / "taikei" / href, conditional=False)
        if body is None:
            continue
        for row in parse_list_table(body.decode("utf-8")):
            ent = catalog.setdefault(row["id"], {**row, "taikei": [], "kana": []})
            if path not in ent["taikei"]:
                ent["taikei"].append(path)
        print(f"  [{i}/{len(nodes)}] {' / '.join(path)}  累計 {len(catalog)} 件")

    # --- 五十音目次 ---
    _, body = f.get(KANA_TOP, RAW_INDEX / "kana_default.html", conditional=False)
    soup = BeautifulSoup(body.decode("utf-8"), "lxml")
    kana_links = sorted({(a["href"], text_of(a)) for a in soup.find_all("a", href=re.compile(r"^r_50_\w+\.html$"))})
    print(f"五十音: {len(kana_links)} ページ")
    for href, kana in kana_links:
        url = urljoin(KANA_TOP, href)
        _, body = f.get(url, RAW_INDEX / "kana" / href, conditional=False)
        if body is None:
            continue
        n_new = 0
        for row in parse_list_table(body.decode("utf-8")):
            if row["id"] not in catalog:
                n_new += 1
            ent = catalog.setdefault(row["id"], {**row, "taikei": [], "kana": []})
            if kana not in ent["kana"]:
                ent["kana"].append(kana)
        print(f"  {kana}: 体系に無い例規 {n_new} 件")

    # 親の体系ページ（編・章）には子の例規も並ぶので、一番深いパスだけ残す
    for ent in catalog.values():
        paths = ent["taikei"]
        ent["taikei"] = [p for p in paths if not any(len(q) > len(p) and q[:len(p)] == p for q in paths)]

    f.save_log()
    return {
        "source": BASE + "reiki_menu.html",
        "as_of": as_of,
        "crawled_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "count": len(catalog),
        "items": dict(sorted(catalog.items())),
    }


def crawl_honbun(f: Fetcher, catalog: dict, limit: int | None, only: list[str] | None):
    ids = only or list(catalog["items"])
    if limit:
        ids = ids[:limit]
    stats = {"new": 0, "changed": 0, "unchanged": 0, "missing": 0}
    for i, rid in enumerate(ids, 1):
        url = f"{BASE}reiki_honbun/{rid}.html"
        status, _ = f.get(url, RAW_HONBUN / f"{rid}.html")
        stats[status] += 1
        if status != "unchanged" or i % 50 == 0:
            title = catalog["items"].get(rid, {}).get("title", "")
            print(f"  [{i}/{len(ids)}] {status:9s} {rid} {title}")
        if i % 50 == 0:
            f.save_log()  # 途中で止めても再開できるように
    f.save_log()
    print("本文:", stats)


def main():
    sys.stdout.reconfigure(line_buffering=True)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("step", choices=["index", "honbun", "all"], help="index=目次だけ / honbun=本文だけ / all=両方")
    ap.add_argument("--interval", type=float, default=1.5, help="リクエスト間隔（秒）")
    ap.add_argument("--limit", type=int, help="本文を先頭から N 件だけ取得（試運転用）")
    ap.add_argument("--id", action="append", help="指定した例規IDだけ取得（複数可）")
    args = ap.parse_args()

    f = Fetcher(args.interval)
    if args.step in ("index", "all"):
        catalog = crawl_index(f)
        CATALOG.write_text(json.dumps(catalog, ensure_ascii=False, indent=1), "utf-8")
        print(f"catalog.json: {catalog['count']} 件（内容現在 {catalog['as_of']}）")
    if args.step in ("honbun", "all"):
        catalog = json.loads(CATALOG.read_text("utf-8"))
        crawl_honbun(f, catalog, args.limit, args.id)


if __name__ == "__main__":
    main()
