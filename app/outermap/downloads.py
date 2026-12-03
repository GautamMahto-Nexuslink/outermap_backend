"""downloads."""

import asyncio
import re
import urllib.parse
from pathlib import Path
from typing import Any, Optional
import httpx
from .config import IMAGE_DOWNLOAD_DIR, _BING_CACHED_COPY, _BROWSER_HEADERS, _HEADERS, _IMAGE_EXTENSIONS, _MAX_IMAGE_BYTES, _SAVED_IMAGE_SUFFIXES, _THUMB_PREFIX
from .runtime import _slot
from .bing import _host


# ── Image downloads ───────────────────────────────────────────────────────────

def _folder_name(name: str) -> str:
    """`name` with characters that are invalid in file names removed."""
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name).strip(" .") or "unnamed"


async def _download_image(client: httpx.AsyncClient, url: str) -> Optional[tuple[bytes, str]]:
    """(content, extension) of an image URL, or None if it isn't a usable image.

    Falls back to Bing's cached copy when the original can't be downloaded
    (e.g. its site is blocked by a firewall).
    """
    if downloaded := await _download_one(client, url):
        return downloaded
    if cached := _BING_CACHED_COPY.get(url):
        return await _download_one(client, cached)
    return None


async def _download_one(client: httpx.AsyncClient, url: str) -> Optional[tuple[bytes, str]]:
    # Wikimedia wants the contact User-Agent; other sites expect a browser.
    headers = _HEADERS if _host(url).endswith(("wikimedia.org", "wikipedia.org")) else _BROWSER_HEADERS
    async with _slot("download"):
        try:
            resp = await client.get(url, headers=headers)
        except Exception:
            return None
    ext = _IMAGE_EXTENSIONS.get(resp.headers.get("content-type", "").split(";")[0].strip().lower())
    if resp.status_code != 200 or not ext or len(resp.content) > _MAX_IMAGE_BYTES:
        return None
    return resp.content, ext


def _image_file_name(url: str, ext: str) -> str:
    """The image's own file name from its URL, ending in `ext` (the served type)."""
    name = _THUMB_PREFIX.sub("", urllib.parse.unquote(urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]))
    stem = _folder_name(Path(name).stem if Path(name).suffix.lower() in _SAVED_IMAGE_SUFFIXES else name)
    return stem[:150] + ext


async def _save_images(client: httpx.AsyncClient, folder: Path, urls: list[str]) -> None:
    """Save `urls` into `folder` under their original file names.

    Images saved by an earlier call are removed first, so the folder always
    matches the latest response. Clashing names get " (2)", " (3)", ….
    """
    downloads = await asyncio.gather(*[_download_image(client, u) for u in urls])
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.iterdir():
        if old.is_file() and old.suffix.lower() in _SAVED_IMAGE_SUFFIXES:
            old.unlink()
    for url, download in zip(urls, downloads):
        if not download:
            continue
        content, ext = download
        path = folder / _image_file_name(url, ext)
        n = 2
        while path.exists():
            path = path.with_stem(f"{Path(_image_file_name(url, ext)).stem} ({n})")
            n += 1
        path.write_bytes(content)


async def _save_all_images(location_name: str, park_urls: list[str], trails: list[tuple[str, list[str]]]) -> None:
    """Park images into <park>/images, each trail's into <park>/<trail>."""
    park_dir = IMAGE_DOWNLOAD_DIR / _folder_name(location_name)
    jobs = [(park_dir / "images", park_urls)] + [(park_dir / _folder_name(name), urls) for name, urls in trails]
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        await asyncio.gather(*[_save_images(client, folder, urls) for folder, urls in jobs])
