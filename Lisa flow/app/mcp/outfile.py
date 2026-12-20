"""The file a send carries (send_message's file_url, file_msg_id and file_text): where its bytes
come from and how WhatsApp should show it.

Nothing here reads a disk: the server runs on the droplet and no session's machine is reachable
from it. A file comes from one of three places:
  - a link: the server downloads it (fetch_url). The link is the caller's, so it is treated as
    hostile: http(s) only, every hop of a redirect checked, and only hosts whose every address is
    a public one; the request goes to the address that was checked, so a name cannot answer
    "public" to the check and "internal" to the download. Capped in size as it streams.
  - a message: a file already in his WhatsApp, re-downloaded by its id (the sender does that
    through Lisa's media seam).
  - text: a small text file written by the caller (notes, a CSV, Markdown).
prepare() then decides what WhatsApp gets, from the bytes and not from what the link claims: a
JPEG or PNG goes as a picture, other still pictures (WebP, AVIF, …) are converted so they show as
one, an MP4 goes as a video, and everything else as a document under its name."""
from __future__ import annotations

import asyncio
import io
import ipaddress
import mimetypes
import re
import socket
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

MAX_FILE_BYTES = 16_000_000
MAX_TEXT_CHARS = 200_000
MAX_REDIRECTS = 5
MAX_PIXELS = 40_000_000
FETCH_SECONDS = 45.0
USER_AGENT = "Mozilla/5.0 (compatible; file-fetch/1.0)"

_TEXT_TYPES = {".txt": "text/plain", ".md": "text/markdown", ".csv": "text/csv",
               ".json": "application/json", ".html": "text/html", ".htm": "text/html",
               ".xml": "application/xml", ".yaml": "application/yaml", ".yml": "application/yaml",
               ".tsv": "text/tab-separated-values", ".log": "text/plain", ".ics": "text/calendar",
               ".vcf": "text/vcard", ".py": "text/x-python", ".js": "text/javascript",
               ".sql": "application/sql", ".svg": "image/svg+xml"}


class FileRefused(Exception):
    """A file that will not be sent, and why. Nothing has gone out."""

    def __init__(self, rule: str, message: str) -> None:
        super().__init__(message)
        self.rule = rule


@dataclass
class Fetched:
    data: bytes
    content_type: str = ""
    name: str = ""


@dataclass
class Outgoing:
    data: bytes
    mediatype: str   # image | video | document: what Evolution's sendMedia is told
    mimetype: str
    name: str
    note: str = ""   # what was done to it, for the answer ("converted from WebP")

    @property
    def what(self) -> str:
        return {"image": "picture", "video": "video"}.get(self.mediatype, "file")


def mb(n: int) -> str:
    return f"{n / 1_000_000:.1f} MB" if n >= 100_000 else f"{max(1, n // 1000)} KB"


def clean_name(name: Any) -> str:
    """A file name safe to show: no folders, no control characters, at most 120 characters."""
    s = re.sub(r"[\x00-\x1f\x7f]", "", str(name or "")).replace("\\", "/").split("/")[-1].strip()
    s = s.strip(". ") if s.strip(". ") else ""
    if len(s) > 120:
        stem, dot, ext = s.rpartition(".")
        s = (stem[:120 - len(ext) - 1] + dot + ext) if dot and len(ext) <= 8 else s[:120]
    return s


# --- a link -----------------------------------------------------------------------------------

