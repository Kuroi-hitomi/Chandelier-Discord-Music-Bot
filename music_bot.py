"""Chandelier 音乐机器人。

所有指令同时支持文字前缀 `c.xxx` 和斜杠指令 `/xxx`（hybrid command）。
歌曲来源：YouTube 链接、YouTube 歌单链接，或者直接输入关键词搜索。
"""

from __future__ import annotations

import asyncio
import logging
import os
import queue
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import discord
import yt_dlp
from discord.ext import commands
from dotenv import load_dotenv

log = logging.getLogger("music_bot")

BASE_DIR = Path(__file__).resolve().parent
PREFIX = "c."
EMBED_COLOR = 0x3498DB
# 语音频道里没有真人后，等待多久再离开（秒）。留一点余量，避免有人掉线重连时机器人就走了。
EMPTY_CHANNEL_TIMEOUT = 60
QUEUE_PAGE_SIZE = 10
# 歌单里这些条目已经无法播放，添加时直接跳过。
UNAVAILABLE_TITLES = {"[Private video]", "[Deleted video]", "[Unavailable video]"}

FFMPEG_OPTIONS = '-vn -filter:a "volume=0.25"'
# 歌曲播放不到这么多秒就结束，而且不是被 skip 的，就当作播放失败提示出来
EARLY_END_SECONDS = 3

# 预缓冲：先攒够这么多秒的音频再开始播放。discord.py 从第一次读音频就开始计时，
# 如果第一个包要等 yt-dlp/ffmpeg 加载几秒，它会以为自己落后了、连续狂发包去追，
# 听起来就是开头被跳过几秒、然后一段倍速。
FRAMES_PER_SECOND = 50  # 每个 Opus 包 20ms
PREBUFFER_SECONDS = 3
PREBUFFER_TIMEOUT = 30  # 等这么久还没攒够就直接开始放
MAX_BUFFER_SECONDS = 60  # 后台最多提前读这么多，避免长视频占太多内存


def find_ffmpeg() -> str:
    """优先用系统 PATH 里的 ffmpeg，找不到再用项目目录里自带的 ffmpeg.exe。"""
    found = shutil.which("ffmpeg")
    if found:
        return found
    for candidate in (BASE_DIR / "ffmpeg.exe", BASE_DIR / "ffmpeg" / "bin" / "ffmpeg.exe"):
        if candidate.is_file():
            return str(candidate)
    raise RuntimeError("找不到 ffmpeg：请安装 ffmpeg 并加入 PATH")


def _temp_cookie_copy() -> str | None:
    """复制一份 cookies.txt 给这一次 yt-dlp 用。

    服务器 IP 被 YouTube 要求“登录验证”时，要在项目目录放一个 cookies.txt。
    yt-dlp 用完会把 cookies 写回文件；好几个 yt-dlp 同时写同一个文件可能把它写坏，
    所以每次都用一份临时副本，原文件只读不写。
    """
    source = BASE_DIR / "cookies.txt"
    if not source.is_file():
        return None
    fd, path = tempfile.mkstemp(prefix="music-bot-cookies-", suffix=".txt")  # 权限 600
    with os.fdopen(fd, "wb") as f:
        f.write(source.read_bytes())
    return path


def _remove_quietly(path: str | None):
    if path:
        try:
            os.unlink(path)
        except OSError:
            pass


@contextmanager
def youtube_dl(**extra):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "default_search": "ytsearch",
    }
    cookie_file = _temp_cookie_copy()
    if cookie_file:
        opts["cookiefile"] = cookie_file
    opts.update(extra)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            yield ydl
    finally:
        _remove_quietly(cookie_file)


def format_duration(seconds: int | float | None) -> str:
    if not seconds:
        return "直播/未知"
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02}:{secs:02}" if hours else f"{minutes}:{secs:02}"


@dataclass
class Track:
    title: str
    url: str  # 视频页面地址；真正的音频流地址在播放前才去取，避免过期
    duration: int | None
    requester: str

    @property
    def link(self) -> str:
        return f"[{self.title}]({self.url})"


@dataclass
class ResolveResult:
    tracks: list[Track]
    playlist_title: str | None = None


