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


def build_embeds(site: Site, linked: social.LinkedPost) -> list[discord.Embed]:
    post, parent = linked.post, linked.parent

    description = _escape(post.text)
    if parent:
        quoted = _clip(parent.text, PARENT_CHARS) or "(media only)"
        lines = [f"**Replying to @{_escape(parent.username)}**", *_escape(quoted).split("\n")]
        description = "\n".join(f"> {line}" for line in lines) + f"\n\n{description}"

    embed = discord.Embed(
        url=linked.url,
        description=_clip(description, 4096),
        color=site.color,
    )
    name = f"@{post.username}" + (" ✅" if post.verified else "")
    embed.set_author(name=name, url=linked.url, icon_url=post.avatar_url or None)

    footer = [f"{icon} {count or 0}" for icon, count in zip(site.icons, post.counts)]
    if len(post.images) > MAX_IMAGES:
        footer.append(f"+{len(post.images) - MAX_IMAGES} more images")
    if post.timestamp:
        footer.append(post.timestamp.split("·")[-1].strip())  # date only: time zone unknown
    embed.set_footer(text=" · ".join([site.name, *footer]))

    embeds = [embed]
    if post.images:
        embed.set_image(url=post.images[0])
        # Embeds sharing a URL are shown as one gallery
        for image in post.images[1:MAX_IMAGES]:
            embeds.append(discord.Embed(url=linked.url).set_image(url=image))
    return embeds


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
        embeds = build_embeds(site, linked)
        if len(files) < len(linked.post.videos):
            if not linked.post.images and not files and linked.post.posters:
                embeds[0].set_image(url=linked.post.posters[0])
            embeds[0].add_field(name="Video", value=f"[Watch on {site.name}]({linked.url})")
        await message.reply(embeds=embeds, files=files, mention_author=False)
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
