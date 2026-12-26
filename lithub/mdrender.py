"""Safe server-side Markdown rendering.

Pipeline: python-markdown -> HTML -> whitelist sanitizer.

Security rules (phase-01 requirement #6):
- <script>, <iframe>, <form>, event handlers, style attributes: removed.
- <img> allowed ONLY with src of the form `images/<safe-name>` (relative,
  inside the paper folder). Absolute paths, http(s) URLs, `..`, query strings
  and backslashes are rejected; src is rewritten to the guarded API route.
- <a> href restricted to http(s)/relative/# and gets rel/target hardening.
"""
from __future__ import annotations

import re
from html import escape
from html.parser import HTMLParser

import markdown as _markdown

ALLOWED_TAGS = {
    "p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "strong", "em",
    "b", "i", "u", "code", "pre", "blockquote", "table", "thead", "tbody",
    "tr", "th", "td", "a", "img", "br", "hr", "span", "div", "sub", "sup",
    "details", "summary", "caption", "colgroup", "col", "dl", "dt", "dd",
}
VOID_TAGS = {"br", "hr", "img", "col"}

_IMAGE_SRC_RE = re.compile(r"^images/[^/\\\x00-\x1f\x7f<>:\"|?*]+$")
_HREF_RE = re.compile(r"^(https?://[^<>\"'\s]+|#[^<>\"'\s]*|[/?][^<>\"'\s]*)$")


class _Sanitizer(HTMLParser):
    def __init__(self, paper_id: int):
        super().__init__(convert_charrefs=True)
        self.paper_id = paper_id
        self.out: list[str] = []
        self._skip_depth = 0

    # ---- element start/end -------------------------------------------------

    def handle_starttag(self, tag: str, attrs) -> None:
        if self._skip_depth or tag not in ALLOWED_TAGS:
            if tag in {"script", "iframe", "form", "object", "embed", "svg"}:
                self._skip_depth += 1
            return
        clean = []
        img_src_ok = True
        for name, value in attrs:
            name = name.lower()
            if name.startswith("on") or name in {"style", "srcset"}:
                continue
            if tag == "img" and name == "src":
                value = self._image_src(value)
                if value is None:
                    img_src_ok = False  # drop the whole <img>: no unsafe sources
                    continue
            elif tag == "a" and name == "href":
                if not value or not _HREF_RE.match(value):
                    continue
            elif name not in {"alt", "title", "colspan", "rowspan", "align", "id", "class"}:
                continue
            clean.append(f'{name}="{escape(value or "", quote=True)}"')
        if tag == "img" and not img_src_ok:
            return
        if tag == "a":
            clean.append('rel="noopener noreferrer"')
            clean.append('target="_blank"')
        attr_str = (" " + " ".join(clean)) if clean else ""
        self.out.append(f"<{tag}{attr_str}{'/' if tag in VOID_TAGS else ''}>")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "iframe", "form", "object", "embed", "svg"}:
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if self._skip_depth or tag not in ALLOWED_TAGS or tag in VOID_TAGS:
            return
        self.out.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.out.append(escape(data, quote=False))

    def handle_startendtag(self, tag, attrs) -> None:
        self.handle_starttag(tag, attrs)

    # ---- helpers -----------------------------------------------------------

    def _image_src(self, value: str | None) -> str | None:
        """Allow only in-folder relative images; rewrite to guarded API route."""
        if not value or "\\" in value or ".." in value or "?" in value or "#" in value:
            return None
        if not _IMAGE_SRC_RE.match(value):
            return None
        return f"/api/papers/{self.paper_id}/images/{value[len('images/'):]}"


def render_markdown(md_text: str, paper_id: int) -> str:
    """Markdown -> sanitized HTML for embedding in the detail pane."""
    raw = _markdown.markdown(
        md_text or "",
        extensions=["tables", "fenced_code", "nl2br"],
        output_format="html",
    )
    s = _Sanitizer(paper_id)
    s.feed(raw)
    s.close()
    return "".join(s.out)