def is_url(text: str) -> bool:
    return text.startswith(("http://", "https://"))


def _blocking_resolve(query: str, requester: str) -> ResolveResult:
    """把链接/关键词变成 Track 列表（在线程池里运行）。

    - 普通视频链接：只取这一首（带 &list= 的单曲链接也只放这一首）
    - 歌单链接（youtube.com/playlist?list=...）：按歌单顺序取出全部歌曲，只读列表，不逐首解析
    - 关键词：取 YouTube 搜索结果第一条
    """
    target = query if is_url(query) else f"ytsearch1:{query}"
    with youtube_dl(extract_flat="in_playlist") as ydl:
        info = ydl.extract_info(target, download=False)
    if info is None:
        return ResolveResult([])

    if info.get("_type") == "playlist":
        tracks = []
        for entry in info.get("entries") or []:
            if not entry or entry.get("title") in UNAVAILABLE_TITLES:
                continue
            url = entry.get("webpage_url") or entry.get("url")
            if not url:
                continue
            if not is_url(url) and entry.get("id"):
                url = f"https://www.youtube.com/watch?v={entry['id']}"
            tracks.append(Track(entry.get("title") or url, url, entry.get("duration"), requester))
        # 搜索结果在 yt-dlp 里也是一个“歌单”，但不算用户点的歌单
        playlist_title = (info.get("title") or "歌单") if is_url(query) else None
        return ResolveResult(tracks, playlist_title)

    url = info.get("webpage_url") or info.get("original_url") or query
    return ResolveResult([Track(info.get("title") or url, url, info.get("duration"), requester)])


_default_thread_excepthook = threading.excepthook


def _ignore_pipe_writer_errors(args):
    # 切歌/停止时 ffmpeg 先被关掉，discord.py 往 ffmpeg 写数据的线程随后读到结尾去关闭管道，
    # 会抛 BrokenPipeError（ffmpeg 已退出）或 AttributeError（管道已被清理）。
    # 这个线程本来就要结束了，不影响播放，只是会在日志里刷一大段报错。
    if (
        issubclass(args.exc_type, (BrokenPipeError, AttributeError))
        and args.thread is not None
        and args.thread.name.startswith("popen-stdin-writer")
    ):
        return
    _default_thread_excepthook(args)


threading.excepthook = _ignore_pipe_writer_errors


