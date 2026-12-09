"""Server-side Markdown → HTML viewer (aligned with ob-note public share pipeline)."""

from __future__ import annotations

import html
import re


_FRONTMATTER_RE = re.compile(r"\A---\s*\n.*?\n---\s*\n?", re.DOTALL)


def strip_yaml_frontmatter(text: str) -> str:
    """Drop leading ``---`` YAML frontmatter for cleaner Documents preview."""
    return _FRONTMATTER_RE.sub("", text or "", count=1)


def _unique_slugger():
    seen: dict[str, int] = {}

    def slugify(text: str) -> str:
        base = re.sub(r"[^\w\- ]+", "", (text or "").strip().lower(), flags=re.UNICODE)
        base = re.sub(r"\s+", "-", base).strip("-") or "section"
        n = seen.get(base, 0)
        seen[base] = n + 1
        return base if n == 0 else f"{base}-{n}"

    return slugify


def add_heading_ids(html_body: str) -> str:
    slugger = _unique_slugger()

    def repl(match: re.Match[str]) -> str:
        level, inner = match.group(1), match.group(2)
        plain = html.unescape(re.sub(r"<[^>]+>", "", inner)).strip()
        sid = html.escape(slugger(plain), quote=True)
        return f'<h{level} id="{sid}">{inner}</h{level}>'

    return re.sub(
        r"<h([1-6])>(.*?)</h\1>",
        repl,
        html_body or "",
        flags=re.IGNORECASE | re.DOTALL,
    )


def _simple_markdown_to_html(text: str) -> str:
    """Minimal fallback when the ``markdown`` package is unavailable."""
    escaped = html.escape(text or "")
    lines = escaped.splitlines()
    out: list[str] = []
    in_code = False
    in_ul = False

    def inline_format(line: str) -> str:
        rendered = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", line)
        rendered = re.sub(r"`([^`]+)`", r"<code>\1</code>", rendered)
        rendered = re.sub(
            r"!\[([^\]]*)\]\(([^)\n]+)\)",
            r'<img src="\2" alt="\1" />',
            rendered,
        )
        rendered = re.sub(
            r"\[([^\]]+)\]\(([^)\n]+)\)",
            r'<a href="\2">\1</a>',
            rendered,
        )
        return rendered

    for line in lines:
        if line.strip().startswith("```"):
            if in_code:
                out.append("</code></pre>")
                in_code = False
            else:
                if in_ul:
                    out.append("</ul>")
                    in_ul = False
                out.append("<pre><code>")
                in_code = True
            continue
        if in_code:
            out.append(line + "\n")
            continue
        heading = re.match(r"^(#{1,4})\s+(.*)$", line)
        if heading:
            if in_ul:
                out.append("</ul>")
                in_ul = False
            level = len(heading.group(1))
            out.append(
                f"<h{level}>{inline_format(heading.group(2))}</h{level}>"
            )
            continue
        if re.match(r"^[-*]\s+", line):
            if not in_ul:
                out.append("<ul>")
                in_ul = True
            out.append(
                f"<li>{inline_format(re.sub(r'^[-*]\\s+', '', line))}</li>"
            )
            continue
        if in_ul:
            out.append("</ul>")
            in_ul = False
        if not line.strip():
            out.append("")
            continue
        out.append(f"<p>{inline_format(line)}</p>")
    if in_code:
        out.append("</code></pre>")
    if in_ul:
        out.append("</ul>")
    return "\n".join(out)


def markdown_to_safe_html(text: str) -> str:
    """Render Markdown to HTML (GFM-ish: fenced code, tables, lists)."""
    prepared = strip_yaml_frontmatter(text or "")
    try:
        import markdown as md_lib

        body = md_lib.markdown(
            prepared,
            extensions=["fenced_code", "tables", "nl2br", "sane_lists"],
            output_format="html5",
        )
    except Exception:
        body = _simple_markdown_to_html(prepared)
    return add_heading_ids(body)


