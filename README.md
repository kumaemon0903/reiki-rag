# 和歌山県例規集 データ収集

[和歌山県例規集](https://www.pref.wakayama.lg.jp/prefg/010100/reiki/reiki_menu.html)（Reiki-Base インターネット版）を取得し、RAG 用の Markdown にするツールです。

## 構成

```
raw/                 取得したそのままの HTML（原本。変換し直すときはここから）
  index/             体系目次・五十音目次
  honbun/            例規本文（k501RG########.html）
  fetch_log.json     各ページの ETag / Last-Modified / SHA-256 / 取得日時
catalog.json         例規の一覧（ID・題名・種別番号・体系・五十音）
data/                Markdown（主なデータ。1例規 = 1ファイル、フラット）
  k501RG00000521.md
  _index_taikei.md   体系別の目次（自動生成）
index/
  reiki.db           検索用 SQLite（例規・チャンク・全文検索・ベクトル）
reiki/
  crawl.py           クローラ
  convert.py         HTML → Markdown 変換
  build_index.py     Markdown → SQLite（条単位のチャンク、全文検索、ベクトル）
  search.py          ハイブリッド検索
  textutil.py        検索用の文字列処理（bigram など）
  llm.py             Ollama の呼び出し
  answer.py          質問 → 検索 → 回答（コマンドライン）
  web.py             ウェブ画面のサーバー（FastAPI）
  static/            ウェブ画面（HTML / CSS / JS）
  evaluate.py        回答の正確性の評価
eval/
  questions.json     評価用の質問と正解（例規・条・必要な語句）
  results/           評価結果（JSON と、回答の全文つきの Markdown）
```

## 使い方

このリポジトリには `index/reiki.db`（約240MB、GitHub の上限を超える）を含めていません。
取得済みの raw/ と data/ は入っているので、取得と変換は飛ばして `build_index` から始められます。


```bash
uv venv .venv --python 3.12
VIRTUAL_ENV=.venv uv pip install torch sentence-transformers "transformers>=4.48" sqlite-vec requests beautifulsoup4 lxml pyyaml numpy fastapi uvicorn
source .venv/bin/activate

python3 -m reiki.crawl index              # 目次を巡回して catalog.json を作る（約7分）
python3 -m reiki.crawl honbun --limit 20  # 試運転：本文を20件だけ取得
python3 -m reiki.crawl honbun             # 本文を全件取得（1.5秒間隔）
python3 -m reiki.convert                  # data/ に Markdown を出力
python3 -m reiki.build_index              # index/reiki.db を作る（GPU で約4分）
python3 -m reiki.search "県営住宅に入れる人の条件は？"
```

## 質問に答える（Ollama）

```bash
ollama serve &                     # 起動していなければ
ollama pull qwen3:4b-instruct      # 約2.5GB
python3 -m reiki.answer "県営住宅に入れる人の条件は？"
python3 -m reiki.answer            # 対話モード（モデルの読み込みが1回で済む）
```

### ウェブ画面

```bash
VIRTUAL_ENV=.venv uv pip install fastapi uvicorn   # 初回だけ
python3 -m reiki.web                 # http://127.0.0.1:8000 を開く
python3 -m reiki.web --host 0.0.0.0  # 同じネットワークの別の端末から使う場合
```

- 回答は書かれた順に少しずつ表示されます。
- 右側（スマートフォンでは下）に、AI に渡した条文が並びます。回答で使った条文には左に青い線が付きます。
- 回答中の番号（例: `6`）を押すと、その条文が強調されます。
- 「例規の全文」で例規全体を表示し、該当する条の位置に移動します。「県のサイトで原文」で県の例規集を開きます。
- 回答は1件ずつ作ります（1台の PC で使う前提）。

API: `GET /api/status`、`POST /api/ask {"question": "…"}`（Server-Sent Events）、`GET /api/article/{例規ID}`

### 環境変数

| 環境変数 | 既定 | 内容 |
|---|---|---|
| `REIKI_LLM_MODEL` | `qwen3:4b-instruct` | 回答に使うモデル |
| `REIKI_CPU=1` | – | LLM を CPU だけで動かす |
| `REIKI_EMBED_CPU=1` | – | 埋め込み（質問のベクトル化）を CPU で行う |
| `REIKI_NUM_CTX` | `8192` | LLM の文脈長 |

処理の流れ（小さいモデルでも動くよう、LLM の仕事は2つだけ）:

1. 言い換え辞書（`answer.py` の `SYNONYMS`）と LLM で、質問を法令用語の検索語にする
2. ハイブリッド検索で上位6件 ＋ その条文が参照している同じ例規の条（2件まで）を集める。長い資料は検索語の周りを切り出し、合計5,000字以内にする
3. LLM が資料だけを根拠に回答を書く（根拠の番号 [n] 付き）
4. 回答を照合する：存在しない資料番号、資料に無い「」引用、資料にも質問にも無い語を「確認が必要な点」として表示する

**モデルの比較（この PC、5問で試した結果）**

| モデル | GPU での回答 | CPU のみでの回答 | 所見 |
|---|---|---|---|
| qwen3:1.7b | 3〜4秒 | 13〜36秒 | 資料を並べがち。資料に無いことを書くことがある |
| qwen3:4b-instruct | 1〜4秒 | 15〜17秒 | 要点をまとめられる。資料に無いときは「分かりません」と答える |
| qwen3:4b（考える版） | 約20秒 | – | 正確だが遅い。Ollama 0.11.4 では思考が本文に混ざる |

## 回答の正確性の評価

`eval/questions.json` の28問（基本6・数値10・言い換え9・範囲外3）を解かせて採点します。
正解はすべて data/ の条文を読んで作りました。

```bash
.venv/bin/python -m reiki.evaluate                    # 既定モデル
.venv/bin/python -m reiki.evaluate --model qwen3:1.7b
.venv/bin/python -m reiki.evaluate --retrieval-only   # 検索だけ（速い）
.venv/bin/python -m reiki.evaluate --regrade eval/results/○○.json   # 正解を直したあと採点だけやり直す
```

合格の条件（すべて満たすこと）:

- **検索**: 正解の条文が AI に渡した資料に入っている
- **語句**: `must` の各組から1つ以上が回答にあり、`forbid`（誤りの値）が無い
- **判断**: 範囲外の質問には「分かりません」と答え、それ以外では答えている
- **矛盾なし**: 答えたうえで「分かりません」とも書いていない
- **例規名**: 資料に無い例規の名前を書いていない（例規集の題名1,430件と照合）

語句の照合なので、言い回しの誤りや論理の誤りは見落とすことがあります。
結果の Markdown に回答の全文があるので、合格した問も目で確かめてください。
GPU が 8GB の場合は、ウェブ画面を止めてから実行してください（埋め込みモデルと LLM で GPU のメモリが足りなくなります）。

2026-12-23 の結果（GPU、言い換えあり）:

| | qwen3:4b-instruct | qwen3:1.7b |
|---|---|---|
| 合格 | 79%（22/28） | 54%（15/28） |
| 検索で正解の条文が入った | 92% | 84% |
| 矛盾 | 0% | 11% |
| 資料に無い例規名 | 0% | 11% |
| 1問の時間 | 3.5秒 | 3.1秒 |

## 検索の仕組み

- **チャンク**：原則1条を1チャンクにしています。附則・別表・様式は見出しごと、2,000字を超えるものは段落（表は行）で分割します。目次は入れていません。
- **全文検索**：SQLite FTS5。日本語は2文字ずつ区切った bigram で索引しているので、2文字の語（「知事」など）も検索できます。質問文からは漢字・カタカナの連なりを検索語として取り出します。
- **ベクトル検索**：[cl-nagoya/ruri-v3-310m](https://huggingface.co/cl-nagoya/ruri-v3-310m)（768次元）を sqlite-vec に保存しています。埋め込む文には「例規名 > 章 > 第○条（見出し）」を先頭に付けています。
- **合成**：2つの結果を RRF で合成します。附則（0.6倍）・別表（0.8倍）は少し順位を下げています。

2回目以降の `honbun` は条件付き取得（ETag / Last-Modified）になり、変更されたページだけを取り直します。
途中で止めても、もう一度実行すれば続きから再開できます。

## Markdown の形式

```markdown
---
id: k501RG00000521
title: 和歌山県愛の基金の設置、管理及び処分に関する条例
type: 条例
number: 条例第2号
promulgated: '1973-03-30'
taikei:
- [第5編 福祉, 第8章 その他の福祉]
history: [...]
source: https://www.pref.wakayama.lg.jp/prefg/010100/reiki/reiki_honbun/k501RG00000521.html
as_of: 令和8年4月1日
---

# 和歌山県愛の基金の設置、管理及び処分に関する条例

### 第1条（設置）

社会福祉の増進に資するため…

## 附則
```

- `version_enforced` は、収録されている版（最新の改正後）の施行日です。
- 章・節・款・附則・別表・様式は `##`、条は `###` の見出しにしています。
- 項は本文の段落、号は全角スペースで字下げした段落です。
- 改正履歴の注記（`(平14条例41・改称)`）は `<small>` で残しています。
- 結合セルのある表は、崩れないように HTML の表のまま残しています。

## 注意

- 例規は著作権法第13条により著作権の目的とならない著作物ですが、サイトへの負荷を避けるため間隔をあけて取得しています。
- 内容はサイトの「内容現在」日時点のものです。正式な内容は県の公報などで確認してください。
