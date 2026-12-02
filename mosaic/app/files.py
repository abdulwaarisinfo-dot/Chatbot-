"""Upload validation, text extraction, chunking, retrieval.
Uploaded content is untrusted: type is verified from bytes, never from the filename."""
from __future__ import annotations

import io
import math
import re
import zipfile
from collections import Counter

MAX_EXTRACTED_CHARS = 2_000_000
MAX_PDF_PAGES = 300
MAX_DOCX_XML_BYTES = 20 * 1024 * 1024  # zip-bomb guard on the decompressed body


class FileRejected(Exception):
    def __init__(self, user_message: str):
        super().__init__(user_message)
        self.user_message = user_message


def reject_executable(data: bytes) -> None:
    if data[:2] == b"MZ" or data[:4] == b"\x7fELF" or data[:2] == b"#!" or data[:4] in (b"\xca\xfe\xba\xbe", b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf"):
        raise FileRejected("Executable files are not allowed.")


MAX_ZIP_ENTRIES = 5000  # a real .docx has tens to a few hundred parts; a huge central directory is a parser-DoS vector


def sniff_kind(data: bytes) -> str:
    reject_executable(data)
    if data[:5] == b"%PDF-":
        return "pdf"
    if data[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                if len(z.infolist()) > MAX_ZIP_ENTRIES:
                    raise FileRejected("This document is too complex to process.")
                names = set(z.namelist())
        except zipfile.BadZipFile:
            raise FileRejected("This file is corrupted.")
        if "word/document.xml" in names:
            return "docx"
        raise FileRejected("Only PDF, TXT and DOCX files are supported.")
    if b"\x00" in data[:8192]:
        raise FileRejected("Only PDF, TXT and DOCX files are supported.")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        raise FileRejected("Text files must be UTF-8 encoded.")
    return "txt"


def extract_text(kind: str, data: bytes) -> str:
    try:
        if kind == "txt":
            text = data.decode("utf-8")
        elif kind == "pdf":
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(data))
            if reader.is_encrypted:
                raise FileRejected("Password-protected PDFs are not supported.")
            if len(reader.pages) > MAX_PDF_PAGES:
                raise FileRejected(f"PDFs are limited to {MAX_PDF_PAGES} pages.")
            text = "\n\n".join((p.extract_text() or "") for p in reader.pages)
        elif kind == "docx":
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                if sum(i.file_size for i in z.infolist()) > 4 * MAX_DOCX_XML_BYTES or z.getinfo("word/document.xml").file_size > MAX_DOCX_XML_BYTES:
                    raise FileRejected("This document is too large to process.")
            import docx
            d = docx.Document(io.BytesIO(data))
            parts = [p.text for p in d.paragraphs]
            for t in d.tables:
                for row in t.rows:
                    parts.append(" | ".join(c.text for c in row.cells))
            text = "\n".join(parts)
        else:
            raise FileRejected("Unsupported file type.")
    except FileRejected:
        raise
    except Exception:
        raise FileRejected("We couldn't read this file. It may be corrupted.")
    text = re.sub(r"[ \t]+", " ", text).strip()
    if not text:
        raise FileRejected("No readable text was found. Scanned PDFs (images) are not supported yet.")
    return text[:MAX_EXTRACTED_CHARS]


def chunk_text(text: str, size: int = 1200, overlap: int = 150) -> list[str]:
    chunks, i = [], 0
    while i < len(text):
        end = min(len(text), i + size)
        if end < len(text):
            cut = max(text.rfind("\n", i, end), text.rfind(". ", i, end))
            if cut > i + size // 2:
                end = cut + 1
        chunks.append(text[i:end].strip())
        if end >= len(text):
            break
        i = max(end - overlap, i + 1)
    return [c for c in chunks if c]


_WORD = re.compile(r"[a-z0-9]{2,}")
_STOP = set("the and for are but not you all can had her was one our out has have that with this from they will what when where which who how why does did into than then them your".split())


def _tok(s: str) -> list[str]:
    return [w for w in _WORD.findall(s.lower()) if w not in _STOP]


def top_chunks(query: str, chunks: list[str], k: int = 4) -> list[str]:
    """BM25-style keyword retrieval. Deliberately simple for MVP; see ARCHITECTURE.md for the embeddings upgrade path."""
    q = _tok(query)
    if not chunks:
        return []
    docs = [Counter(_tok(c)) for c in chunks]
    n = len(docs)
    avg = sum(sum(d.values()) for d in docs) / max(n, 1) or 1
    scores = []
    for i, d in enumerate(docs):
        dl = sum(d.values()) or 1
        s = 0.0
        for w in set(q):
            tf = d.get(w, 0)
            if not tf:
                continue
            df = sum(1 for x in docs if w in x)
            idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
            s += idf * (tf * 2.2) / (tf + 1.2 * (0.25 + 0.75 * dl / avg))
        scores.append((s, i))
    scores.sort(reverse=True)
    picked = [i for s, i in scores[:k] if s > 0] or [i for _, i in scores[:2]]
    return [chunks[i] for i in sorted(picked)]
