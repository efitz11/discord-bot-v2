import io
import json

import discord

from cogs.link_embeds import INSTAGRAM, build_embeds, build_layout
from core import instagram

CDN = "https://scontent.cdninstagram.com"
URL = "https://www.instagram.com/reel/ABC123/"

PHOTO = f"""<div class="Embed">
  <div class="Header">
    <a class="Avatar"><img src="{CDN}/me.jpg" alt="bob" /></a>
    <div class="HeaderText"><a class="Username"><span class="UsernameText">bob</span>
      <i class="Sprite VerifiedSprite"><u>Verified</u></i></a></div>
  </div>
  <a class="EmbeddedMedia"><img class="EmbeddedMediaImage" src="{CDN}/photo.jpg" /></a>
  <div class="SocialProof"><a>1,261 likes</a></div>
  <div class="Caption"><a class="CaptionUsername">bob</a><br /><br />Line one<br />
<a>#tag</a><div class="CaptionComments"><a>View all 83 comments</a></div></div>
</div>"""


def _with_json(media):
    return PHOTO + "<script>x({" + '"contextJSON":' + json.dumps(json.dumps(
        {"gql_data": {"shortcode_media": media}})) + "})</script>"


def test_find_links_and_canonical_url():
    content = "https://www.instagram.com/reel/ABC123/?evlk=x https://instagram.com/bob/p/Zz_-9 <https://instagram.com/p/no>"
    links = instagram.find_links(content)
    assert links == ["https://www.instagram.com/reel/ABC123", "https://instagram.com/bob/p/Zz_-9"]
    assert instagram.canonical_url(links[0]) == URL
    assert instagram.canonical_url(links[1]) == "https://www.instagram.com/p/Zz_-9/"
    assert instagram.canonical_url("https://www.instagram.com/share/reel/BAx") is None
    assert instagram.canonical_url("https://example.com/p/ABC123") is None


def test_parses_photo_from_markup():
    post = instagram.parse_embed(PHOTO, URL).post
    assert (post.username, post.verified) == ("bob", True)
    assert post.avatar_url == f"{CDN}/me.jpg"
    assert post.images == [f"{CDN}/photo.jpg"]
    assert post.text == "Line one\n\n#tag"
    assert post.counts == ["1,261", "83"]


def test_parses_mixed_carousel_from_json():
    html = _with_json({
        "owner": {"username": "bob"},
        "edge_media_to_caption": {"edges": [{"node": {"text": "Slides"}}]},
        "edge_liked_by": {"count": -1},
        "edge_media_to_comment": {"count": 1200},
        "edge_sidecar_to_children": {"edges": [
            {"node": {"display_url": f"{CDN}/a.jpg"}},
            {"node": {"display_url": f"{CDN}/b.jpg", "video_url": f"{CDN}/b.mp4"}},
        ]},
    })
    post = instagram.parse_embed(html, URL).post
    assert post.text == "Slides"
    assert post.images == [f"{CDN}/a.jpg"]
    assert post.videos == [f"{CDN}/b.mp4"]
    assert post.posters == [f"{CDN}/b.jpg"]
    assert post.counts == ["1,261", "1,200"]


def test_unavailable_post():
    assert instagram.parse_embed('<div class="EmbedIsBroken">Broken</div>', URL) is None


def test_footer():
    embed = build_embeds(INSTAGRAM, instagram.parse_embed(PHOTO, URL))[0]
    assert embed.footer.text == "Instagram · ❤️ 1,261 · 💬 83"
    assert embed.author.name == "@bob ✅"


def test_video_layout_holds_the_player():
    linked = instagram.parse_embed(_with_json({
        "owner": {"username": "bob"},
        "edge_media_to_caption": {"edges": [{"node": {"text": "@everyone look"}}]},
        "display_url": f"{CDN}/poster.jpg", "video_url": f"{CDN}/v.mp4",
    }), URL)
    file = discord.File(io.BytesIO(b"x"), filename="video_1.mp4")

    def media(files):
        card = build_layout(INSTAGRAM, linked, files).to_components()[0]["components"]
        return [i["media"]["url"] for c in card if c["type"] == 12 for i in c["items"]]

    assert media([file]) == ["attachment://video_1.mp4"]
    assert media([]) == [f"{CDN}/poster.jpg"]  # too big to attach
