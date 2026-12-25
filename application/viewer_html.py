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



_FENCE_OPEN_RE = re.compile(r"^([ \t]*)(`{3,}|~{3,})")
_LIST_MARKER_RE = re.compile(r"^([ \t]*)([-*+]|\d{1,9}[.)])([ \t]+)")
_TASK_MARKER_RE = re.compile(r"^([ \t]*[-*+][ \t]+)\[([ xX])\]([ \t]+)")
_STRIKE_RE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")


def _outside_fenced_code(text: str, line_fn) -> str:
    """Apply ``line_fn`` to lines outside fenced code blocks."""
    lines = (text or "").splitlines(keepends=True)
    out: list[str] = []
    fence = ""
    for line in lines:
        raw = line.rstrip("\r\n")
        ending = line[len(raw) :]
        opened = _FENCE_OPEN_RE.match(raw)
        if opened:
            marker = opened.group(2)
            if not fence:
                fence = marker
                out.append(line)
                continue
            if marker[0] == fence[0] and len(marker) >= len(fence):
                fence = ""
                out.append(line)
                continue
        if fence:
            out.append(line)
            continue
        out.append(line_fn(raw) + ending)
    return "".join(out)


def normalize_gfm_list_indent(text: str) -> str:
    """Rewrite 2- and 3-space nested lists so the HTML viewer nests them.

    GFM nests by relative indent. A third level can land on a 4-space column,
    which Python-Markdown treats as the same level as a 2-space child.
    """

    # (original indent, rewritten indent) for each open list level
    stack: list[tuple[int, int]] = []

    def rewrite(raw: str) -> str:
        if not raw.strip():
            return raw
        expanded = raw.replace("\t", "    ")
        lead = len(expanded) - len(expanded.lstrip(" "))
        marker = _LIST_MARKER_RE.match(expanded)
        if marker:
            while stack and lead < stack[-1][0]:
                stack.pop()
            if stack and lead == stack[-1][0]:
                rewritten = stack[-1][1]
            else:
                rewritten = 0 if not stack else stack[-1][1] + 4
                stack.append((lead, rewritten))
            return (" " * rewritten) + expanded.lstrip(" ")
        if stack and lead > 0:
            origin, rewritten = stack[0]
            for item_origin, item_rewritten in stack:
                if lead >= item_origin:
                    origin, rewritten = item_origin, item_rewritten
                else:
                    break
            return (" " * (rewritten + (lead - origin))) + expanded.lstrip(" ")
        stack.clear()
        return raw

    return _outside_fenced_code(text, rewrite)


def apply_gfm_share_markup(text: str) -> str:
    """Match the in-app markdown preview for strikethrough and task lists."""

    def rewrite(raw: str) -> str:
        task = _TASK_MARKER_RE.match(raw)
        if task:
            mark = "☑" if task.group(2).lower() == "x" else "☐"
            raw = f"{task.group(1)}{mark}{task.group(3)}{raw[task.end():]}"
        parts = raw.split("`")
        rendered: list[str] = []
        for index, part in enumerate(parts):
            if index % 2 == 1:
                rendered.append(part)
            else:
                rendered.append(_STRIKE_RE.sub(r"<del>\1</del>", part))
        return "`".join(rendered)

    return _outside_fenced_code(text, rewrite)


def prepare_viewer_markdown(text: str) -> str:
    return apply_gfm_share_markup(normalize_gfm_list_indent(text or ""))


def markdown_to_safe_html(text: str) -> str:
    """Render Markdown to HTML (GFM-ish: fenced code, tables, lists)."""
    prepared = strip_yaml_frontmatter(text or "")
    try:
        import markdown as md_lib

        body = md_lib.markdown(
            prepare_viewer_markdown(prepared),
            extensions=["fenced_code", "tables", "sane_lists"],
            output_format="html5",
        )
    except Exception:
        body = _simple_markdown_to_html(prepare_viewer_markdown(prepared))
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

    .markdown-body li > ul, .markdown-body li > ol { margin: 0.25em 0 0; }
    .markdown-body .mermaid-block {
      margin: 0.75em 0;
      padding: 0;
      max-width: 100%;
      overflow: visible;
      background: transparent;
      border: none;
      text-align: center;
    }
    .markdown-body .mermaid-block.mermaid-error,
    .markdown-body .mermaid-block.mermaid-loading {
      padding: 12px 14px;
      border-radius: 8px;
      border: 1px solid #30363d;
      background: rgba(110, 118, 129, 0.15);
      text-align: left;
    }
    .markdown-body .mermaid-block svg {
      display: block;
      width: auto;
      max-width: 100%;
      height: auto;
      margin-left: auto;
      margin-right: auto;
      overflow: visible;
      background: transparent;
    }
    .markdown-body .mermaid-loading {
      color: #8b949e;
      font-size: 0.9em;
    }
    .markdown-body .mermaid-error-msg {
      margin: 0 0 8px;
      color: #f87171;
      font-size: 0.85em;
    }
    @media (prefers-color-scheme: light) {
      .markdown-body .mermaid-block.mermaid-error,
      .markdown-body .mermaid-block.mermaid-loading {
        border-color: #d0d7de;
      }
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
  <script type="module" src="/share-viewer.js"></script>
</body>
</html>
"""
