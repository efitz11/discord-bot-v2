"""Read public Threads posts from the page Meta's own embed widget loads.

No login or API key: ``<post url>/embed`` is served to logged-out clients. It is
page markup rather than an API, so a redesign on Meta's end can break parsing.
"""

import re
from html.parser import HTMLParser
from typing import List, Optional
from urllib.parse import urlsplit

import aiohttp

from core import social
from core.social import LinkedPost, Post

LINK_RE = re.compile(
    r"https?://(?:www\.)?threads\.(?:com|net)/"
    r"(?:@[\w.]+/post/[\w-]+|share/[\w-]+|t/[\w-]+)",
    re.IGNORECASE,
)
_POST_PATH_RE = re.compile(r"^/(@[\w.]+)/post/([\w-]+)")


def find_links(content: str) -> List[str]:
    """Threads post links in a message, in order, without duplicates."""
    return social.find_links(LINK_RE, content)


def canonical_url(url: str) -> Optional[str]:
    """``https://www.threads.com/@user/post/CODE``, or None if not a post URL."""
    parts = urlsplit(url)
    if (parts.hostname or "").removeprefix("www.") not in ("threads.com", "threads.net"):
        return None
    match = _POST_PATH_RE.match(parts.path)
    if not match:
        return None
    return f"https://www.threads.com/{match[1]}/post/{match[2]}"


class _EmbedParser(social.OpenElementParser):
    def __init__(self):
        super().__init__()
        self.posts: List[Post] = []
        self.target: Optional[Post] = None

    def element(self, tag, attrs, classes):
        if "OuterContainer" in classes:
            self.posts.append(Post())
            if "OuterContainerFull" in classes:
                self.target = self.posts[-1]
        if self.posts:
            self._read(self.posts[-1], tag, attrs, classes)

    def _read(self, post, tag, attrs, classes):
        src = attrs.get("src") or ""
        if "VerifiedBadge" in classes:
            post.verified = True
        if "ActionBarIcon" in classes:
            post.counts.append("")
        if tag == "br" and self.inside("BodyTextContainer"):
            post.text += "\n"
        elif tag == "img" and self.inside("AvatarContainer"):
            post.username = post.username or attrs.get("alt", "")
            post.avatar_url = post.avatar_url or src
        elif tag == "img" and any("Media" in c for _, cs in self._stack for c in cs):
            if social.is_media_url(src):
                post.images.append(src)
        elif tag == "source" and any(t == "video" for t, _ in self._stack):
            if social.is_media_url(src):
                post.videos.append(src)

    def handle_data(self, data):
        if not self.posts:
            return
        post = self.posts[-1]
        if self.inside("BodyTextContainer"):
            post.text += data
        elif self.inside("Timestamp"):
            post.timestamp += data.strip()
        elif self.inside("ActionBarCount") and post.counts:
            post.counts[-1] += data.strip()


def parse_embed(html: str, url: str) -> Optional[LinkedPost]:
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
    return LinkedPost(url=url, post=post, parent=parent)


class _MetaParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta: dict = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta" and attrs.get("property"):
            self.meta.setdefault(attrs["property"], attrs.get("content") or "")


def parse_page(html: str, url: str) -> Optional[LinkedPost]:
    """A simpler post from the regular page's link-preview tags.

    For posts Meta won't embed: no avatar, counts, date or parent, and one image.
    """
    parser = _MetaParser()
    parser.feed(html)
    parser.close()
    meta = parser.meta
    # Anything but this exact post (login wall, profile, error page) is ignored
    if canonical_url(meta.get("og:url", "")) != url:
        return None
    post = Post(username=url.split("/@")[1].split("/")[0],
                text=meta.get("og:description", "").strip())
    image = meta.get("og:image", "")
    if social.is_media_url(image):
        post.images.append(image)
    if not (post.text or post.images):
        return None
    return LinkedPost(url=url, post=post)


async def fetch_post(session: aiohttp.ClientSession, link: str) -> Optional[LinkedPost]:
    url = canonical_url(link)
    if not url:
        # /share/ and /t/ links redirect to the real post
        url = canonical_url(await social.redirect_target(session, link))
    if not url:
        return None
    html = await social.fetch_page(session, f"{url}/embed")
    linked = parse_embed(html, url) if html else None
    if linked:
        return linked
    html = await social.fetch_page(session, url)
    return parse_page(html, url) if html else None
