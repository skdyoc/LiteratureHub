"""MinerU cloud API v4 client (PDF -> Markdown conversion).

Implements the contract documented at https://mineru.net/apiManage/docs
(calibrated against the live service during the v5 real-integration pass):

1. POST /api/v4/file-urls/batch     -> batch_id + pre-signed upload URL
2. PUT  <upload_url>                -> raw file body, NO Content-Type header;
                                        the service auto-detects the upload and
                                        submits the parse task itself
3. GET  /api/v4/extract-results/batch/{batch_id} -> poll extract_result[0].state
                                        (waiting-file|pending|running|converting|
                                         done|failed); done -> full_zip_url

Requires a MinerU API token in a local file; NotConfigured otherwise.

Three input rules live here because the service reports all three failures
the same way ("parsing failed" / "unsupported file type"), which sent a whole
batch's worth of papers down a blind alley (2026-09-18, 7 of 11 papers):

- a truncated local pdf is refused BEFORE uploading (PdfIncomplete) - the
  service cannot parse a cut-off file and retrying never helps;
- the uploaded name keeps its .pdf suffix when shortened to the length limit
  (slicing the whole name produced "-60002 unsupported file type");
- documents past the 200-page ceiling are split locally, uploaded part by
  part and merged back into ONE markdown document with one images folder.
"""
from __future__ import annotations

import shutil
import tempfile
import time
import zipfile
from pathlib import Path

import requests

from .. import pdfcheck
from .base import NotConfigured, PdfIncomplete, RemoteError

_DONE_STATES = {"done", "completed"}
_FAIL_STATES = {"failed", "error"}

#: the service rejects longer upload names - the extension must survive the cut
MAX_UPLOAD_NAME = 100
#: service-side hard page ceiling per uploaded file
MAX_PAGES = 200
#: stem cap for intermediate files under data/mineru_zip: the project root
#: alone eats ~67 chars, and Windows refuses to OPEN paths of 260+, so a
#: 180-char title must not be copied verbatim into a scratch name
_SCRATCH_STEM = 60

_PAGE_LIMIT_HINT = (
    " (install pymupdf and re-run to split the document automatically: "
    "pip install pymupdf)")


def _sess() -> requests.Session:
    """HTTP session that NEVER reads HTTP(S)_PROXY from the environment.

    MinerU is a domestic service reached directly; the machine/IDE shell can
    carry HTTP_PROXY=http://127.0.0.1:7890 (Clash), and a foreign exit gets
    the connection reset mid-request - live 2026-11-09: four papers in one
    convert batch died with WinError 10054 at submit/poll while the paper
    just before them converted fine. Same rule as cdp._http_fetch_pdf and
    sage_cn (the proxy also eats institutional-IP entitlements).
    """
    s = requests.Session()
    s.trust_env = False
    return s


def upload_name(pdf_path: Path) -> str:
    """The file name MinerU sees. Truncate the STEM, never the suffix.

    Real titles run past 100 chars (#218/#250: 102/103), and
    `pdf_path.name[:100]` cut them to "...Tip Speed Ratios.p" /
    "...Control_Phase I." - the service answered
    `-60002 unsupported file type` for both."""
    name = pdf_path.name
    if len(name) <= MAX_UPLOAD_NAME:
        return name
    ext = pdf_path.suffix or ".pdf"
    return pdf_path.stem[:MAX_UPLOAD_NAME - len(ext)] + ext


def page_count(pdf_path: Path) -> int | None:
    """Local page count; None when PyMuPDF is not installed (or unreadable)."""
    try:
        import pymupdf
    except ImportError:
        return None
    try:
        with pymupdf.open(pdf_path) as doc:
            return doc.page_count
    except Exception:
        return None


def split_pdf(src: Path, dst: Path, first: int, last: int) -> None:
    """Write pages [first, last] (1-based, inclusive) of `src` into `dst`."""
    import pymupdf
    with pymupdf.open(src) as doc:
        out = pymupdf.open()
        try:
            out.insert_pdf(doc, from_page=first - 1, to_page=last - 1)
            out.save(dst)
        finally:
            out.close()


