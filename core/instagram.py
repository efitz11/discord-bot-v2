"""Read public Instagram posts and reels from the page Instagram's embed widget loads.

No login or API key. Single photos are only in the page markup; videos and
carousels also carry a JSON block, which is used when present. Neither is an
API, so a redesign on Meta's end can break parsing.
"""

import json
import re
from typing import List, Optional
from urllib.parse import urlsplit

import aiohttp

from core import social
from core.social import LinkedPost, Post

LINK_RE = re.compile(
    r"https?://(?:www\.)?instagram\.com/"
    r"(?:share/(?:(?:p|reel)/)?[\w-]+"
    r"|(?:[\w.]+/)?(?:p|reel|reels|tv)/[\w-]+)",
    re.IGNORECASE,
)
_POST_PATH_RE = re.compile(r"^/(?:[\w.]+/)?(p|reel|reels|tv)/([\w-]+)")
_JSON_RE = re.compile(r'"contextJSON":("(?:[^"\\]|\\.)*")')
_COMMENTS_RE = re.compile(r"View all ([\d,.]+[KM]?) comments")


def find_links(content: str) -> List[str]:
    return social.find_links(LINK_RE, content)


def canonical_url(url: str) -> Optional[str]:
    """``https://www.instagram.com/p|reel/CODE/``, or None if not a post URL."""
    parts = urlsplit(url)
    if (parts.hostname or "").removeprefix("www.") != "instagram.com":
        return None
    match = _POST_PATH_RE.match(parts.path)
    if not match or parts.path.startswith("/share/"):
        return None
    kind = "reel" if match[1].startswith("reel") else "p"
    return f"https://www.instagram.com/{kind}/{match[2]}/"


class _EmbedParser(social.OpenElementParser):
    def __init__(self):
        super().__init__()
        self.post = Post()
        self.likes = ""
        self.comments = ""

    def element(self, tag, attrs, classes):
        src = attrs.get("src") or ""
        if "VerifiedSprite" in classes and self.inside("HeaderText"):
            self.post.verified = True
        if tag == "br" and self.inside("Caption"):
            self.post.text += "\n"
        elif tag == "img" and self.inside("Avatar"):
            self.post.avatar_url = self.post.avatar_url or src
        elif tag == "img" and "EmbeddedMediaImage" in classes and social.is_media_url(src):
            self.post.images.append(src)

    def handle_data(self, data):
        if self.inside("UsernameText"):
            self.post.username += data.strip()
        elif self.inside("CaptionComments"):
            match = _COMMENTS_RE.search(data)
            if match:
                self.comments = match[1]
        elif self.inside("CaptionUsername"):
            return
        elif self.inside("Caption"):
            self.post.text += data
        elif self.inside("SocialProof"):
            match = re.match(r"\s*([\d,.]+[KM]?) likes?", data)
            if match:
                self.likes = match[1]


def _media_json(html: str) -> Optional[dict]:
    match = _JSON_RE.search(html)
    if not match:
        return None
    try:
        data = json.loads(json.loads(match[1]))
        return (data.get("gql_data") or {}).get("shortcode_media")
    except (ValueError, AttributeError):
        return None


def _count(media: dict, key: str) -> str:
    number = (media.get(key) or {}).get("count")
    # -1 means the author hid it
    return f"{number:,}" if isinstance(number, int) and number >= 0 else ""


def _apply_json(post: Post, media: dict):
    owner = media.get("owner") or {}
    post.username = owner.get("username") or post.username
    post.avatar_url = owner.get("profile_pic_url") or post.avatar_url
    post.verified = post.verified or bool(owner.get("is_verified"))
    captions = (media.get("edge_media_to_caption") or {}).get("edges") or []
    if captions:
        post.text = captions[0]["node"].get("text", "")

    slides = (media.get("edge_sidecar_to_children") or {}).get("edges") or []
    nodes = [slide["node"] for slide in slides] or [media]
    post.images = []
    for node in nodes:
        picture, video = node.get("display_url") or "", node.get("video_url") or ""
        if social.is_media_url(video):
            post.videos.append(video)
            if social.is_media_url(picture):
                post.posters.append(picture)
        elif social.is_media_url(picture):
            post.images.append(picture)


def parse_embed(html: str, url: str) -> Optional[LinkedPost]:
    """Parse an embed page. None if the post is unavailable or unrecognised."""
    parser = _EmbedParser()
    parser.feed(html)
    parser.close()
    post, likes, comments = parser.post, parser.likes, parser.comments
    media = _media_json(html)
    if media:
        _apply_json(post, media)
        likes = _count(media, "edge_liked_by") or likes
        comments = _count(media, "edge_media_to_comment") or comments
    post.text = post.text.strip()
    post.counts = [likes, comments]
    if not post.username or not (post.images or post.videos):
        return None
    return LinkedPost(url=url, post=post)


async def fetch_post(session: aiohttp.ClientSession, link: str) -> Optional[LinkedPost]:
    url = canonical_url(link)
    if not url:
        url = canonical_url(await social.redirect_target(session, link))
    if not url:
        return None
    html = await social.fetch_page(session, f"{url}embed/captioned/")
    return parse_embed(html, url) if html else None
