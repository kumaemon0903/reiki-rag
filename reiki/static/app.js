"use strict";

const $ = (s) => document.querySelector(s);
const thread = $("#thread");
const form = $("#form");
const input = $("#q");
const sendBtn = $("#send");
const sourceList = $("#sources");
const sourcesNote = $("#sources-note");

const turns = []; // { el, sources, cited }
let busy = false;

// ---------- 表示用の小道具 ----------
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

/** LLM の回答（簡単な Markdown）を HTML にする。[n] は資料へのボタンにする */
function renderAnswer(text) {
  const lines = text.replace(/\r/g, "").split("\n");
  let html = "";
  let inList = false;
  for (let raw of lines) {
    const line = raw.trim();
    const item = line.match(/^(?:[-・*]|\d+[.)．])\s*(.*)$/);
    if (item && line.length > 1) {
      if (!inList) { html += "<ul>"; inList = true; }
      html += `<li>${inline(item[1])}</li>`;
      continue;
    }
    if (inList) { html += "</ul>"; inList = false; }
    if (line) html += `<p>${inline(line)}</p>`;
  }
  if (inList) html += "</ul>";
  return html;
}
function inline(s) {
  return esc(s)
    .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
    .replace(/\[(\d{1,2})\]/g, (_, n) => `<button type="button" class="cite" data-no="${n}">${n}</button>`);
}

/** 例規本文の HTML（表など）を、許可したタグだけ残して表示する */
const ALLOWED = new Set(["TABLE", "TBODY", "THEAD", "TR", "TD", "TH", "BR", "SMALL"]);
function sanitize(html) {
  const doc = new DOMParser().parseFromString(`<div>${html}</div>`, "text/html");
  const walk = (node) => {
    for (const child of [...node.childNodes]) {
      if (child.nodeType === Node.ELEMENT_NODE) {
        if (!ALLOWED.has(child.tagName)) {
          child.replaceWith(document.createTextNode(child.textContent));
          continue;
        }
        for (const a of [...child.attributes]) {
          if (!["colspan", "rowspan"].includes(a.name)) child.removeAttribute(a.name);
        }
        walk(child);
      }
    }
  };
  const root = doc.body.firstChild;
  walk(root);
  return root.innerHTML;
}
function mdToViewerHtml(md) {
  // 画像・リンクは文字だけ、それ以外は改行を保って表示
  const s = md.replace(/!\[[^\]]*\]\([^)]*\)/g, "［画像］").replace(/\[([^\]]*)\]\([^)]*\)/g, "$1");
  return s.split("\n\n").map((b) => (b.startsWith("<table") ? sanitize(b) : `<div class="txt">${sanitize(esc(b).replace(/&lt;(\/?small)&gt;/g, "<$1>"))}</div>`)).join("");
}

// ---------- 資料パネル ----------
function showSources(turn) {
  turns.forEach((t) => t.el.classList.toggle("selected", t === turn));
  sourceList.innerHTML = "";
  if (!turn || !turn.sources.length) {
    sourcesNote.textContent = turn ? "関係しそうな条文が見つかりませんでした。" : "質問すると、ここに検索で見つかった条文が表示されます。";
    return;
  }
  const cited = new Set(turn.cited || []);
  sourcesNote.textContent = turn.cited
    ? `「${turn.question.slice(0, 30)}」の資料 ${turn.sources.length} 件（回答で使ったもの ${cited.size} 件）`
    : `「${turn.question.slice(0, 30)}」の資料 ${turn.sources.length} 件`;
  for (const s of turn.sources) {
    const li = document.createElement("li");
    li.className = "source" + (turn.cited ? (cited.has(s.no) ? " cited" : " unused") : "");
    li.id = `src-${s.no}`;
    li.innerHTML = `
      <div class="source-top">
        <span class="no">${s.no}</span>
        <div>
          <div class="title">${esc(s.title)}<span class="badge">${esc(s.number || "")}</span>${s.via === "参照" ? '<span class="badge">参照先</span>' : ""}</div>
          ${s.heading ? `<div class="heading">${esc(s.heading)}</div>` : ""}
          ${s.path ? `<div class="path">${esc(s.path)}</div>` : ""}
        </div>
      </div>
      <details><summary>AI に渡した本文を見る</summary><pre></pre></details>
      <div class="links">
        <button type="button" class="open-full">例規の全文</button>
        <a href="${esc(s.url)}" target="_blank" rel="noopener">県のサイトで原文 ↗</a>
      </div>`;
    li.querySelector("pre").textContent = s.text;
    li.querySelector(".open-full").addEventListener("click", () => openViewer(s));
    sourceList.appendChild(li);
  }
}

function flashSource(no) {
  const el = document.getElementById(`src-${no}`);
  if (!el) return;
  el.scrollIntoView({ behavior: "smooth", block: "center" });
  el.classList.add("flash");
  el.querySelector("details").open = true;
  setTimeout(() => el.classList.remove("flash"), 1600);
}

// ---------- 全文ビューア ----------
const viewer = $("#viewer");
$("#viewer-close").addEventListener("click", () => viewer.close());
viewer.addEventListener("click", (e) => { if (e.target === viewer) viewer.close(); });