def _norm_title(s: str) -> str:
    import re
    import unicodedata
    s = unicodedata.normalize("NFKC", s or "")
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def section_pages(pdf_path: Path, title: str) -> tuple[int, int] | None:
    """Page range of `title` inside a composite pdf, read from its outline.

    Book chapters arrive as the WHOLE volume - Springer served a 594-page
    proceedings for paper #268 (chapter 35 of 60), and converting it all
    burns the page quota while burying the chapter among 570 unrelated
    pages. The pdf's own outline names the chapter and its start page, so
    the honest range is that chapter, not the book.

    Returns None whenever the match is not exact: a wrong guess would
    convert the wrong text, which is worse than converting too much.
    """
    if not title:
        return None
    try:
        import pymupdf
    except ImportError:
        return None
    try:
        with pymupdf.open(pdf_path) as doc:
            toc = doc.get_toc() or []
            total = doc.page_count
    except Exception:
        return None
    target = _norm_title(title)
    if len(target) < 12 or not toc:
        return None            # too short to identify a section safely
    hit = None
    for i, entry in enumerate(toc):
        if len(entry) >= 3 and _norm_title(entry[1]) == target:
            hit = (i, entry[0], entry[2])
            break
    if hit is None or hit[2] < 1:
        return None
    idx, level, first = hit
    last = total
    for entry in toc[idx + 1:]:          # section ends where its parent resumes
        if len(entry) >= 3 and entry[0] <= level and entry[2] > first:
            last = entry[2] - 1
            break
    return (first, max(first, min(last, total)))


def _token_from_file(path: Path) -> str:
    if not path.is_file():
        raise NotConfigured(
            "mineru",
            f"create file {path} containing your MinerU API token "
            "(from https://mineru.net -> API Keys); see README")
    token = path.read_text(encoding="utf-8", errors="replace").strip().splitlines()[0]
    if not token:
        raise NotConfigured("mineru", f"{path} is empty")
    return token


