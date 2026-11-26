# Chandelier: a Discord Music Bot

A self-hosted Discord music bot written in Python. It plays YouTube songs and full YouTube playlists in voice channels. Every command works both as a text command (`c.play ...`) and as a slash command (`/play ...`). It runs 24/7 on an Oracle Cloud Linux VM as a systemd service.

> The bot's replies are in Chinese because it was built for a Chinese-speaking server. The code, commands and this documentation are in English.

## Features

- **Play by keyword, link or playlist.** `c.play see you again` searches YouTube. A video link plays that video. A playlist link queues every song in its original order.
- **Hybrid commands.** Each command works with the `c.` prefix and as a Discord slash command. Slash commands are synced per server, so they appear right away.
- **Queue management.** You can skip, pause, resume, stop, view the queue, see now playing, remove an item, clear the queue, loop the current track and shuffle the queue.
- **Smooth playback.** The first 3 seconds of audio are buffered before playback starts, so songs never skip their opening or play sped up while the stream warms up.
- **Auto-leave.** The bot leaves the voice channel after 60 seconds with nobody listening.
- **Clear failure messages.** If a song can't be played (region lock, age gate, YouTube bot check), the bot says why in chat and moves on to the next song.
- **Built for unattended hosting.**
  - Restarts automatically if it crashes.
  - Checks for a new yt-dlp release every day and restarts only when the version changes.
  - Deploys from Windows with one command.

## Commands

| Command | What it does |
|---|---|
| `c.play <song / link / playlist>` | Search and play, or queue if something is already playing |
| `c.add <song / link / playlist>` | Add to the queue (starts playing if idle) |
| `c.skip` | Skip the current track |
| `c.pause` / `c.resume` | Pause or resume playback |
| `c.stop` | Stop playback and clear the queue (the bot stays in the channel) |
| `c.queue` | Show the current track and what's up next |
| `c.nowplaying` (`c.np`) | Show the current track |
| `c.remove <index>` | Remove one track from the queue |
| `c.clear` | Clear the queue but keep the current track playing |
| `c.loop` | Toggle single-track repeat |
| `c.shuffle` | Shuffle the queue |
| `c.join` / `c.leave` | Join your voice channel, or leave and clear the queue |
| `c.sync` | *(bot owner only)* Re-sync slash commands in this server |

Every command except `c.sync` is also available as `/command`.

## How playback works

```mermaid
flowchart LR
    A["c.play query"] --> B["yt-dlp<br/>resolve search / video / playlist"]
    B --> C["Queue of tracks"]
    C --> D["yt-dlp subprocess<br/>downloads audio to stdout"]
    D -->|pipe| E["FFmpeg<br/>transcode to Opus, set volume"]
    E --> F["Prebuffer thread<br/>holds 3 s, reads up to 60 s ahead"]
    F --> G["discord.py voice client<br/>DAVE end-to-end encryption"]
    G --> H(("Voice channel"))
```

## Engineering notes

These are the problems behind "the bot joins but plays nothing", and how each one was fixed.

### 1. YouTube returned 403 to FFmpeg

**Symptom.** The bot announced a song and immediately said the queue had finished.

**Cause.** The common pattern is to let yt-dlp extract a media URL and hand it to FFmpeg. With some YouTube clients (including the TV client used when cookies are present), YouTube only accepts yt-dlp's own chunked requests. FFmpeg's direct request got HTTP 403, so every song "finished" in under a second with no visible error.

**Fix.** yt-dlp now downloads the audio itself (`-o -`) and pipes it straight into FFmpeg. Tracks that end abnormally early, or that end with a yt-dlp error, are reported in chat instead of being treated as finished.

### 2. The speaking indicator was lit, but nobody heard anything

**Cause.** Discord voice now uses DAVE end-to-end encryption. discord.py 2.7 relies on the `davey` library for it but sets no upper version limit. `davey` 0.2.0 changed its API: new keys only take effect after two additional method calls. discord.py never makes those calls. The bot kept sending packets that no listener could decrypt.

**Fix.**
- `requirements.txt` pins `davey<0.2`.
- After each track starts, the bot checks that the DAVE session is ready and warns in chat if it isn't.

### 3. The first seconds were skipped, then played sped up