async function openViewer(src) {
  $("#viewer-title").textContent = src.title;
  $("#viewer-link").href = src.url;
  const body = $("#viewer-body");
  body.innerHTML = "<p class='sub'>読み込み中…</p>";
  viewer.showModal();
  const res = await fetch(`/api/article/${encodeURIComponent(src.ordinance_id)}`);
  if (!res.ok) { body.textContent = "読み込めませんでした。"; return; }
  const data = await res.json();
  let lastPath = null;
  let focusEl = null;
  body.innerHTML = "";
  for (const c of data.chunks) {
    if (c.path && c.path !== lastPath && c.kind === "article") {
      const d = document.createElement("div");
      d.className = "div-head";
      d.textContent = c.path;
      body.appendChild(d);
      lastPath = c.path;
    }
    const sec = document.createElement("section");
    if (c.heading) {
      const h = document.createElement("h4");
      h.textContent = c.heading;
      sec.appendChild(h);
    }
    const t = document.createElement("div");
    t.innerHTML = mdToViewerHtml(c.text);
    sec.appendChild(t);
    if (!focusEl && c.heading && c.heading === src.heading) { sec.classList.add("focus"); focusEl = sec; }
    body.appendChild(sec);
  }
  if (focusEl) focusEl.scrollIntoView({ block: "center" });
}

// ---------- 質問する ----------
async function ask(question) {
  if (busy) return;
  busy = true;
  sendBtn.disabled = true;
  $("#welcome")?.remove();

  const el = document.createElement("div");
  el.className = "turn";
  el.innerHTML = `<div class="question"></div>
    <div class="answer"><div class="progress">条文を検索しています…</div><div class="body"></div><div class="extra"></div></div>`;
  el.querySelector(".question").textContent = question;
  thread.appendChild(el);
  el.scrollIntoView({ behavior: "smooth", block: "end" });

  const turn = { el, question, sources: [], cited: null };
  turns.push(turn);
  el.querySelector(".answer").addEventListener("click", (e) => {
    const b = e.target.closest(".cite");
    if (turn !== turns.find((t) => t.el.classList.contains("selected"))) showSources(turn);
    if (b) flashSource(Number(b.dataset.no));
  });

  const progress = el.querySelector(".progress");
  const body = el.querySelector(".body");
  const extra = el.querySelector(".extra");
  let text = "";

  try {
    const res = await fetch("/api/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question }),
    });
    if (!res.ok) throw new Error(`サーバーのエラー（HTTP ${res.status}）`);
    const reader = res.body.getReader();
    const dec = new TextDecoder();
    let buf = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let i;
      while ((i = buf.indexOf("\n\n")) >= 0) {
        const chunk = buf.slice(0, i);
        buf = buf.slice(i + 2);
        if (!chunk.startsWith("data: ")) continue;
        const ev = JSON.parse(chunk.slice(6));
        if (ev.type === "sources") {
          turn.sources = ev.sources;
          showSources(turn);
          progress.textContent = `${ev.sources.length} 件の条文をもとに回答を書いています…`;
        } else if (ev.type === "token") {
          text += ev.text;
          body.innerHTML = renderAnswer(text.replace(/^[\s\S]*<\/think>/, ""));
        } else if (ev.type === "done") {
          progress.remove();
          body.innerHTML = renderAnswer(ev.answer);
          turn.cited = ev.cited;
          showSources(turn);
          let html = "";
          if (ev.problems.length) {
            html += `<div class="warn"><strong>⚠ 確認が必要な点</strong><ul>${ev.problems.map((p) => `<li>${esc(p)}</li>`).join("")}</ul></div>`;
          }
          const t = ev.timings;
          html += `<div class="meta">検索 ${(t.rewrite + t.search).toFixed(1)} 秒・回答 ${t.answer.toFixed(1)} 秒・${esc(ev.model)}</div>`;
          extra.innerHTML = html;
        } else if (ev.type === "error") {
          throw new Error(ev.message);
        }
      }
    }
  } catch (err) {
    progress?.remove();
    el.querySelector(".answer").classList.add("error");
    body.textContent = `エラー: ${err.message}`;
  } finally {
    busy = false;
    sendBtn.disabled = false;
    input.focus();
  }
}

form.addEventListener("submit", (e) => {
  e.preventDefault();
  const q = input.value.trim();
  if (!q) return;
  input.value = "";
  ask(q);
});
input.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    form.requestSubmit();
  }
});
document.querySelectorAll("#examples button").forEach((b) => b.addEventListener("click", () => ask(b.textContent)));

// ---------- 状態表示 ----------
(async () => {
  try {
    const st = await (await fetch("/api/status")).json();
    $("#meta").textContent = `内容現在 ${st.as_of}　／　${st.ordinances.toLocaleString()} 件の例規`;
    $("#disclaimer").textContent = `※ ${st.disclaimer} 法的な助言ではありません。`;
    const box = $("#status");
    if (!st.ollama.ok) {
      box.classList.add("bad");
      $("#status-text").textContent = "Ollama に接続できません";
      box.title = "ollama serve を起動してください";
    } else if (!st.ollama.has_model) {
      box.classList.add("bad");
      $("#status-text").textContent = `モデル ${st.model} がありません`;
      box.title = `ollama pull ${st.model} を実行してください`;
    } else {
      box.classList.add("ok");
      $("#status-text").textContent = st.model;
    }
  } catch {
    $("#meta").textContent = "サーバーに接続できません";
  }
})();
