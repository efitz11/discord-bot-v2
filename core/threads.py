"""Read public Threads posts from the page Meta's own embed widget loads.

No login or API key: ``<post url>/embed`` is served to logged-out clients. It is
page markup rather than an API, so a redesign on Meta's end can break parsing.
"""

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import List, Optional
from urllib.parse import urlsplit

import aiohttp
from yarl import URL

USER_AGENT = "natsbot/1.0"

LINK_RE = re.compile(
    r"https?://(?:www\.)?threads\.(?:com|net)/"
    r"(?:@[\w.]+/post/[\w-]+|share/[\w-]+|t/[\w-]+)",
    re.IGNORECASE,
)
_POST_PATH_RE = re.compile(r"^/(@[\w.]+)/post/([\w-]+)")
# <url> and ||url|| are how people ask Discord not to preview a link
_HIDDEN_RE = re.compile(r"\|\|.*?\|\||<https?://[^>\s]*>", re.DOTALL)
_MEDIA_HOSTS = (".cdninstagram.com", ".fbcdn.net")
_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input",
              "link", "meta", "source", "track", "wbr"}


@dataclass
class ThreadsPost:
    username: str = ""
    avatar_url: str = ""
    verified: bool = False
    text: str = ""
    timestamp: str = ""
    images: List[str] = field(default_factory=list)
    videos: List[str] = field(default_factory=list)
    # like, reply, repost, share
    counts: List[str] = field(default_factory=list)


@dataclass
class Thread:
    url: str
    post: ThreadsPost
    parent: Optional[ThreadsPost] = None


def find_links(content: str) -> List[str]:
    """Threads post links in a message, in order, without duplicates."""
    return list(dict.fromkeys(LINK_RE.findall(_HIDDEN_RE.sub(" ", content))))


def is_media_url(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and (parts.hostname or "").endswith(_MEDIA_HOSTS)


def canonical_url(url: str) -> Optional[str]:
    """``https://www.threads.com/@user/post/CODE``, or None if not a post URL."""
    parts = urlsplit(url)
    if (parts.hostname or "").removeprefix("www.") not in ("threads.com", "threads.net"):
        return None
    match = _POST_PATH_RE.match(parts.path)
    if not match:
        return None
    return f"https://www.threads.com/{match[1]}/post/{match[2]}"


class _EmbedParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.posts: List[ThreadsPost] = []
        self.target: Optional[ThreadsPost] = None
        self._stack: list = []  # (tag, class set) of open elements

    def _inside(self, name: str) -> bool:
        return any(name in classes for _, classes in self._stack)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set((attrs.get("class") or "").split())

        if "OuterContainer" in classes:
            self.posts.append(ThreadsPost())
            if "OuterContainerFull" in classes:
                self.target = self.posts[-1]

        if self.posts:
            self._read(self.posts[-1], tag, attrs, classes)

        if tag not in _VOID_TAGS:
            self._stack.append((tag, classes))

    def _read(self, post, tag, attrs, classes):
        src = attrs.get("src") or ""
        if "VerifiedBadge" in classes:
            post.verified = True
        if "ActionBarIcon" in classes:
            post.counts.append("")
        if tag == "br" and self._inside("BodyTextContainer"):
            post.text += "\n"
        elif tag == "img" and self._inside("AvatarContainer"):
            post.username = post.username or attrs.get("alt", "")
            post.avatar_url = post.avatar_url or src
        elif tag == "img" and any("Media" in c for _, cs in self._stack for c in cs):
            if is_media_url(src):
                post.images.append(src)
        elif tag == "source" and any(t == "video" for t, _ in self._stack):
            if is_media_url(src):
                post.videos.append(src)

    def handle_endtag(self, tag):
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                del self._stack[i:]
                return

    def handle_data(self, data):
        if not self.posts:
            return
        post = self.posts[-1]
        if self._inside("BodyTextContainer"):
            post.text += data
        elif self._inside("Timestamp"):
            post.timestamp += data.strip()
        elif self._inside("ActionBarCount") and post.counts:
            post.counts[-1] += data.strip()


def parse_embed(html: str, url: str) -> Optional[Thread]:
    """Parse an embed page. None if the post is unavailable or unrecognised."""
    parser = _EmbedParser()
    parser.feed(html)
    parser.close()
    if not parser.posts:
        return None
    post = parser.target or parser.posts[-1]
    index = next(i for i, p in enumerate(parser.posts) if p is post)
    parent = parser.posts[index - 1] if index else None
    for p in (post, parent):
        if p:
            p.text = p.text.strip()
    if not post.username or not (post.text or post.images or post.videos):
        return None
    return Thread(url=url, post=post, parent=parent)


async def fetch_thread(session: aiohttp.ClientSession, link: str) -> Optional[Thread]:
    headers = {"User-Agent": USER_AGENT}
    url = canonical_url(link)
    if not url:
        # /share/ and /t/ links redirect to the real post
        async with session.get(link, headers=headers, allow_redirects=False) as resp:
            url = canonical_url(resp.headers.get("Location", ""))
        if not url:
            return None
    async with session.get(f"{url}/embed", headers=headers) as resp:
        if resp.status != 200:
            return None
        return parse_embed(await resp.text(), url)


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
