"""Build a lightweight multi-platform HTML dashboard for knowledge-hub.

Pure Python 3.13 standard library (no Jinja2 required).
- Scans notes/*.md (skipping files prefixed with '_' like _索引看板.md).
- Keeps external transcripts in transcripts/ (never embeds 20k-word transcripts).
- Supports filtering by platform, status, tag, and full-text search.
- Includes one-click WeChat-friendly HTML copy on every card.
"""

from __future__ import annotations

import html
import json
import pathlib
import re
import sys
from datetime import datetime
from typing import Any

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR = pathlib.Path(__file__).resolve().parent.parent
NOTES_DIR = BASE_DIR / "notes"
HTML_DIR = BASE_DIR / "html"
OUT_HTML = HTML_DIR / "index.html"


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    m = re.match(r"^---\s*\r?\n(.*?)\r?\n---\s*\r?\n(.*)$", text, re.S)
    if not m:
        return {}, text
    raw_fm, body = m.group(1), m.group(2)
    meta: dict[str, Any] = {}
    for line in raw_fm.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k = k.strip()
        v = v.strip()
        if v.startswith("[") and v.endswith("]"):
            try:
                meta[k] = json.loads(v.replace("'", '"'))
            except Exception:
                meta[k] = [x.strip().strip("\"'") for x in v[1:-1].split(",") if x.strip()]
        else:
            meta[k] = v.strip("\"'")
    return meta, body


