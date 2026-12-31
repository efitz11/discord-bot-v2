"""Replace Discord's Threads link preview with a fuller embed."""

import asyncio
import io

import aiohttp
import discord
from discord.ext import commands

from core import threads

MAX_LINKS = 3       # per message
MAX_IMAGES = 4      # most Discord will group into one gallery
MAX_VIDEOS = 4
PARENT_CHARS = 300
THREADS_BLACK = 0x101010


def _escape(text: str) -> str:
    return discord.utils.escape_markdown(text)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def build_embeds(thread: threads.Thread) -> list[discord.Embed]:
    post, parent = thread.post, thread.parent

    description = _escape(post.text)
    if parent:
        quoted = _clip(parent.text, PARENT_CHARS) or "(media only)"
        lines = [f"**Replying to @{_escape(parent.username)}**", *_escape(quoted).split("\n")]
        description = "\n".join(f"> {line}" for line in lines) + f"\n\n{description}"

    embed = discord.Embed(
        url=thread.url,
        description=_clip(description, 4096),
        color=THREADS_BLACK,
    )
    name = f"@{post.username}" + (" ✅" if post.verified else "")
    embed.set_author(name=name, url=thread.url, icon_url=post.avatar_url or None)

    footer = [f"{icon} {count or 0}" for icon, count in zip(("❤️", "💬", "🔁"), post.counts)]
    if len(post.images) > MAX_IMAGES:
        footer.append(f"+{len(post.images) - MAX_IMAGES} more images")
    if post.timestamp:
        footer.append(post.timestamp.split("·")[-1].strip())  # date only: time zone unknown
    embed.set_footer(text=" · ".join(["Threads", *footer]))

    embeds = [embed]
    if post.images:
        embed.set_image(url=post.images[0])
        # Embeds sharing a URL are shown as one gallery
        for image in post.images[1:MAX_IMAGES]:
            embeds.append(discord.Embed(url=thread.url).set_image(url=image))
    return embeds


class ThreadsEmbeds(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.session: aiohttp.ClientSession | None = None

    async def cog_load(self):
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))

    async def cog_unload(self):
        if self.session:
            await self.session.close()

    async def _videos(self, post: threads.ThreadsPost, limit: int) -> list[discord.File]:
        """Attach videos, sharing one upload limit. Signed CDN links expire, files don't."""
        files = []
        for i, url in enumerate(post.videos[:MAX_VIDEOS], 1):
            data = await threads.fetch_video(self.session, url, limit)
            if data:
                limit -= len(data)
                files.append(discord.File(io.BytesIO(data), filename=f"threads_{i}.mp4"))
        return files

    async def _reply(self, message: discord.Message, link: str) -> bool:
        thread = await threads.fetch_thread(self.session, link)
        if not thread:
            print(f"[threads] Nothing readable at {link}")
            return False
        limit = message.guild.filesize_limit if message.guild else discord.utils.DEFAULT_FILE_SIZE_LIMIT_BYTES
        try:
            files = await self._videos(thread.post, limit)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            print(f"[threads] Video download failed for {link}: {e}")
            files = []
        embeds = build_embeds(thread)
        if len(files) < len(thread.post.videos):
            embeds[0].add_field(name="Video", value=f"[Watch on Threads]({thread.url})")
        await message.reply(embeds=embeds, files=files, mention_author=False)
        return True

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return
        links = threads.find_links(message.content)[:MAX_LINKS]
        results = []
        for link in links:
            try:
                results.append(await self._reply(message, link))
            except (aiohttp.ClientError, asyncio.TimeoutError, discord.HTTPException) as e:
                print(f"[threads] Failed on {link}: {e}")
                results.append(False)
        # Only hide Discord's previews once every link has a replacement
        if results and all(results):
            try:
                await message.edit(suppress=True)
            except discord.HTTPException as e:  # needs Manage Messages
                print(f"[threads] Couldn't hide the default preview: {e}")


async def setup(bot: commands.Bot):
    await bot.add_cog(ThreadsEmbeds(bot))
