"""Replace Discord's Threads and Instagram link previews with fuller embeds."""

import asyncio
import io
import os
from dataclasses import dataclass
from types import ModuleType

import aiohttp
import discord
from discord.ext import commands

from core import instagram, social, threads

MAX_LINKS = 3       # per message
MAX_IMAGES = 4      # most Discord will group into one gallery
MAX_VIDEOS = 4
MAX_GALLERY = 10    # items in a Components V2 media gallery
LAYOUT_TEXT = 3500  # Discord caps a layout at 4000 characters across all its text
PARENT_CHARS = 300


@dataclass(frozen=True)
class Site:
    name: str
    reader: ModuleType  # has find_links() and fetch_post()
    color: int
    icons: tuple        # one per count in Post.counts


THREADS = Site("Threads", threads, 0x101010, ("❤️", "💬", "🔁"))
INSTAGRAM = Site("Instagram", instagram, 0xE1306C, ("❤️", "💬"))


def _escape(text: str) -> str:
    return discord.utils.escape_markdown(text)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _description(linked: social.LinkedPost) -> str:
    post, parent = linked.post, linked.parent
    description = _escape(post.text)
    if parent:
        quoted = _clip(parent.text, PARENT_CHARS) or "(media only)"
        lines = [f"**Replying to @{_escape(parent.username)}**", *_escape(quoted).split("\n")]
        description = "\n".join(f"> {line}" for line in lines) + f"\n\n{description}"
    return description


def _author(post: social.Post) -> str:
    return f"@{post.username}" + (" ✅" if post.verified else "")


def _footer(site: Site, post: social.Post, shown_images: int) -> str:
    footer = [f"{icon} {count or 0}" for icon, count in zip(site.icons, post.counts)]
    if len(post.images) > shown_images:
        footer.append(f"+{len(post.images) - shown_images} more images")
    if post.timestamp:
        footer.append(post.timestamp.split("·")[-1].strip())  # date only: time zone unknown
    return " · ".join([site.name, *footer])


def build_embeds(site: Site, linked: social.LinkedPost) -> list[discord.Embed]:
    post = linked.post
    embed = discord.Embed(
        url=linked.url,
        description=_clip(_description(linked), 4096),
        color=site.color,
    )
    embed.set_author(name=_author(post), url=linked.url, icon_url=post.avatar_url or None)
    embed.set_footer(text=_footer(site, post, MAX_IMAGES))

    embeds = [embed]
    if post.images:
        embed.set_image(url=post.images[0])
        # Embeds sharing a URL are shown as one gallery
        for image in post.images[1:MAX_IMAGES]:
            embeds.append(discord.Embed(url=linked.url).set_image(url=image))
    return embeds


def build_layout(site: Site, linked: social.LinkedPost, files: list[discord.File]) -> discord.ui.LayoutView:
    """Components V2 card, used for video posts: unlike an embed it can hold a player."""
    post = linked.post
    card = discord.ui.Container(accent_colour=site.color)

    header = discord.ui.TextDisplay(f"**[{_escape(_author(post))}]({linked.url})**")
    if post.avatar_url:
        card.add_item(discord.ui.Section(header, accessory=discord.ui.Thumbnail(post.avatar_url)))
    else:
        card.add_item(header)

    description = _description(linked)
    if description:
        card.add_item(discord.ui.TextDisplay(_clip(description, LAYOUT_TEXT)))

    missing = len(files) < len(post.videos)
    videos = [f"attachment://{file.filename}" for file in files]
    stills = post.images[:MAX_GALLERY - len(videos)]
    media = stills + videos
    if not media:
        media = post.posters[:1]
    if media:
        card.add_item(discord.ui.MediaGallery(*[discord.MediaGalleryItem(url) for url in media]))
    if missing:
        card.add_item(discord.ui.TextDisplay(f"[Watch the video on {site.name}]({linked.url})"))

    card.add_item(discord.ui.TextDisplay(f"-# {_footer(site, post, len(stills))}"))
    view = discord.ui.LayoutView()
    view.add_item(card)
    return view


class LinkEmbeds(commands.Cog):
    def __init__(self, bot: commands.Bot, sites: list[Site]):
        self.bot = bot
        self.sites = sites
        self.session: aiohttp.ClientSession | None = None

    async def cog_load(self):
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))

    async def cog_unload(self):
        if self.session:
            await self.session.close()

    async def _videos(self, post: social.Post, limit: int) -> list[discord.File]:
        """Attach videos, sharing one upload limit. Signed CDN links expire, files don't."""
        files = []
        for i, url in enumerate(post.videos[:MAX_VIDEOS], 1):
            data = await social.fetch_video(self.session, url, limit)
            if data:
                limit -= len(data)
                files.append(discord.File(io.BytesIO(data), filename=f"video_{i}.mp4"))
        return files

    async def _reply(self, message: discord.Message, site: Site, link: str) -> bool:
        linked = await site.reader.fetch_post(self.session, link)
        if not linked:
            print(f"[embeds] Nothing readable at {link}")
            return False
        limit = message.guild.filesize_limit if message.guild else discord.utils.DEFAULT_FILE_SIZE_LIMIT_BYTES
        try:
            files = await self._videos(linked.post, limit)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            print(f"[embeds] Video download failed for {link}: {e}")
            files = []
        if linked.post.videos:
            # Unlike embed text, layout text can ping, so mentions are switched off
            await message.reply(view=build_layout(site, linked, files), files=files,
                                allowed_mentions=discord.AllowedMentions.none())
        else:
            await message.reply(embeds=build_embeds(site, linked), mention_author=False)
        return True

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return
        links = [(site, link) for site in self.sites
                 for link in site.reader.find_links(message.content)][:MAX_LINKS]
        results = []
        for site, link in links:
            try:
                results.append(await self._reply(message, site, link))
            except (aiohttp.ClientError, asyncio.TimeoutError, discord.HTTPException) as e:
                print(f"[embeds] Failed on {link}: {e}")
                results.append(False)
        # Only hide Discord's previews once every link has a replacement
        if results and all(results):
            try:
                await message.edit(suppress=True)
            except discord.HTTPException as e:  # needs Manage Messages
                print(f"[embeds] Couldn't hide the default preview: {e}")


async def setup(bot: commands.Bot):
    def enabled(name: str) -> bool:
        return os.getenv(name, "").lower() in ("1", "true", "yes")

    sites = [site for site, flag in ((THREADS, "THREADS_EMBEDS"), (INSTAGRAM, "INSTAGRAM_EMBEDS"))
             if enabled(flag)]
    await bot.add_cog(LinkEmbeds(bot, sites))
    print(f"Link embeds enabled: {', '.join(site.name for site in sites)}")