_MARKDOWN_BODY_CSS = """
    .markdown-body {
      background: transparent;
      color: #e6edf3;
      line-height: 1.6;
      font-size: 15px;
    }
    .markdown-body h1, .markdown-body h2, .markdown-body h3,
    .markdown-body h4, .markdown-body h5, .markdown-body h6 {
      margin: 1.2em 0 0.5em;
      font-weight: 650;
      border-bottom: 1px solid #30363d;
      padding-bottom: 0.3em;
      scroll-margin-top: 64px;
    }
    .markdown-body p { margin: 0.75em 0; }
    .markdown-body ul, .markdown-body ol { padding-left: 1.5em; }
    .markdown-body img,
    .markdown-body video {
      max-width: 100%;
      height: auto;
      border-radius: 6px;
    }
    .markdown-body code {
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 0.9em;
      background: rgba(110, 118, 129, 0.2);
      padding: 0.15em 0.4em;
      border-radius: 4px;
    }
    .markdown-body pre {
      overflow-x: auto;
      padding: 12px 14px;
      border-radius: 8px;
      background: rgba(110, 118, 129, 0.15);
      border: 1px solid #30363d;
    }
    .markdown-body pre code {
      background: transparent;
      padding: 0;
    }
    .markdown-body table {
      border-collapse: collapse;
      width: 100%;
      margin: 1em 0;
      font-size: 14px;
    }
    .markdown-body th, .markdown-body td {
      border: 1px solid #30363d;
      padding: 6px 10px;
      text-align: left;
    }
    .markdown-body a { color: #58a6ff; }
    .markdown-body blockquote {
      margin: 0.75em 0;
      padding: 0 1em;
      border-left: 3px solid #30363d;
      color: #8b949e;
    }
    .markdown-body hr {
      border: 0;
      border-top: 1px solid #30363d;
      margin: 1.5em 0;
    }
    @media (prefers-color-scheme: light) {
      .markdown-body { color: #1f2328; }
      .markdown-body h1, .markdown-body h2, .markdown-body h3,
      .markdown-body th, .markdown-body td,
      .markdown-body pre, .markdown-body blockquote, .markdown-body hr {
        border-color: #d0d7de;
      }
      .markdown-body blockquote { color: #656d76; }
    }
"""


def build_markdown_viewer_page(
    file_name: str,
    text: str,
    *,
    topbar_right_html: str = "",
) -> str:
    """Full HTML document for Documents Markdown button (new tab)."""
    title = html.escape(file_name or "Markdown")
    body_inner = markdown_to_safe_html(text)
    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{title}</title>
  <style>
    :root {{ color-scheme: light dark; }}
    body {{
      margin: 0;
      background: #0d1117;
      color: #e6edf3;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
    }}
    .topbar {{
      position: sticky; top: 0; z-index: 2;
      display: flex; align-items: center; justify-content: space-between; gap: 12px;
      padding: 10px 20px;
      border-bottom: 1px solid #30363d;
      background: rgba(13, 17, 23, 0.92);
      backdrop-filter: blur(8px);
    }}
    .topbar h1 {{
      margin: 0; font-size: 14px; font-weight: 600;
      overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    }}
    .topbar-actions {{
      display: flex; align-items: center; gap: 14px; flex-shrink: 0;
    }}
    .topbar a.action {{
      color: #58a6ff; text-decoration: none; font-size: 13px; white-space: nowrap;
    }}
    .topbar a.action:hover {{ text-decoration: underline; }}
    .wrap {{
      box-sizing: border-box;
      max-width: 980px;
      margin: 0 auto;
      padding: 24px 20px 64px;
    }}
    {_MARKDOWN_BODY_CSS}
    @media (prefers-color-scheme: light) {{
      body {{ background: #ffffff; color: #1f2328; }}
      .topbar {{ background: rgba(255,255,255,0.92); border-bottom-color: #d0d7de; }}
    }}
  </style>
</head>
<body>
  <div class="topbar">
    <h1>{title}</h1>
    <div class="topbar-actions">{topbar_right_html}</div>
  </div>
  <div class="wrap">
    <article class="markdown-body">{body_inner}</article>
  </div>
</body>
</html>
"""