class YtDlpAudio(discord.FFmpegOpusAudio):
    """让 yt-dlp 自己下载音频，再通过管道交给 ffmpeg 转成 Opus。

    以前是把 yt-dlp 解析出的音频地址直接交给 ffmpeg 去下载，但 YouTube 对某些客户端
    （比如带 cookies 时用的 TV 客户端）只接受 yt-dlp 那种分段下载的请求，ffmpeg 直接请求会 403。
    """

    def __init__(self, page_url: str, ffmpeg_path: str):
        self._cookie_file = _temp_cookie_copy()
        cmd = [
            sys.executable, "-m", "yt_dlp",
            "--quiet", "--no-warnings", "--no-playlist", "--no-progress",
            "-f", "bestaudio/best",
            "-o", "-",
        ]
        if self._cookie_file:
            cmd += ["--cookies", self._cookie_file]
        cmd += ["--", page_url]

        self._stderr_tail: list[str] = []
        self._ytdlp = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stderr_thread.start()
        try:
            super().__init__(self._ytdlp.stdout, pipe=True, executable=ffmpeg_path, options=FFMPEG_OPTIONS)
        except Exception:
            self._stop_ytdlp()
            raise

        # 后台线程不停地从 ffmpeg 读 Opus 包放进缓冲区，播放线程只从缓冲区取
        self._buffer: queue.Queue[bytes] = queue.Queue(maxsize=MAX_BUFFER_SECONDS * FRAMES_PER_SECOND)
        self._buffer_ready = threading.Event()
        self._closing = threading.Event()
        self._reader_thread = threading.Thread(target=self._fill_buffer, daemon=True)
        self._reader_thread.start()

    def _fill_buffer(self):
        prebuffer_frames = PREBUFFER_SECONDS * FRAMES_PER_SECOND
        try:
            while not self._closing.is_set():
                data = super().read()
                if not self._put(data) or not data:
                    return  # 正在关闭，或者歌曲读完了（b'' 会让播放正常结束）
                if self._buffer.qsize() >= prebuffer_frames:
                    self._buffer_ready.set()
        except Exception:
            log.exception("读取音频时出错")
            self._put(b"")
        finally:
            self._buffer_ready.set()

    def _put(self, data: bytes) -> bool:
        while not self._closing.is_set():
            try:
                self._buffer.put(data, timeout=0.5)
                return True
            except queue.Full:
                continue
        return False

    def wait_until_buffered(self) -> int:
        """阻塞直到缓冲了 PREBUFFER_SECONDS 秒（或歌曲已读完/超时），返回已缓冲的包数。"""
        self._buffer_ready.wait(PREBUFFER_TIMEOUT)
        return self._buffer.qsize()

    def read(self) -> bytes:
        while not self._closing.is_set():
            try:
                return self._buffer.get(timeout=0.5)
            except queue.Empty:
                if not self._reader_thread.is_alive():
                    return b""
        return b""

    def _drain_stderr(self):
        for raw in self._ytdlp.stderr:
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                log.warning("[yt-dlp] %s", line)
                self._stderr_tail = (self._stderr_tail + [line])[-20:]

    def failure_reason(self) -> str | None:
        """yt-dlp 报错时返回错误信息（被 skip/stop 杀掉的不算失败）。会阻塞最多 2 秒。"""
        self._stderr_thread.join(timeout=2)
        errors = [line for line in self._stderr_tail if "ERROR" in line]
        return errors[-1] if errors else None

    def _stop_ytdlp(self):
        if self._ytdlp.poll() is None:
            self._ytdlp.kill()
            try:
                self._ytdlp.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        if self._ytdlp.stdout:
            self._ytdlp.stdout.close()
        _remove_quietly(self._cookie_file)
        self._cookie_file = None

    def cleanup(self):
        self._closing.set()  # 让缓冲线程退出
        try:
            super().cleanup()
        finally:
            self._stop_ytdlp()


def humans_in(channel, bot_user) -> list[int]:
    """语音频道里除了机器人以外的成员 ID。"""
    if channel is None:
        return []
    guild = channel.guild
    humans = []
    for user_id in channel.voice_states:
        if bot_user and user_id == bot_user.id:
            continue
        member = guild.get_member(user_id)
        if member is not None and member.bot:
            continue
        humans.append(user_id)
    return humans


def _short_error(exc: BaseException) -> str:
    text = str(exc).strip() or type(exc).__name__
    text = text.replace("`", "'")
    return text if len(text) <= 180 else text[:177] + "..."


class UserFacingError(commands.CommandError):
    """直接把错误文字回复给用户。"""


