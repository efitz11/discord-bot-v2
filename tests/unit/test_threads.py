from core import threads
from cogs.link_embeds import THREADS, build_embeds

CDN = "https://scontent.cdninstagram.com"
URL = "https://www.threads.com/@bob/post/ABC123"


def _post(user, text, media="", full=False):
    cls = "OuterContainer OuterContainerFull" if full else "OuterContainer"
    return f"""<div><div class="{cls}">
      <div class="AvatarContainer"><a><img src="{CDN}/{user}.jpg" alt="{user}" /></a></div>
      <span class="BodyTextContainer"><span>{text}</span></span>{media}
      <div class="PostDateContainer"><span class="Timestamp">5:56 AM · Dec 31, 2026</span></div>
      <div class="ActionBarContainer">
        <span class="ActionBarIcon"><svg><path/></svg><span class="ActionBarCount">35</span></span>
        <span class="ActionBarIcon"><svg/></span>
        <span class="ActionBarIcon"><svg/><span class="ActionBarCount">6</span></span>
      </div></div></div>"""


def _images(n):
    imgs = "".join(f'<div class="MediaScrollImageContainer"><img src="{CDN}/{i}.jpg"/></div>' for i in range(n))
    return f'<div class="MediaContainer">{imgs}</div>'


def test_find_links_skips_hidden_and_duplicates():
    content = f"{URL}?x=1 and {URL} <{URL}9> ||{URL}8|| https://threads.net/share/Zz-1"
    assert threads.find_links(content) == [URL, "https://threads.net/share/Zz-1"]


def test_canonical_url_rejects_other_hosts():
    assert threads.canonical_url("https://threads.net/@bob/post/ABC123?xmt=1") == URL
    assert threads.canonical_url("https://example.com/@bob/post/ABC123") is None
    assert threads.canonical_url("https://www.threads.com/@bob") is None


def test_parses_reply_with_images():
    html = _post("alice", "Question?") + _post("bob", "It&#039;s<br />here", _images(2), full=True)
    thread = threads.parse_embed(html, URL)
    assert thread.parent.username == "alice"
    assert thread.parent.text == "Question?"
    assert thread.post.username == "bob"
    assert thread.post.text == "It's\nhere"
    assert thread.post.images == [f"{CDN}/0.jpg", f"{CDN}/1.jpg"]
    assert thread.post.counts == ["35", "", "6"]


def test_parses_video():
    video = f'<div class="SingleInnerMediaContainerVideo"><video><source src="{CDN}/v.mp4"/></video></div>'
    thread = threads.parse_embed(_post("bob", "Clip", video, full=True), URL)
    assert thread.parent is None
    assert thread.post.videos == [f"{CDN}/v.mp4"]


def test_unavailable_post():
    html = '<div class="EmbedError"><span class="ErrorText">Thread not available</span></div>'
    assert threads.parse_embed(html, URL) is None


def test_build_embeds_gallery_and_footer():
    html = _post("alice", "Question?") + _post("bob", "*hi*", _images(6), full=True)
    embeds = build_embeds(THREADS, threads.parse_embed(html, URL))
    assert len(embeds) == 4
    assert {e.url for e in embeds} == {URL}
    assert embeds[0].description == "> **Replying to @alice**\n> Question?\n\n\\*hi\\*"
    assert embeds[0].footer.text == "Threads · ❤️ 35 · 💬 0 · 🔁 6 · +2 more images · Dec 31, 2026"


def _page(url, text="Horrifying.\nTruly"):
    return (f'<meta property="og:url" content="{url}" /><meta property="og:description" content="{text}" />'
            f'<meta property="og:image" content="{CDN}/p.jpg?a=1&amp;b=2" />')


def test_fallback_reads_link_preview_tags():
    linked = threads.parse_page(_page("https://www.threads.com/&#064;bob/post/ABC123"), URL)
    assert linked.post.username == "bob"
    assert linked.post.text == "Horrifying.\nTruly"
    assert linked.post.images == [f"{CDN}/p.jpg?a=1&b=2"]
    assert build_embeds(THREADS, linked)[0].footer.text == "Threads"


def test_fallback_ignores_other_pages():
    assert threads.parse_page(_page("https://www.threads.com/&#064;bob"), URL) is None
    assert threads.parse_page(_page("https://www.threads.com/login"), URL) is None