async def resolve_public(host: str) -> str:
    """The address to download from: one of the host's, after checking that EVERY address it has
    is a public one (not this machine, not the Docker network, not a private or link-local
    range). An IPv4 address is preferred."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        raise FileRefused("link_failed", f"The link's host ({host}) does not exist. Nothing was "
                                         f"sent.") from None
    return pick_public(host, [i[4][0] for i in infos])


def pick_public(host: str, addresses: list[str]) -> str:
    seen: list[str] = []
    for a in addresses:
        ip = ipaddress.ip_address(a.split("%")[0])
        mapped = getattr(ip, "ipv4_mapped", None)
        if not (mapped or ip).is_global:
            raise FileRefused("private_link", f"The link points inside a private network "
                                              f"({host}), so it is not downloaded. Nothing was sent.")
        seen.append(str(ip))
    if not seen:
        raise FileRefused("link_failed", f"The link's host ({host}) has no address. Nothing was sent.")
    return next((a for a in seen if ":" not in a), seen[0])


def _disposition_name(header: str) -> str:
    m = re.search(r"filename\*\s*=\s*[^']*'[^']*'([^;]+)", header or "", re.I)
    if m:
        return unquote(m.group(1).strip().strip('"'))
    m = re.search(r'filename\s*=\s*("([^"]*)"|[^;]+)', header or "", re.I)
    return (m.group(2) if m and m.group(2) is not None else m.group(1) if m else "").strip()


async def fetch_url(url: str, *, max_bytes: int = MAX_FILE_BYTES,
                    resolve: Callable[[str], Awaitable[str]] = resolve_public,
                    transport: Any = None, timeout: float = FETCH_SECONDS) -> Fetched:
    try:
        return await asyncio.wait_for(_fetch(url, max_bytes, resolve, transport), timeout)
    except asyncio.TimeoutError:
        raise FileRefused("link_failed", f"The link took more than {int(timeout)} seconds to "
                                         f"download. Nothing was sent.") from None


async def _fetch(url: str, max_bytes: int, resolve, transport) -> Fetched:
    import httpx

    url = str(url or "").strip()
    for _hop in range(MAX_REDIRECTS + 1):
        try:
            parts = urlsplit(url)
            host, port = parts.hostname, parts.port
        except ValueError:
            parts, host, port = None, None, None
        if parts is None or parts.scheme not in ("http", "https") or not host:
            raise FileRefused("bad_link", "file_url must be an http or https link to the file "
                                          "itself. Nothing was sent.")
        if parts.username or parts.password:
            raise FileRefused("bad_link", "A link with a login in it is not downloaded. Nothing "
                                          "was sent.")
        ip = await resolve(host)
        at = (f"[{ip}]" if ":" in ip else ip) + (f":{port}" if port else "")
        target = urlunsplit((parts.scheme, at, parts.path or "/", parts.query, ""))
        headers = {"Host": host + (f":{port}" if port else ""), "User-Agent": USER_AGENT,
                   "Accept": "*/*", "Accept-Encoding": "identity"}
        try:
            async with httpx.AsyncClient(timeout=20.0, transport=transport,
                                         follow_redirects=False) as client:
                async with client.stream("GET", target, headers=headers,
                                         extensions={"sni_hostname": host}) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        where = resp.headers.get("location")
                        if not where:
                            raise FileRefused("link_failed", "The link redirects nowhere. "
                                                             "Nothing was sent.")
                        url = urljoin(url, where)
                        continue
                    if resp.status_code != 200:
                        raise FileRefused("link_failed", f"The link answered {resp.status_code} "
                                          f"instead of the file (the site may refuse downloads "
                                          f"or the link may have expired). Nothing was sent.")
                    too_big = FileRefused("too_large", f"The file behind the link is larger than "
                                          f"{mb(max_bytes)}, the most this server sends. Nothing "
                                          f"was sent.")
                    declared = resp.headers.get("content-length") or ""
                    if declared.isdigit() and int(declared) > max_bytes:
                        raise too_big
                    chunks, size = [], 0
                    async for chunk in resp.aiter_bytes():
                        size += len(chunk)
                        if size > max_bytes:
                            raise too_big
                        chunks.append(chunk)
                    name = (_disposition_name(resp.headers.get("content-disposition") or "")
                            or unquote(parts.path.rsplit("/", 1)[-1]))
                    ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                    return Fetched(b"".join(chunks), ctype, clean_name(name))
        except httpx.HTTPError as exc:
            raise FileRefused("link_failed", f"The link could not be downloaded "
                                             f"({type(exc).__name__}). Nothing was sent.") from None
    raise FileRefused("link_failed", f"The link redirects more than {MAX_REDIRECTS} times. "
                                     f"Nothing was sent.")


# --- text -------------------------------------------------------------------------------------

def from_text(text: str, name: str) -> Fetched:
    name = clean_name(name)
    if not name or "." not in name:
        raise FileRefused("bad_file", "file_text needs file_name with an extension, like "
                                      "notes.txt or table.csv. Nothing was sent.")
    if not (text or "").strip():
        raise FileRefused("bad_file", "file_text is empty. Nothing was sent.")
    if len(text) > MAX_TEXT_CHARS:
        raise FileRefused("too_large", f"file_text has {len(text)} characters; at most "
                                       f"{MAX_TEXT_CHARS} go in one file. Nothing was sent.")
    ext = "." + name.rsplit(".", 1)[-1].lower()
    ctype = _TEXT_TYPES.get(ext)
    if not ctype:
        raise FileRefused("bad_file", f"file_text makes text files only ({', '.join(sorted(_TEXT_TYPES))}); "
                                      f"{ext} is not one. Nothing was sent.")
    return Fetched(text.encode("utf-8"), ctype, name)


# --- what WhatsApp gets -----------------------------------------------------------------------

_IMAGE_EXT = {"JPEG": ("image/jpeg", ".jpg"), "PNG": ("image/png", ".png")}


def _sniff_image(data: bytes):
    """(format, frames, pixels) when the bytes are a picture Pillow reads, else None."""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as im:
            return im.format or "", int(getattr(im, "n_frames", 1) or 1), im.width * im.height
    except Exception:
        return None


def _convert(data: bytes) -> tuple[bytes, str]:
    """A still picture as PNG (when it has transparency) or JPEG: (bytes, Pillow's format)."""
    from PIL import Image

    with Image.open(io.BytesIO(data)) as im:
        im.load()
        alpha = im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info
        out = io.BytesIO()
        if alpha:
            im.convert("RGBA").save(out, "PNG", optimize=True)
            return out.getvalue(), "PNG"
        im.convert("RGB").save(out, "JPEG", quality=90)
        return out.getvalue(), "JPEG"


def _named(name: str, ext: str, fallback: str) -> str:
    name = clean_name(name)
    if not name:
        return fallback + ext
    stem, dot, old = name.rpartition(".")
    if not dot or len(old) > 5:
        return name + ext
    return name if "." + old.lower() in (ext, ".jpeg" if ext == ".jpg" else ext) else stem + ext


def prepare(got: Fetched, *, name: Optional[str] = None, as_document: bool = False,
            from_link: bool = False) -> Outgoing:
    data = got.data
    if not data:
        raise FileRefused("bad_file", "The file is empty. Nothing was sent.")
    wanted = clean_name(name) or got.name
    head = data[:600].lstrip().lower()
    if from_link and (head.startswith(b"<!doctype html") or head.startswith(b"<html")):
        raise FileRefused("not_a_file", "That link is a web page, not a file. Give the direct "
                                        "link to the image or file itself. Nothing was sent.")
    img = _sniff_image(data)
    if img and not as_document:
        fmt, frames, pixels = img
        if fmt in _IMAGE_EXT and frames == 1:
            mime, ext = _IMAGE_EXT[fmt]
            return Outgoing(data, "image", mime, _named(wanted, ext, "image"))
        if frames == 1 and pixels <= MAX_PIXELS and fmt not in ("PDF", "ICO"):
            try:
                converted, new = _convert(data)
            except Exception:
                converted, new = b"", ""
            if converted:
                mime, ext = _IMAGE_EXT[new]
                return Outgoing(converted, "image", mime, _named(wanted, ext, "image"),
                                note=f"converted from {fmt} so WhatsApp shows it as a picture")
    if img:
        from PIL import Image

        mime = Image.MIME.get(img[0]) or got.content_type or "application/octet-stream"
        ext = mimetypes.guess_extension(mime) or ""
        fallback = _named(wanted, ext, "image") if not wanted or "." not in wanted else wanted
        return Outgoing(data, "document", mime, fallback,
                        note="" if as_document else "sent as a file: WhatsApp would not show "
                                                    "it as a picture")
    guessed = mimetypes.guess_type(wanted)[0] if wanted else None
    mime = got.content_type if got.content_type not in ("", "application/octet-stream",
                                                        "binary/octet-stream") else (guessed or "")
    mime = mime or "application/octet-stream"
    if not wanted or "." not in wanted:
        wanted = (wanted or "file") + (mimetypes.guess_extension(mime) or "")
    if not as_document and (mime == "video/mp4" or data[4:8] == b"ftyp" and wanted.lower().endswith(".mp4")):
        return Outgoing(data, "video", "video/mp4", wanted)
    return Outgoing(data, "document", mime, wanted)