**Cause.** discord.py's audio player starts its clock before reading the first packet. yt-dlp and FFmpeg need a few seconds to produce that packet, so the player thinks it is several seconds behind. It then sends packets as fast as it can to catch up. Discord clients drop part of that burst and play the rest sped up.

**Fix.** A background thread fills a bounded queue with Opus packets. Playback only starts once 3 seconds of audio are buffered, so the player never stalls. The queue is capped at 60 seconds, which keeps memory use low for long videos.

### 4. Concurrency and state

Each server has its own `GuildPlayer` with an async lock and a *generation counter*. The audio thread's "track finished" callback can fire after a user has already run `stop`, `leave` or `skip`. The counter lets the player ignore those stale callbacks, which prevents double-advancing the queue and reviving a stopped player.

## Tech stack

- **Language:** Python 3.10+
- **Discord:** [discord.py](https://github.com/Rapptz/discord.py) 2.x, with voice support and hybrid commands
- **YouTube:** [yt-dlp](https://github.com/yt-dlp/yt-dlp) with its default extras, plus [Deno](https://deno.com/) as the JavaScript runtime yt-dlp needs for YouTube
- **Audio:** FFmpeg for Opus encoding; [davey](https://pypi.org/project/davey/) for DAVE voice encryption
- **Hosting:** Ubuntu 24.04 on Oracle Cloud, with systemd services and a systemd timer; deployed from Windows with PowerShell, `scp` and `ssh`

## Project structure

```
.
├── main.py                        # Entry point
├── music_bot.py                   # Bot, commands, queue/player logic, audio pipeline
├── requirements.txt
└── deploy/
    ├── upload.ps1                 # Windows: pack, upload and install on the server
    ├── setup.sh                   # Server: install deps, venv, token, systemd units
    ├── music-bot.service          # systemd service (auto-restart)
    ├── update-ytdlp.sh            # Upgrade yt-dlp; restart only if the version changed
    ├── music-bot-update.service
    └── music-bot-update.timer     # Runs the yt-dlp update daily
```

## Running it yourself

### 1. Create the Discord application

1. In the [Discord Developer Portal](https://discord.com/developers/applications), create an application and add a bot.
2. Under **Bot**, turn on **Message Content Intent**, which the `c.` prefix commands need.
3. Invite the bot with the `bot` and `applications.commands` scopes. Give it these permissions: View Channels, Send Messages, Embed Links, Connect and Speak.

### 2. Run locally

Requirements:
- Python 3.10+
- FFmpeg, either on your `PATH` or as `ffmpeg.exe` in the project folder
- [Deno](https://deno.com/), on your `PATH`

```bash
python -m venv venv
# Windows: venv\Scripts\activate    Linux/macOS: source venv/bin/activate
pip install -r requirements.txt
echo DISCORD_TOKEN=your-bot-token > .env
python main.py
```

### 3. Deploy to a Linux server (24/7)

From Windows, in the project folder:

```powershell
powershell -ExecutionPolicy Bypass -File .\deploy\upload.ps1 -ServerIp <server-ip> -KeyPath <path-to-ssh-key>
```

On the first run, `setup.sh` asks for the bot token. Input is hidden, and the token is stored in `/etc/music-bot.env` on the server, never in the repo. Run the same command again to ship code updates.

`setup.sh` installs:
- FFmpeg and Deno
- A Python virtual environment
- A swap file on small VMs
- The bot service and the daily yt-dlp update timer

Useful commands on the server:

```bash
sudo journalctl -u music-bot -f        # live logs
sudo systemctl restart music-bot       # restart
sudo systemctl start music-bot-update  # update yt-dlp now
```

### YouTube "Sign in to confirm you're not a bot"

Cloud-provider IP addresses are often challenged by YouTube. To work around this:

1. Export your youtube.com cookies in Netscape format with a browser extension such as "Get cookies.txt LOCALLY". Using a secondary Google account is recommended.
2. Save the file as `cookies.txt` in the project folder.
3. Re-run `upload.ps1`.

Cookies work like a login, so `cookies.txt` is git-ignored.

## Disclaimer

This is a personal project for small private servers. Streaming content from YouTube may be subject to YouTube's Terms of Service; use it responsibly.

## License

[MIT](LICENSE)
