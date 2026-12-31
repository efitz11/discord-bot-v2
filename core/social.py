"""Pieces shared by the Threads and Instagram link readers."""

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import List, Optional
from urllib.parse import urlsplit

import aiohttp
from yarl import URL

USER_AGENT = "natsbot/1.0"

# <url> and ||url|| are how people ask Discord not to preview a link
_HIDDEN_RE = re.compile(r"\|\|.*?\|\||<https?://[^>\s]*>", re.DOTALL)
_MEDIA_HOSTS = (".cdninstagram.com", ".fbcdn.net")
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input",
             "link", "meta", "source", "track", "wbr"}


@dataclass
class Post:
    username: str = ""
    avatar_url: str = ""
    verified: bool = False
    text: str = ""
    timestamp: str = ""
    images: List[str] = field(default_factory=list)
    videos: List[str] = field(default_factory=list)
    # Video thumbnails, shown if the video itself can't be attached
    posters: List[str] = field(default_factory=list)
    # like, reply, repost, share; Instagram only has the first two
    counts: List[str] = field(default_factory=list)


@dataclass
class LinkedPost:
    url: str
    post: Post
    parent: Optional[Post] = None


class OpenElementParser(HTMLParser):
    """HTMLParser that knows which elements are currently open."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._stack: list = []  # (tag, class set)

    def inside(self, name: str) -> bool:
        return any(name in classes for _, classes in self._stack)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set((attrs.get("class") or "").split())
        self.element(tag, attrs, classes)
        if tag not in VOID_TAGS:
            self._stack.append((tag, classes))

    def element(self, tag: str, attrs: dict, classes: set):
        """Called for each element, before it is added to the open stack."""

    def handle_endtag(self, tag):
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                del self._stack[i:]
                return


def find_links(pattern: re.Pattern, content: str) -> List[str]:
    """Links matching ``pattern`` that weren't hidden, in order, without duplicates."""
    return list(dict.fromkeys(pattern.findall(_HIDDEN_RE.sub(" ", content))))


def is_media_url(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and (parts.hostname or "").endswith(_MEDIA_HOSTS)


async def redirect_target(session: aiohttp.ClientSession, link: str) -> str:
    """Where a share link points, without following it anywhere."""
    async with session.get(link, headers={"User-Agent": USER_AGENT}, allow_redirects=False) as resp:
        return resp.headers.get("Location", "")


async def fetch_page(session: aiohttp.ClientSession, url: str) -> Optional[str]:
    async with session.get(url, headers={"User-Agent": USER_AGENT}) as resp:
        return await resp.text() if resp.status == 200 else None


async def fetch_video(session: aiohttp.ClientSession, url: str, limit: int) -> Optional[bytes]:
    """Video bytes, or None if it is larger than ``limit`` or can't be fetched."""
    if not is_media_url(url):
        return None
    # encoded=True: re-quoting a signed CDN URL gets "URL signature mismatch"
    async with session.get(URL(url, encoded=True), headers={"User-Agent": USER_AGENT}) as resp:
        if resp.status != 200 or (resp.content_length or 0) > limit:
            return None
        data = bytearray()
        async for chunk in resp.content.iter_chunked(64 * 1024):
            data += chunk
            if len(data) > limit:
                return None
        return bytes(data)