class MineruClient:
    def __init__(self, endpoint: str, token_file: Path,
                 max_pages: int = MAX_PAGES):
        self.endpoint = endpoint.rstrip("/")
        self.token_file = token_file
        self.max_pages = max_pages
        self._token: str | None = None

    @property
    def token(self) -> str:
        if self._token is None:
            self._token = _token_from_file(self.token_file)
        return self._token

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json"}

    @staticmethod
    def _unwrap(data: dict, what: str) -> dict:
        if data.get("code") not in (0, 200):
            raise RemoteError(f"mineru {what}: code={data.get('code')} "
                              f"msg={str(data.get('msg'))[:200]}")
        return data.get("data") or {}

    def submit(self, pdf_path: Path) -> dict:
        """Steps 1+2: request an upload URL and upload the file.

        Returns {'batch_id': str}. After the PUT the service starts parsing on
        its own - no separate task-submission call is needed.
        """
        self.token  # raises NotConfigured early, before any network call
        if not pdfcheck.is_complete(pdf_path):
            raise PdfIncomplete(pdf_path, pdfcheck.describe(pdf_path))
        try:
            r = _sess().post(
                f"{self.endpoint}/file-urls/batch",
                headers=self._headers(),
                # MinerU rejects data_id longer than 128 chars - titles can
                # be 240 chars, so truncate the submit id (result is landed
                # under the full title-named path afterwards regardless)
                json={"files": [{"name": upload_name(pdf_path), "is_ocr": False,
                                 "data_id": pdf_path.stem[:100]}]},
                timeout=30,
            )
            r.raise_for_status()
            data = self._unwrap(r.json(), "submit")
            batch_id = data.get("batch_id")
            urls = data.get("file_urls") or []
            if not batch_id or not urls:
                raise RemoteError(f"mineru submit: missing batch_id/file_urls: "
                                  f"{str(data)[:200]}")
            # docs: PUT raw body, NO Content-Type, no auth on the presigned url
            with pdf_path.open("rb") as f:
                up = _sess().put(urls[0], data=f, timeout=600)
                up.raise_for_status()
            return {"batch_id": str(batch_id)}
        except NotConfigured:
            raise
        except (PdfIncomplete, RemoteError):
            raise
        except Exception as e:
            raise RemoteError(f"mineru submit failed: {type(e).__name__}: {e}") from e

    def poll(self, batch_id: str) -> dict:
        """Step 3: -> {state, zip_url, err_msg, extracted_pages, total_pages}."""
        try:
            r = _sess().get(f"{self.endpoint}/extract-results/batch/{batch_id}",
                             headers=self._headers(), timeout=30)
            r.raise_for_status()
            data = self._unwrap(r.json(), "poll")
            results = data.get("extract_result") or []
            if not results:
                return {"state": "pending", "zip_url": None, "err_msg": "",
                        "extracted_pages": None, "total_pages": None}
            item = results[0]
            prog = item.get("extract_progress") or {}
            return {"state": (item.get("state") or "").lower(),
                    "zip_url": item.get("full_zip_url"),
                    "err_msg": item.get("err_msg") or "",
                    "extracted_pages": prog.get("extracted_pages"),
                    "total_pages": prog.get("total_pages")}
        except RemoteError:
            raise
        except Exception as e:
            raise RemoteError(f"mineru poll failed: {type(e).__name__}: {e}") from e

    # ---- pdf -> zip ------------------------------------------------------

    def _convert_to_zip(self, pdf_path: Path, out_dir: Path,
                        timeout_s: int, interval: int,
                        tick=None) -> Path:
        """One uploaded file -> its result zip on disk.

        ``tick`` (optional) is called before submit and on every poll so the
        task worker can observe cancellation / lost-lease checkpoints; an
        exception raised by ``tick`` aborts the conversion.
        """
        if tick is not None:
            tick()
        info = self.submit(pdf_path)
        batch = info["batch_id"]
        deadline = time.time() + timeout_s
        last = "?"
        while time.time() < deadline:
            if tick is not None:
                tick()
            st = self.poll(batch)
            last = st["state"]
            if st["state"] in _DONE_STATES and st["zip_url"]:
                out_dir.mkdir(parents=True, exist_ok=True)
                zip_path = out_dir / f"{pdf_path.stem[:_SCRATCH_STEM]}_mineru.zip"
                with _sess().get(st["zip_url"], stream=True, timeout=300) as r:
                    r.raise_for_status()
                    with zip_path.open("wb") as f:
                        for chunk in r.iter_content(65536):
                            f.write(chunk)
                return zip_path
            if st["state"] in _FAIL_STATES:
                msg = st["err_msg"]
                if "exceeds limit" in msg and page_count(pdf_path) is None:
                    msg += _PAGE_LIMIT_HINT
                raise RemoteError(f"mineru batch {batch} failed: {msg}")
            time.sleep(interval)
        raise RemoteError(f"mineru batch {batch} timed out after {timeout_s}s "
                          f"(last state: {last})")

    # ---- >200-page documents: split, convert each part, merge ------------

    def _split_plan(self, pdf_path: Path, out_dir: Path,
                    title: str | None = None) -> list[tuple[Path, int, int]]:
        """[] when the document fits; else [(part_pdf, first_page, last_page)].

        `title` narrows a composite volume to its own section when the pdf
        outline names it (see section_pages); otherwise the whole document is
        chunked at the page ceiling."""
        n = page_count(pdf_path)
        if n is None or n <= self.max_pages:
            return []
        first, last = 1, n
        section = section_pages(pdf_path, title) if title else None
        if section:
            first, last = section
        out_dir.mkdir(parents=True, exist_ok=True)
        base = pdf_path.stem[:_SCRATCH_STEM]
        parts = []
        for i, start in enumerate(range(first - 1, last, self.max_pages), start=1):
            end = min(start + self.max_pages, last)
            dst = out_dir / f"{base}-p{i}.pdf"
            split_pdf(pdf_path, dst, start + 1, end)
            parts.append((dst, start + 1, end))
        return parts

    @staticmethod
    def _read_part(zip_path: Path, td: Path) -> tuple[str, list[Path]]:
        """Extract one part zip -> (markdown text, image files)."""
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(td)
        mds = sorted(td.rglob("full.md")) or sorted(td.rglob("*.md"))
        if not mds:
            raise RemoteError(f"no markdown inside {zip_path}")
        img_dir = mds[0].parent / "images"
        images = sorted(p for p in img_dir.glob("*") if p.is_file()) \
            if img_dir.is_dir() else []
        return mds[0].read_text(encoding="utf-8", errors="replace"), images

    def _convert_parts(self, pdf_path: Path, parts: list[tuple[Path, int, int]],
                       out_dir: Path, timeout_s: int, interval: int,
                       tick=None) -> Path:
        """Convert every part and rebuild a single MinerU-shaped zip.

        The merged archive keeps the layout `_land_mineru` expects (`full.md`
        plus a sibling `images/`), so landing stays title-named and unaware of
        the split. Image files are namespaced per part and their references
        rewritten - two parts happily ship same-named figures."""
        base = pdf_path.stem[:_SCRATCH_STEM]
        stage = Path(tempfile.mkdtemp(prefix=f"{base}-parts-", dir=str(out_dir)))
        try:
            texts, images = [], []
            for idx, (part_pdf, first, last) in enumerate(parts, start=1):
                if tick is not None:
                    tick()
                    zip_path = self._convert_to_zip(part_pdf, out_dir,
                                                    timeout_s, interval,
                                                    tick=tick)
                else:
                    zip_path = self._convert_to_zip(part_pdf, out_dir,
                                                    timeout_s, interval)
                with tempfile.TemporaryDirectory() as td:
                    text, part_images = self._read_part(zip_path, Path(td))
                    for img in part_images:
                        name = f"p{idx}-{img.name}"
                        text = text.replace(f"images/{img.name}",
                                            f"images/{name}")
                        dst = stage / name
                        shutil.copyfile(str(img), str(dst))
                        images.append(dst)
                texts.append(f"<!-- MinerU part {idx}/{len(parts)}: "
                             f"pages {first}-{last} -->\n\n{text}")
            merged = out_dir / f"{base}-merged_mineru.zip"
            with zipfile.ZipFile(merged, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("full.md", "\n\n".join(texts))
                for img in images:
                    zf.write(img, f"images/{img.name}")
            return merged
        finally:
            shutil.rmtree(stage, ignore_errors=True)

    # ---- public entry ----------------------------------------------------

    def wait_and_download(self, pdf_path: Path, out_dir: Path,
                          timeout_s: int = 1500, interval: int = 10,
                          title: str | None = None, tick=None) -> Path:
        """Convert one pdf and return the resulting zip (MinerU-shaped).

        Documents over the page ceiling are narrowed to their own section
        (when the outline names it) or split, then merged; `timeout_s`
        applies per uploaded part.  Optional ``tick`` is a cancellation /
        checkpoint callback (see ``_convert_to_zip``)."""
        parts = self._split_plan(pdf_path, out_dir, title)
        if not parts:
            if tick is None:
                return self._convert_to_zip(pdf_path, out_dir, timeout_s,
                                            interval)
            return self._convert_to_zip(pdf_path, out_dir, timeout_s, interval,
                                        tick=tick)
        try:
            return self._convert_parts(pdf_path, parts, out_dir,
                                       timeout_s, interval, tick=tick)
        finally:
            for part_pdf, _first, _last in parts:
                try:
                    part_pdf.unlink()
                except OSError:
                    pass