class GuildPlayer:
    """一个服务器的播放状态：当前歌曲、待播队列、循环开关。"""

    def __init__(self, bot: MusicBot, guild: discord.Guild):
        self.bot = bot
        self.guild = guild
        self.queue: list[Track] = []
        self.current: Track | None = None
        self.loop_one = False
        self.text_channel: discord.abc.Messageable | None = None
        self._lock = asyncio.Lock()
        # 每次 stop/leave 都让代数 +1，旧歌曲结束时的回调发现代数变了就不会再去放下一首
        self._generation = 0
        self._skip_requested = False
        self._empty_leave_task: asyncio.Task | None = None
        self._source: YtDlpAudio | None = None
        self._started_at = 0.0

    @property
    def voice(self) -> discord.VoiceClient | None:
        return self.guild.voice_client  # type: ignore[return-value]

    async def announce(self, content: str | None = None, *, embed: discord.Embed | None = None):
        if self.text_channel is None:
            return
        try:
            await self.text_channel.send(content, embed=embed)
        except discord.HTTPException as exc:
            log.warning("[%s] 发送消息失败：%s", self.guild.name, exc)

    def reset(self):
        """清空队列和当前歌曲，并让正在播放的歌曲结束后不再自动接下一首。"""
        self._generation += 1
        self.queue.clear()
        self.current = None
        self.loop_one = False
        self._skip_requested = False
        self._source = None
        self.cancel_empty_leave()

    def skip(self):
        vc = self.voice
        if vc and (vc.is_playing() or vc.is_paused()):
            self._skip_requested = True
            vc.stop()  # 歌曲结束回调会自动播放下一首，这里不要再手动调用

    async def play_next(self):
        """如果当前没有在播放，就开始播放下一首（单曲循环时重复当前歌曲）。"""
        async with self._lock:
            vc = self.voice
            if vc is None or not vc.is_connected():
                self.current = None
                return
            if vc.is_playing() or vc.is_paused():
                return

            while True:
                repeat = self.loop_one and self.current is not None and not self._skip_requested
                self._skip_requested = False
                if repeat:
                    track = self.current
                elif self.queue:
                    track = self.queue.pop(0)
                else:
                    if self.current is not None:
                        self.current = None
                        await self.announce("✅ 队列里的歌都放完了。")
                    return

                generation = self._generation
                try:
                    source = await asyncio.to_thread(YtDlpAudio, track.url, self.bot.ffmpeg_path)
                except Exception as exc:
                    log.exception("[%s] 无法播放 %s", self.guild.name, track.url)
                    if generation != self._generation:
                        return  # 启动期间有人 stop/leave 了
                    await self.announce(f"⚠️ 无法播放 **{track.title}**：`{_short_error(exc)}`，自动跳过。")
                    self.current = None  # 单曲循环时也别一直重试同一首坏歌
                    continue

                # 先攒够几秒音频再开始播放，否则开头会被跳过、然后倍速
                buffered = await asyncio.to_thread(source.wait_until_buffered)
                log.info("[%s] 已缓冲 %.1f 秒音频", self.guild.name, buffered / FRAMES_PER_SECOND)

                # 启动期间可能有人 stop/leave，或者机器人被踢出了语音
                if generation != self._generation or not vc.is_connected():
                    source.cleanup()
                    return

                self.current = track
                self._source = source
                self._started_at = time.monotonic()
                vc.play(source, after=lambda err, g=generation: self._after(err, g))
                log.info("[%s] 正在播放：%s", self.guild.name, track.url)
                asyncio.create_task(self._check_voice_encryption(vc, generation))
                if not repeat:
                    embed = discord.Embed(
                        title="🎶 正在播放",
                        description=f"{track.link}\n时长：{format_duration(track.duration)}　点歌：**{track.requester}**",
                        color=EMBED_COLOR,
                    )
                    if self.loop_one:
                        embed.set_footer(text="🔂 单曲循环已开启")
                    await self.announce(embed=embed)
                return

    async def _check_voice_encryption(self, vc: discord.VoiceClient, generation: int):
        """播放 5 秒后检查 DAVE 端到端加密是否真的在工作。

        Discord 语音默认端到端加密（DAVE）。加密握手没完成时，机器人照样发音频包、绿圈照样亮，
        但别人的客户端解不开，就是“看起来在放歌却没声音”。
        """
        await asyncio.sleep(5)
        if generation != self._generation or not vc.is_playing():
            return
        try:
            conn = vc._connection  # discord.py 内部对象，只读检查
            version = conn.dave_protocol_version
            session = conn.dave_session
            if not version:
                log.info("[%s] 语音加密：这个频道没有启用 DAVE", self.guild.name)
                return
            # 只看 ready：discord.py 正是用它决定要不要加密音频包（VoiceConnectionState.can_encrypt）。
            # davey 的 get_encryption_stats() 在能正常听到声音时也会报 0 次，不能拿来判断。
            if session is None:
                problem = "没有创建 DAVE 会话"
            elif not session.ready:
                problem = f"DAVE 会话没有就绪（状态 {session.status}）"
            else:
                problem = None
            log.info(
                "[%s] 语音加密 DAVE v%s：ready=%s",
                self.guild.name, version, session is not None and session.ready,
            )
        except Exception:
            log.exception("[%s] 检查语音加密状态时出错", self.guild.name)
            return
        if problem:
            log.error("[%s] 语音加密异常：%s", self.guild.name, problem)
            await self.announce(
                f"⚠️ 语音加密没有正常工作（{problem}），大家可能听不到声音。"
                f"可以试试 `{PREFIX}leave` 再重新点歌，还不行请看服务器日志。"
            )

    def _after(self, error: Exception | None, generation: int):
        # 在播放线程里被调用，所以要把协程交回机器人的事件循环
        asyncio.run_coroutine_threadsafe(self._on_track_end(error, generation), self.bot.loop)

    async def _on_track_end(self, error: Exception | None, generation: int):
        try:
            if error:
                log.error("[%s] 播放中出错：%r", self.guild.name, error)
            if generation != self._generation:
                return  # 已经 stop/leave 过了
            await self._report_failure(error)
            await self.play_next()
        except Exception:
            log.exception("[%s] 自动播放下一首时出错", self.guild.name)

    async def _report_failure(self, error: Exception | None):
        """歌曲结束时，如果其实是播放失败（不是正常播完、也不是 skip），在频道里说清楚。"""
        track, source = self.current, self._source
        self._source = None
        if track is None or self._skip_requested:
            return
        reason = _short_error(error) if error else None
        if reason is None and source is not None:
            reason = await asyncio.to_thread(source.failure_reason)
        elapsed = time.monotonic() - self._started_at
        if reason is None and elapsed < EARLY_END_SECONDS and (track.duration or 0) > EARLY_END_SECONDS * 2:
            reason = "刚开始就中断了，详细原因请看服务器日志"
        if reason is None:
            return
        log.error("[%s] 播放失败 %s：%s", self.guild.name, track.url, reason)
        await self.announce(f"⚠️ **{track.title}** 播放失败：`{_short_error(Exception(reason))}`")
        # 单曲循环时别一直重试同一首坏歌；队列空了也不要再说“都放完了”
        self.current = None

    # ---------- 频道没人时自动离开 ----------

    def cancel_empty_leave(self):
        if self._empty_leave_task and not self._empty_leave_task.done():
            self._empty_leave_task.cancel()
        self._empty_leave_task = None

    def check_channel_empty(self):
        vc = self.voice
        if vc is None or not vc.is_connected():
            self.cancel_empty_leave()
            return
        if humans_in(vc.channel, self.bot.user):
            self.cancel_empty_leave()
        elif self._empty_leave_task is None or self._empty_leave_task.done():
            self._empty_leave_task = asyncio.create_task(self._leave_when_empty())

    async def _leave_when_empty(self):
        await asyncio.sleep(EMPTY_CHANNEL_TIMEOUT)
        vc = self.voice
        if vc is None or not vc.is_connected() or humans_in(vc.channel, self.bot.user):
            return
        self._empty_leave_task = None  # 别让 reset() 取消正在运行的自己
        self.reset()
        await vc.disconnect(force=False)
        await self.announce("👋 语音频道里没人了，我先走了，队列已清空。")


class MusicBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True  # c. 前缀指令需要；Developer Portal 里也要打开
        super().__init__(command_prefix=PREFIX, intents=intents, help_command=None)
        self.ffmpeg_path = find_ffmpeg()
        self.players: dict[int, GuildPlayer] = {}
        self._synced = False

    def player_for(self, guild: discord.Guild) -> GuildPlayer:
        player = self.players.get(guild.id)
        if player is None:
            player = self.players[guild.id] = GuildPlayer(self, guild)
        return player

    async def setup_hook(self):
        await self.add_cog(Music(self))

    async def on_ready(self):
        try:
            import davey
            davey_version = davey.__version__
        except ImportError:
            davey_version = "未安装（语音无法使用）"
        log.info(
            "已登录：%s（discord.py %s，davey %s，yt-dlp %s，ffmpeg：%s）",
            self.user, discord.__version__, davey_version, yt_dlp.version.__version__, self.ffmpeg_path,
        )
        if self._synced:
            return
        self._synced = True
        # 斜杠指令按服务器注册，马上就能用（全局注册可能要等一会儿才出现）
        for guild in self.guilds:
            await sync_guild_commands(self, guild)

    async def on_guild_join(self, guild: discord.Guild):
        await sync_guild_commands(self, guild)

    async def on_voice_state_update(self, member, before, after):
        player = self.players.get(member.guild.id)
        if player is None:
            return
        if self.user and member.id == self.user.id and after.channel is None:
            # 机器人自己离开了语音（leave 指令、被踢、断线）
            player.reset()
            return
        player.check_channel_empty()

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError):
        if isinstance(error, commands.HybridCommandError):
            error = error.original
        if isinstance(error, (commands.CommandInvokeError, discord.app_commands.CommandInvokeError)):
            error = error.original
        if isinstance(error, commands.CommandNotFound):
            return
        if isinstance(error, commands.MissingRequiredArgument):
            usage = f"{PREFIX}{ctx.command.qualified_name} {ctx.command.signature}".strip()
            await ctx.send(f"❌ 少了参数 `{error.param.name}`，用法：`{usage}`")
        elif isinstance(error, (commands.BadArgument, discord.app_commands.TransformerError)):
            await ctx.send("❌ 参数格式不对。")
        elif isinstance(error, commands.NotOwner):
            await ctx.send("❌ 只有机器人的主人能用这个指令。")
        elif isinstance(error, commands.NoPrivateMessage):
            await ctx.send("❌ 请在服务器里使用这个指令。")
        elif isinstance(error, UserFacingError):
            await ctx.send(f"❌ {error}")
        else:
            log.error("指令 %s 出错", ctx.command, exc_info=error)
            await ctx.send(f"⚠️ 出错了：`{_short_error(error)}`")