def _inline_fmt(text: str) -> str:
    """Format inline code, links, bold, and italic safely."""
    placeholders: list[str] = []

    def stash(html_frag: str) -> str:
        idx = len(placeholders)
        placeholders.append(html_frag)
        return f"\x00PH{idx}\x00"

    def code_repl(m: re.Match[str]) -> str:
        return stash(f"<code>{html.escape(m.group(1))}</code>")

    s = re.sub(r"`([^`]+)`", code_repl, text)

    def link_repl(m: re.Match[str]) -> str:
        label = html.escape(m.group(1))
        url = m.group(2).strip()
        if not re.match(r"^(https?://|\.\./|\./|/|#)", url, re.I):
            return f"{label} ({html.escape(url)})"
        attrs = ' target="_blank" rel="noopener"' if url.startswith(("http://", "https://")) else ""
        return stash(f'<a href="{html.escape(url, quote=True)}"{attrs}>{label}</a>')

    s = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", link_repl, s)
    s = html.escape(s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", s)

    for idx, frag in enumerate(placeholders):
        s = s.replace(f"\x00PH{idx}\x00", frag)
    return s


def md_to_html(md_text: str) -> str:
    """Convert Markdown to clean HTML supporting headings, quotes, code fences, tables, lists, links, and details."""
    lines = md_text.splitlines()
    out: list[str] = []
    list_stack: list[str] = []
    in_table = False
    in_code = False
    code_buf: list[str] = []
    in_quote = False
    quote_buf: list[str] = []

    def close_lists(target_depth: int = 0) -> None:
        while len(list_stack) > target_depth:
            out.append(f"</{list_stack.pop()}>")

    def close_table() -> None:
        nonlocal in_table
        if in_table:
            out.append("</tbody></table>")
            in_table = False

    def close_quote() -> None:
        nonlocal in_quote, quote_buf
        if in_quote:
            out.append("<blockquote>" + "<br />".join(_inline_fmt(q) for q in quote_buf) + "</blockquote>")
            in_quote = False
            quote_buf = []

    for line in lines:
        stripped = line.strip()

        if stripped.startswith("```"):
            close_lists()
            close_table()
            close_quote()
            if not in_code:
                in_code = True
                code_buf = []
            else:
                out.append("<pre><code>" + html.escape("\n".join(code_buf)) + "</code></pre>")
                in_code = False
                code_buf = []
            continue

        if in_code:
            code_buf.append(line)
            continue

        if re.match(r"^<(details|summary|/details|/summary)(\s|>|$)", stripped, re.I):
            close_lists()
            close_table()
            close_quote()
            if stripped.lower().startswith("<details"):
                out.append('<details class="transcript-fold">')
            else:
                out.append(stripped)
            continue

        if stripped == "---" or stripped == "***":
            close_lists()
            close_table()
            close_quote()
            out.append("<hr />")
            continue

        if stripped.startswith(">"):
            close_lists()
            close_table()
            in_quote = True
            quote_buf.append(re.sub(r"^>\s?", "", stripped))
            continue
        elif in_quote:
            close_quote()

        if stripped.startswith("|") and stripped.endswith("|"):
            close_lists()
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if all(set(c) <= {"-", ":", " "} for c in cells):
                continue
            if not in_table:
                out.append("<table><thead><tr>" + "".join(f"<th>{_inline_fmt(c)}</th>" for c in cells) + "</tr></thead><tbody>")
                in_table = True
            else:
                out.append("<tr>" + "".join(f"<td>{_inline_fmt(c)}</td>" for c in cells) + "</tr>")
            continue
        elif in_table:
            close_table()

        h_m = re.match(r"^(#{2,4})\s+(.*)$", stripped)
        if h_m:
            close_lists()
            level = min(len(h_m.group(1)) + 1, 5)
            out.append(f"<h{level}>{_inline_fmt(h_m.group(2))}</h{level}>")
            continue

        list_m = re.match(r"^(\s*)(-|\*|\d+\.)\s+(.*)$", line)
        if list_m:
            indent = len(list_m.group(1).replace("\t", "  "))
            depth = min(indent // 2 + 1, 3)
            tag = "ol" if list_m.group(2).endswith(".") else "ul"
            item_txt = list_m.group(3)
            item_txt = re.sub(r"^\[ \]\s*", "☐ ", item_txt)
            item_txt = re.sub(r"^\[x\]\s*", "☑ ", item_txt, flags=re.I)

            if len(list_stack) > depth:
                close_lists(depth)
            while len(list_stack) < depth:
                out.append(f"<{tag}>")
                list_stack.append(tag)
            if list_stack and list_stack[-1] != tag:
                out.append(f"</{list_stack.pop()}>")
                out.append(f"<{tag}>")
                list_stack.append(tag)
            out.append(f"<li>{_inline_fmt(item_txt)}</li>")
            continue

        if stripped == "":
            close_lists()
            continue

        close_lists()
        out.append(f"<p>{_inline_fmt(stripped)}</p>")

    if in_code:
        out.append("<pre><code>" + html.escape("\n".join(code_buf)) + "</code></pre>")
    close_quote()
    close_table()
    close_lists()
    return "\n".join(out)


def split_long_body(body: str, duration_bucket: str) -> tuple[str, str]:
    """Keep L1 visible immediately and fold L2+ for long-form notes so cards stay scannable."""
    is_long = duration_bucket in {"long", "article"} or len(body) > 3500
    if not is_long:
        return md_to_html(body), ""
    m = re.search(r"(?m)^##\s+L2\b", body)
    if not m:
        return md_to_html(body), ""
    head_md = body[: m.start()].strip()
    rest_md = body[m.start() :].strip()
    return md_to_html(head_md), md_to_html(rest_md)


def render_page(cards: list[dict[str, Any]], all_platforms: list[str], all_tags: list[str], done_count: int, draft_count: int) -> str:
    esc = html.escape
    plat_btns = ['<button class="plat-btn active" data-platform="ALL">全部平台</button>']
    for p in all_platforms:
        plat_btns.append(f'<button class="plat-btn" data-platform="{esc(p, quote=True)}">{esc(p)}</button>')

    tag_btns = ['<button class="tag-btn active" data-tag="ALL">全部标签</button>']
    for t in all_tags:
        tag_btns.append(f'<button class="tag-btn" data-tag="{esc(t, quote=True)}">#{esc(t)}</button>')

    card_blocks: list[str] = []
    if not cards:
        card_blocks.append(
            '<div class="empty"><h3>还没有已整理的笔记</h3>'
            '<p>使用 <code>scripts\\ingest.py</code> 抓取内容或放入 <code>raw\\</code> 转写后，再运行 <code>build_html.py</code> 即可生成看板。</p></div>'
        )

    for c in cards:
        tags_attr = esc(",".join(c["tags"]), quote=True)
        search_attr = esc(c["search_blob"], quote=True)
        status_cls = "is-draft" if c["status"] == "draft" else ""
        status_label = "待精修" if c["status"] == "draft" else "已精修"
        badges = [
            f'<span class="badge plat">{esc(c["platform"])}</span>',
            f'<span class="badge {esc(c["status"], quote=True)}">{status_label}</span>',
        ]
        if c["author"] and c["author"] != "未知":
            badges.append(f'<span class="badge">@{esc(c["author"])}</span>')
        if c["content_type"]:
            badges.append(f'<span class="badge">{esc(c["content_type"])}</span>')
        if c["duration"]:
            badges.append(f'<span class="badge">{esc(c["duration"])}</span>')
        if c["batch"]:
            badges.append(f'<span class="badge">批次 {esc(c["batch"])}</span>')
        if c["watch_advice"]:
            badges.append(f'<span class="badge advice">{esc(c["watch_advice"])}</span>')
        for t in c["tags"]:
            badges.append(f'<span class="badge">#{esc(t)}</span>')

        actions = []
        if c["source_url"]:
            actions.append(f'<a class="btn-link" href="{esc(c["source_url"], quote=True)}" target="_blank" rel="noopener">原链接</a>')
        if c["transcript_file"]:
            actions.append(f'<a class="btn-link" href="{esc(c["transcript_file"], quote=True)}" target="_blank" rel="noopener">外部逐字稿</a>')
        actions.append('<button class="btn-copy" onclick="copyWechat(this)">复制公众号排版</button>')

        deep_html = ""
        if c["rest_html"]:
            deep_html = f'<details class="deep-fold"><summary>展开全文深度拆解（长文/访谈已折叠）</summary><div class="deep-inner">{c["rest_html"]}</div></details>'

        card_blocks.append(
            f"""<article class="card {status_cls}" data-platform="{esc(c['platform'], quote=True)}" data-status="{esc(c['status'], quote=True)}" data-tags="{tags_attr}" data-search="{search_attr}">
  <div class="card-head">
    <div>
      <h2 class="card-title">{esc(c['title'])}</h2>
      <div class="badges">{''.join(badges)}</div>
    </div>
    <div class="actions">{''.join(actions)}</div>
  </div>
  <div class="tldr">{esc(c['tldr'])}</div>
  <div class="card-body">{c['head_html']}{deep_html}</div>
</article>"""
        )

    updated_at = datetime.now().strftime("%Y-%m-%d %H:%M")
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Knowledge Hub · 多平台统一知识库看板</title>
<style>
  :root {{ --bg:#f6f7fb; --card:#ffffff; --text:#1f2937; --muted:#6b7280; --accent:#2563eb; --border:#e5e7eb; --chip:#eff6ff; }}
  * {{ box-sizing: border-box; }}
  body {{ margin:0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; background:var(--bg); color:var(--text); line-height:1.68; }}
  header {{ position:sticky; top:0; z-index:10; background:#fff; border-bottom:1px solid var(--border); padding:14px 24px; }}
  .wrap {{ max-width: 1120px; margin: 0 auto; }}
  .top-row {{ display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:12px; }}
  h1 {{ margin:0; font-size:20px; }}
  .meta-info {{ font-size:13px; color:var(--muted); }}
  .controls {{ margin-top:12px; display:flex; flex-wrap:wrap; gap:10px; align-items:center; }}
  input[type="search"] {{ flex:1; min-width:220px; padding:8px 13px; border:1px solid var(--border); border-radius:8px; font-size:14px; }}
  .filter-group {{ display:flex; flex-wrap:wrap; gap:6px; }}
  .plat-btn, .status-btn {{ border:1px solid var(--border); background:#fff; color:var(--text); padding:6px 11px; border-radius:8px; font-size:13px; cursor:pointer; }}
  .plat-btn.active {{ background:var(--accent); color:#fff; border-color:var(--accent); }}
  .status-btn.active {{ background:#111827; color:#fff; border-color:#111827; }}
  .tags {{ display:flex; flex-wrap:wrap; gap:6px; margin-top:10px; }}
  .tag-btn {{ border:1px solid var(--border); background:#fff; color:var(--text); padding:3px 10px; border-radius:999px; font-size:12px; cursor:pointer; }}
  .tag-btn.active {{ background:var(--accent); color:#fff; border-color:var(--accent); }}
  main {{ padding:20px 24px 60px; }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:12px; padding:20px 24px; margin-bottom:18px; box-shadow:0 1px 3px rgba(0,0,0,0.03); }}
  .card.is-draft {{ border-left:4px solid #f59e0b; }}
  .card-head {{ display:flex; flex-wrap:wrap; justify-content:space-between; gap:10px; align-items:flex-start; border-bottom:1px solid var(--border); padding-bottom:12px; margin-bottom:14px; }}
  .card-title {{ font-size:18px; font-weight:700; margin:0; }}
  .badges {{ display:flex; flex-wrap:wrap; gap:6px; margin-top:6px; }}
  .badge {{ font-size:12px; padding:2px 8px; border-radius:6px; background:var(--chip); color:var(--accent); }}
  .badge.plat {{ background:#ede9fe; color:#5b21b6; font-weight:600; }}
  .badge.advice {{ background:#fef3c7; color:#92400e; }}
  .badge.done {{ background:#dcfce7; color:#166534; }}
  .badge.draft {{ background:#ffedd5; color:#9a3412; }}
  .actions {{ display:flex; flex-wrap:wrap; gap:6px; }}
  .tldr {{ background:#f8fafc; border-left:3px solid var(--accent); padding:10px 14px; border-radius:0 8px 8px 0; margin:12px 0; font-weight:500; }}
  .card-body h3 {{ font-size:15px; margin:16px 0 6px; color:#111827; }}
  .card-body h4 {{ font-size:14px; margin:12px 0 4px; color:#374151; }}
  .card-body h5 {{ font-size:13px; margin:10px 0 4px; color:#4b5563; }}
  .card-body ul, .card-body ol {{ margin:6px 0 10px 20px; padding:0; }}
  .card-body blockquote {{ margin:8px 0; padding:8px 12px; border-left:3px solid #cbd5e1; background:#f8fafc; color:#374151; border-radius:0 6px 6px 0; }}
  .card-body pre {{ background:#111827; color:#f9fafb; padding:10px 14px; border-radius:8px; overflow-x:auto; font-size:12.5px; }}
  .card-body code {{ background:#f3f4f6; padding:1px 5px; border-radius:4px; font-size:13px; }}
  .card-body pre code {{ background:transparent; padding:0; color:inherit; }}
  .card-body a {{ color:var(--accent); text-decoration:none; }}
  .card-body a:hover {{ text-decoration:underline; }}
  .card-body hr {{ border:none; border-top:1px solid var(--border); margin:16px 0; }}
  .card-body table {{ width:100%; border-collapse:collapse; margin:10px 0; font-size:14px; }}
  .card-body th, .card-body td {{ border:1px solid var(--border); padding:8px 10px; text-align:left; }}
  .card-body th {{ background:#f9fafb; }}
  details {{ margin-top:12px; background:#fafafa; border:1px solid var(--border); border-radius:8px; padding:10px 14px; }}
  details.deep-fold {{ background:#f8fafc; }}
  summary {{ cursor:pointer; font-weight:600; color:#374151; font-size:13px; }}
  .btn-copy, .btn-link {{ border:1px solid var(--border); background:#fff; padding:5px 10px; border-radius:6px; font-size:12px; cursor:pointer; text-decoration:none; color:var(--text); }}
  .btn-copy:hover, .btn-link:hover {{ border-color:var(--accent); color:var(--accent); }}
  .empty {{ text-align:center; padding:60px 20px; color:var(--muted); background:#fff; border:1px dashed var(--border); border-radius:12px; }}
</style>
</head>
<body>
<header>
  <div class="wrap">
    <div class="top-row">
      <h1>Knowledge Hub · 多平台统一知识库看板</h1>
      <div class="meta-info">已精修 <strong>{done_count}</strong> / 共 <strong id="count">{len(cards)}</strong> 条 · 更新于 {esc(updated_at)}</div>
    </div>
    <div class="controls">
      <input type="search" id="searchInput" placeholder="搜索标题、作者、平台、结论、标签或正文..." />
      <div class="filter-group">{''.join(plat_btns)}</div>
      <div class="filter-group">
        <button class="status-btn active" data-status="ALL">全部</button>
        <button class="status-btn" data-status="done">已精修 ({done_count})</button>
        <button class="status-btn" data-status="draft">待精修 ({draft_count})</button>
      </div>
    </div>
    <div class="tags" id="tagBar">{''.join(tag_btns)}</div>
  </div>
</header>
<main class="wrap">
  {''.join(card_blocks)}
</main>
<script>
let currentPlatform = "ALL";
let currentTag = "ALL";
let currentStatus = "ALL";
const searchInput = document.getElementById("searchInput");
const cards = Array.from(document.querySelectorAll(".card"));
const countEl = document.getElementById("count");

function applyFilter() {{
  const q = (searchInput.value || "").trim().toLowerCase();
  let visible = 0;
  cards.forEach(c => {{
    const tags = (c.dataset.tags || "").split(",");
    const blob = (c.dataset.search || "").toLowerCase();
    const okPlat = currentPlatform === "ALL" || c.dataset.platform === currentPlatform;
    const okStatus = currentStatus === "ALL" || c.dataset.status === currentStatus;
    const okTag = currentTag === "ALL" || tags.includes(currentTag);
    const okSearch = !q || blob.includes(q);
    const show = okPlat && okStatus && okTag && okSearch;
    c.style.display = show ? "" : "none";
    if (show) visible++;
  }});
  countEl.textContent = visible;
}}

document.querySelectorAll(".plat-btn").forEach(btn => {{
  btn.addEventListener("click", () => {{
    document.querySelectorAll(".plat-btn").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    currentPlatform = btn.dataset.platform;
    applyFilter();
  }});
}});

document.querySelectorAll(".status-btn").forEach(btn => {{
  btn.addEventListener("click", () => {{
    document.querySelectorAll(".status-btn").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    currentStatus = btn.dataset.status;
    applyFilter();
  }});
}});

document.querySelectorAll(".tag-btn").forEach(btn => {{
  btn.addEventListener("click", () => {{
    document.querySelectorAll(".tag-btn").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    currentTag = btn.dataset.tag;
    applyFilter();
  }});
}});
searchInput.addEventListener("input", applyFilter);

function copyWechat(btn) {{
  const card = btn.closest(".card");
  const title = card.querySelector(".card-title").innerText;
  const tldr = card.querySelector(".tldr").innerText;
  const body = card.querySelector(".card-body").cloneNode(true);
  body.querySelectorAll("details.transcript-fold").forEach(d => d.remove());
  body.querySelectorAll("details.deep-fold").forEach(d => {{
    const inner = d.querySelector(".deep-inner");
    if (inner) d.replaceWith(...inner.childNodes);
  }});
  const htmlStr = `<section style="font-size:15px;line-height:1.75;color:#222;"><h2 style="font-size:18px;border-left:4px solid #2563eb;padding-left:10px;">${{title}}</h2><blockquote style="background:#f5f7fa;padding:10px 14px;border-radius:6px;color:#374151;">${{tldr}}</blockquote>${{body.innerHTML}}</section>`;
  navigator.clipboard.writeText(htmlStr).then(() => {{
    const old = btn.textContent;
    btn.textContent = "已复制 HTML";
    setTimeout(() => btn.textContent = old, 1500);
  }});
}}
</script>
</body>
</html>
"""


def build_dashboard() -> pathlib.Path:
    NOTES_DIR.mkdir(parents=True, exist_ok=True)
    HTML_DIR.mkdir(parents=True, exist_ok=True)

    cards: list[dict[str, Any]] = []
    all_platforms: set[str] = set()
    all_tags: set[str] = set()
    done_count = 0
    draft_count = 0

    for md_file in sorted(NOTES_DIR.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True):
        if md_file.name.startswith("_"):
            continue
        raw = md_file.read_text(encoding="utf-8")
        meta, body = parse_frontmatter(raw)
        status = str(meta.get("status") or "done")
        if status == "draft":
            draft_count += 1
        else:
            done_count += 1

        platform = str(meta.get("platform") or "local")
        all_platforms.add(platform)

        tags = meta.get("tags") or ["未分类"]
        if isinstance(tags, str):
            tags = [tags]
        tags = [str(t) for t in tags]
        for t in tags:
            all_tags.add(t)

        duration_bucket = str(meta.get("duration_bucket") or "short")
        head_html, rest_html = split_long_body(body, duration_bucket)
        cards.append(
            {
                "title": str(meta.get("title") or md_file.stem),
                "platform": platform,
                "author": str(meta.get("author") or "未知"),
                "duration": str(meta.get("duration") or "--:--"),
                "status": status,
                "batch": str(meta.get("batch") or ""),
                "source_url": str(meta.get("source_url") or ""),
                "transcript_file": str(meta.get("transcript_file") or ""),
                "content_type": str(meta.get("content_type") or "笔记"),
                "watch_advice": str(meta.get("watch_advice") or ""),
                "tags": tags,
                "tldr": str(meta.get("tldr") or ""),
                "head_html": head_html,
                "rest_html": rest_html,
                "search_blob": f"{meta.get('title', '')} {platform} {meta.get('author', '')} {' '.join(tags)} {meta.get('tldr', '')} {body}",
            }
        )

    rendered = render_page(cards, sorted(all_platforms), sorted(all_tags), done_count, draft_count)
    OUT_HTML.write_text(rendered, encoding="utf-8")
    print(f"[HTML] 已刷新多平台看板: {OUT_HTML} (已精修 {done_count} / 共 {len(cards)} 条)")
    return OUT_HTML


if __name__ == "__main__":
    build_dashboard()