async def sync_guild_commands(bot: commands.Bot, guild: discord.Guild) -> int:
    try:
        bot.tree.copy_global_to(guild=guild)
        synced = await bot.tree.sync(guild=guild)
        log.info("已在服务器 %s 同步 %d 个斜杠指令", guild.name, len(synced))
        return len(synced)
    except discord.HTTPException as exc:
        log.warning("在服务器 %s 同步斜杠指令失败：%s（邀请时要勾选 applications.commands）", guild.name, exc)
        return 0


class Music(commands.Cog):
    def __init__(self, bot: MusicBot):
        self.bot = bot

    async def cog_check(self, ctx: commands.Context) -> bool:
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        return True

    # ---------- 工具函数 ----------

    def _player(self, ctx: commands.Context) -> GuildPlayer:
        player = self.bot.player_for(ctx.guild)
        player.text_channel = ctx.channel
        return player

    async def _connect(self, ctx: commands.Context) -> discord.VoiceClient:
        """进入点歌人所在的语音频道（必要时从别的空闲频道移过来）。"""
        user_channel = getattr(ctx.author.voice, "channel", None)
        if user_channel is None:
            raise UserFacingError("你得先进一个语音频道。")
        vc = ctx.guild.voice_client
        if vc and vc.is_connected():
            if vc.channel.id != user_channel.id:
                if (vc.is_playing() or vc.is_paused()) and humans_in(vc.channel, self.bot.user):
                    raise UserFacingError(f"我正在 **{vc.channel.name}** 里放歌，过来一起听吧。")
                await vc.move_to(user_channel)
            return vc
        if vc:  # 半断开的旧连接
            await vc.disconnect(force=True)
        return await user_channel.connect(timeout=30, reconnect=True, self_deaf=True)

    def _require_same_channel(self, ctx: commands.Context) -> discord.VoiceClient:
        vc = ctx.guild.voice_client
        if vc is None or not vc.is_connected():
            raise UserFacingError("我现在不在语音频道里。")
        user_channel = getattr(ctx.author.voice, "channel", None)
        if user_channel is None or user_channel.id != vc.channel.id:
            raise UserFacingError("你得和我在同一个语音频道里才能操作。")
        return vc

    async def _enqueue(self, ctx: commands.Context, query: str):
        await ctx.defer()  # 解析歌曲可能要好几秒，先告诉 Discord “正在处理”
        await self._connect(ctx)
        player = self._player(ctx)
        query = query.strip().strip("<>")  # Discord 里用 <链接> 可以不显示预览

        try:
            result = await asyncio.to_thread(_blocking_resolve, query, ctx.author.display_name)
        except Exception as exc:
            log.exception("解析失败：%s", query)
            raise UserFacingError(f"找不到这首歌：`{_short_error(exc)}`") from exc
        if not result.tracks:
            raise UserFacingError("没有找到可以播放的歌曲。")

        was_idle = player.current is None and not player.queue
        position = len(player.queue) + 1
        player.queue.extend(result.tracks)
        player.cancel_empty_leave()

        if result.playlist_title is not None:
            total = sum(t.duration or 0 for t in result.tracks)
            embed = discord.Embed(
                title="📃 已添加歌单",
                description=(
                    f"**{result.playlist_title}**\n共 {len(result.tracks)} 首，总时长 {format_duration(total)}\n"
                    f"会按歌单顺序播放，想打乱用 `{PREFIX}shuffle`。点歌：**{ctx.author.display_name}**"
                ),
                color=EMBED_COLOR,
            )
            await ctx.send(embed=embed)
        else:
            track = result.tracks[0]
            if was_idle:
                await ctx.send(f"✅ 马上播放：**{track.title}**")
            else:
                embed = discord.Embed(
                    title=f"➕ 已加入队列 #{position}",
                    description=f"{track.link}\n时长：{format_duration(track.duration)}　点歌：**{track.requester}**",
                    color=EMBED_COLOR,
                )
                await ctx.send(embed=embed)

        await player.play_next()

    # ---------- 指令 ----------

    @commands.hybrid_command(name="play", description="点歌：歌名、YouTube 链接或 YouTube 歌单链接")
    @discord.app_commands.describe(query="歌名、YouTube 链接或歌单链接")
    async def play(self, ctx: commands.Context, *, query: str):
        await self._enqueue(ctx, query)

    @commands.hybrid_command(name="add", description="把歌加入队列（没在放歌时直接开始播放）")
    @discord.app_commands.describe(query="歌名、YouTube 链接或歌单链接")
    async def add(self, ctx: commands.Context, *, query: str):
        await self._enqueue(ctx, query)

    @commands.hybrid_command(name="skip", description="跳过当前歌曲")
    async def skip(self, ctx: commands.Context):
        vc = self._require_same_channel(ctx)
        player = self._player(ctx)
        if not (vc.is_playing() or vc.is_paused()):
            raise UserFacingError("现在没有在放歌。")
        title = player.current.title if player.current else "当前歌曲"
        player.skip()
        await ctx.send(f"⏭️ 已跳过 **{title}**")

    @commands.hybrid_command(name="pause", description="暂停")
    async def pause(self, ctx: commands.Context):
        vc = self._require_same_channel(ctx)
        if not vc.is_playing():
            raise UserFacingError("现在没有在放歌。")
        vc.pause()
        await ctx.send("⏸️ 已暂停")

    @commands.hybrid_command(name="resume", description="继续播放")
    async def resume(self, ctx: commands.Context):
        vc = self._require_same_channel(ctx)
        if not vc.is_paused():
            raise UserFacingError("现在没有暂停。")
        vc.resume()
        await ctx.send("▶️ 继续播放")

    @commands.hybrid_command(name="stop", description="停止播放并清空队列（机器人留在频道里）")
    async def stop(self, ctx: commands.Context):
        vc = self._require_same_channel(ctx)
        self._player(ctx).reset()
        if vc.is_playing() or vc.is_paused():
            vc.stop()
        await ctx.send("⏹️ 已停止，队列已清空。")

    @commands.hybrid_command(name="queue", description="查看正在播放和接下来的歌曲")
    async def queue(self, ctx: commands.Context):
        player = self._player(ctx)
        if player.current is None and not player.queue:
            await ctx.send("📭 队列是空的。")
            return
        lines = []
        if player.current:
            loop = "　🔂" if player.loop_one else ""
            lines.append(f"**正在播放：** {player.current.link}（{format_duration(player.current.duration)}）{loop}")
        if player.queue:
            lines.append("")
            for i, track in enumerate(player.queue[:QUEUE_PAGE_SIZE], start=1):
                lines.append(f"`{i}.` {track.link}（{format_duration(track.duration)}）· {track.requester}")
            if len(player.queue) > QUEUE_PAGE_SIZE:
                lines.append(f"……还有 {len(player.queue) - QUEUE_PAGE_SIZE} 首")
        total = sum(t.duration or 0 for t in player.queue)
        embed = discord.Embed(title="🎵 播放队列", description="\n".join(lines)[:4000], color=EMBED_COLOR)
        embed.set_footer(text=f"待播 {len(player.queue)} 首 · 总时长 {format_duration(total)}")
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="nowplaying", aliases=["np"], description="查看当前歌曲")
    async def nowplaying(self, ctx: commands.Context):
        player = self._player(ctx)
        track = player.current
        if track is None:
            raise UserFacingError("现在没有在放歌。")
        embed = discord.Embed(
            title="🎶 正在播放",
            description=f"{track.link}\n时长：{format_duration(track.duration)}　点歌：**{track.requester}**",
            color=EMBED_COLOR,
        )
        if player.loop_one:
            embed.set_footer(text="🔂 单曲循环已开启")
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="remove", description="从队列里删掉一首（序号见 queue）")
    @discord.app_commands.describe(index="queue 里显示的序号")
    async def remove(self, ctx: commands.Context, index: int):
        self._require_same_channel(ctx)
        player = self._player(ctx)
        if not player.queue:
            raise UserFacingError("队列是空的。")
        if not 1 <= index <= len(player.queue):
            raise UserFacingError(f"序号要在 1 到 {len(player.queue)} 之间。")
        track = player.queue.pop(index - 1)
        await ctx.send(f"🗑️ 已从队列删除 **{track.title}**")

    @commands.hybrid_command(name="clear", description="清空待播队列（当前歌曲继续放）")
    async def clear(self, ctx: commands.Context):
        player = self._player(ctx)
        if not player.queue:
            await ctx.send("ℹ️ 队列本来就是空的。")
            return
        count = len(player.queue)
        player.queue.clear()
        await ctx.send(f"🧹 已清空队列（{count} 首）。")

    @commands.hybrid_command(name="loop", description="开关单曲循环")
    async def loop(self, ctx: commands.Context):
        self._require_same_channel(ctx)
        player = self._player(ctx)
        player.loop_one = not player.loop_one
        await ctx.send("🔂 单曲循环已开启" if player.loop_one else "➡️ 单曲循环已关闭")

    @commands.hybrid_command(name="shuffle", description="打乱待播队列的顺序")
    async def shuffle(self, ctx: commands.Context):
        self._require_same_channel(ctx)
        player = self._player(ctx)
        if len(player.queue) < 2:
            raise UserFacingError("队列里至少要有 2 首歌才能打乱。")
        random.shuffle(player.queue)
        await ctx.send(f"🔀 已打乱队列里的 {len(player.queue)} 首歌。")

    @commands.hybrid_command(name="join", description="让机器人进入你所在的语音频道")
    async def join(self, ctx: commands.Context):
        vc = await self._connect(ctx)
        self._player(ctx).check_channel_empty()
        await ctx.send(f"✅ Chandelier 已加入 **{vc.channel.name}**！")

    @commands.hybrid_command(name="leave", description="让机器人离开语音频道并清空队列")
    async def leave(self, ctx: commands.Context):
        vc = self._require_same_channel(ctx)
        self._player(ctx).reset()
        await vc.disconnect(force=False)
        await ctx.send("👋 已离开语音频道。")

    @commands.command(name="sync")
    @commands.is_owner()
    async def sync(self, ctx: commands.Context):
        """手动重新注册当前服务器的斜杠指令（只有机器人主人能用）。"""
        count = await sync_guild_commands(self.bot, ctx.guild)
        await ctx.send(f"✅ 已同步 {count} 个斜杠指令。看不到的话按 Ctrl+R 刷新 Discord。")


def run_bot():
    load_dotenv(BASE_DIR / ".env")
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise SystemExit("没有找到 DISCORD_TOKEN：请在 .env 或环境变量里设置")
    MusicBot().run(token, root_logger=True)


if __name__ == "__main__":
    run_bot()
