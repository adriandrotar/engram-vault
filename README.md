# Engram

**Send anything to your own Telegram bot and it lands in your notes vault.**

![A phone chat with an Engram bot beside a notes vault. A typed thought becomes a note in inbox/; a voice note is
saved with its transcript; a YouTube link becomes a note with the video's title, channel and length, its captions
saved as a source; "todo: book the planetarium tickets" becomes a new task in Tasks.md. At 03:00 the nightly
filing moves the video's note out of the inbox and adds it as a line on Reading.md.](docs/demo/engram-demo.gif)

A thought, a link to an article, a YouTube video, an X post, a voice note, a screenshot or photo, any file: Engram
turns each one into a tidy Markdown note in your vault's `inbox/` folder, with the full source saved beside it. The
article's text, the video's captions, the recording and the image are all kept, so nothing depends on a link
staying alive. Start a message with `todo:`, `idea:` or `journal:` (or prefixes of your own) and it goes straight
to the page you chose instead. Each morning the bot tells you what came in the day before. And if you like, a model
you choose (Claude, an OpenAI-compatible API, or a local model through Ollama) files the rest each night, with every
change checked, reversible and listed for you to review. It works with any folder of Markdown files, and Obsidian
first.

*An engram is a memory trace: the physical mark a memory leaves behind.*

> Engram is young. This is phase 3: capturing into the inbox, prefixes that go straight to your pages, a morning
> summary, and optional AI filing (see the [roadmap](#roadmap)).

## How it works

Engram is **self-hosted**. There is no Engram server and no account: you create your own Telegram bot with
@BotFather (it takes two minutes), and you run Engram on the computer where your vault lives, a Mac, a Linux box or a
Raspberry Pi. It fetches your bot's messages from Telegram, saves them into your vault, and answers with a short note
of what it saved.

The bot belongs to you and answers only you. During setup Engram learns your Telegram user id, and from then on
anything sent by anyone else (or in a group) is ignored without a reply. Engram only ever calls out to Telegram and
to the links you send it; it needs no open port, domain or certificate.

## What it saves

| You send | Engram saves |
|---|---|
| A message | a note with your words (`kind: thought`) |
| A link to an article | the readable text in full (no menus or adverts), and a note with an excerpt |
| A YouTube link | the title, channel and length, and the video's captions in full |
| An X post | the post's text, through X's official embed |
| A voice note or an audio file | the recording, and what's said in it, transcribed on your computer in any of ~90 languages |
| A screenshot or photo | the image, embedded in the note, with the text read out of it |
| Any other file | the file, linked from the note |

Words you write next to a link are kept as your note. Tracking junk is taken off shared links (`utm_…`, `fbclid`,
YouTube's `si=`, X's `?s=…&t=…`). Audio files (m4a, mp3, wav, ogg…) are transcribed like voice notes; Telegram lets
bots receive files up to 20 MB, so a longer recording needs splitting or a smaller format, and Engram says so.

Each note starts with frontmatter that Obsidian shows as properties:

```markdown
---
kind: "article"
captured: "2026-11-30T08:14:02+00:00"
source: "https://example.com/deep-work"
author: "Cal Newport"
via: "engram"
---

# Deep Work: Rules for Focused Success

**My note:** worth reading before Monday

<https://example.com/deep-work>

> Deep work is the ability to focus without distraction on a cognitively demanding task…

**Saved with it:**
- [[engram/sources/2026-11-30 deep-work-rules-for-focused-success.md]]
```

Your vault ends up like this:

```
your-vault/
├── inbox/                    a note per capture
└── engram/
    ├── sources/              full texts: articles, video captions
    └── attachments/          images, recordings, files
```

Engram never overwrites anything: if a name is taken, the new file becomes `name (2).md`. A file only appears once
it's complete, so a sync service such as iCloud, Dropbox or Syncthing never picks up half a note. If something can't
be read (a paywall, a video without captions, a missing engine), the capture is still saved, with a line saying
why.

## Prefixes: straight to your pages

Start a message with a prefix and it skips the inbox: it becomes one line on the page you chose for that prefix.
`engram setup` writes three to start with, which you can change, add to or delete in `config.toml`:

```toml
[prefixes]
todo = { page = "Tasks", style = "task" }
idea = { page = "Ideas", style = "bullet" }
journal = { page = "Journal/{date}", style = "entry" }
```

| You send | Engram adds |
|---|---|
| `todo: renew the passport` | `- [ ] renew the passport` to `Tasks.md` |
| `Idea: a heatmap of deaths` | `- a heatmap of deaths` to `Ideas.md` |
| `JOURNAL: calm day, slept well` | `**08:14** calm day, slept well` to `Journal/2026-11-30.md` |
| `idea: read later https://example.com/deep-work` | the article saved as usual, and `- read later — Deep Work: Rules for Focused Success <https://example.com/deep-work> [[engram/sources/…]]` to `Ideas.md` |
| a voice note: *"To do, call the bank."* | `- [ ] Call the bank. [[engram/attachments/…oga]]` to `Tasks.md` |

- **Matching:** any case, at the very start, followed by a colon (`Todo:`, `TODO :`). In a voice note or an audio
  file, say the word and pause: Whisper writes "To do, …", "Idea. …" or "Journal: …", and all of those count. A
  photo, file or recording whose caption starts with a prefix goes to that page too, linked from its line.
- **Pages** are inside the vault; `.md` is added. `{date}` (2026-11-30), `{year}` (2026) and `{month}` (11) make a
  page per day or month, such as `Journal/{date}` or `Log/{year}-{month}`.
- **Styles:** `task` (`- [ ] …`), `bullet` (`- …`) or `entry` (the time, then your text with its paragraphs: for a
  journal).
- A page that doesn't exist yet is created, folders included. An existing page is only ever appended to, never
  rewritten, so it's safe while Obsidian has it open. If a page can't be written, the capture goes to the inbox
  and the reply says why.
- With no prefixes in the config, everything goes to the inbox. `engram doctor` lists your prefixes and the page
  each one writes to today, and flags one that can't work.

## The morning summary

Once a day, at the time in `morning_summary` (`engram setup` sets 08:00), the bot sends you a short summary of
what came in since the last one, normally the day before: how many captures, of what kinds, anything that failed,
and their titles grouped by where they went (the inbox or a page). Nothing captured sends nothing. If your computer
was off or asleep at 08:00, the summary comes as soon as Engram is running again, and covers every day it missed
(after a weekend off, Monday's starts "Since Friday"); a restart never sends it twice. It uses your computer's
local time (in Docker, set `TZ`). Settings from before the summary existed have no `morning_summary` line, which
means off: add `morning_summary = "08:00"` to turn it on.

## AI filing (optional)

Whatever no prefix caught waits in the inbox. AI filing files it for you: once a night (or when you ask), a model you
chose reads the inbox notes and decides where each belongs, and Engram puts them there.

**The model never touches your files.** It only answers with a *filing plan*: for each inbox note, a short list of
actions. Engram checks the plan against your vault, takes a snapshot of every file it touches, and applies it whole,
or not at all.

| Action | What it does |
|---|---|
| `append` | adds text at the end of a page that exists, optionally under a heading: the page's last one, or a new one |
| `create` | makes a new page, where nothing exists yet |
| `link` | adds a line linking a page, a saved source or the note itself, at the end of a page, in your link style |
| `keep` | leaves the note in the inbox, saying why |

A plan for two notes looks like this:

```json
{"version": 1, "notes": [
  {"note": "inbox/2026-11-30 081402 deep-work.md", "actions": [
    {"op": "append", "page": "Reading.md", "heading": "To read", "text": "- Deep Work, on focus",
     "target": "", "reason": "an article to read later"}]},
  {"note": "inbox/2026-11-30 090000 call-mum.md", "actions": [
    {"op": "keep", "page": "", "heading": "", "text": "", "target": "", "reason": "no page fits this yet"}]}]}
```

What Engram checks before it changes anything:

- Every path is inside the vault, a Markdown page, not hidden, never through a symbolic link, and never in Engram's
  own folders (the inbox, `engram/`, your sources and attachments folders).
- `append` and `link` go only to pages that exist (or that the same plan creates first); `create` only where nothing
  exists. Existing pages are only ever added to at the end, never rewritten, and no text may start with frontmatter.
- Text is capped in length, control characters are removed, and every inbox note is in the plan exactly once.
  Anything the plan doesn't name is never touched.

A plan that fails a check goes back to the model once, with the reasons. If the second one fails too, nothing
changes, the notes stay in the inbox, and the review list says why. Small local models often get the format wrong
first time; that's what the second try is for.

**After a run:**

- Each filed note moves from the inbox to `engram/filed/2026-12/` (it's never deleted). What was saved with it stays
  where it is, and its links keep working.
- `engram/review.md` gets a section for the run, with a line per note to tick: where it went (with links), or why it
  stayed in the inbox.
- If the morning summary is on, it mentions the night's filing.

**Undo:** `engram undo` puts the last run back: the notes return to the inbox, the pages are as they were, and new
pages are gone. It only does so if nothing the run touched has changed since, so it never throws away an edit of
yours; if you've edited a page since, fix that one by hand. Engram keeps the snapshots of the last 10 runs in its
cache folder. If anything fails in the middle of a run, or the computer loses power, the vault is put back byte for
byte, there and then or before the next run.

**Your rules:** setup writes `engram/filing-rules.md` into your vault, a plain page you edit: say in your own words
how you like things filed ("articles to read go on Reading, one line each"; "anything about a person goes on their
page in People/"). The model follows it over its own guesses.

**When it runs:** each night at the time in `filing` (setup sets 03:00; `"off"` for never), caught up as soon as
Engram is running again if the computer was off, and never twice in a night. `/file` in Telegram or `engram file` on
your computer runs it now; `engram file --dry-run` shows the plan the model proposes and writes nothing. A run files
up to 20 notes, oldest first; the rest wait for the next one. Notes you put in the inbox yourself are left alone.

### The models

| `provider` | What | Key |
|---|---|---|
| `claude` | Claude, through Anthropic's official SDK: `pip install ".[claude]"`. `name` defaults to `claude-opus-5-5` | an Anthropic API key |
| `openai` | any OpenAI-compatible API: OpenAI, OpenRouter, LM Studio, vLLM… Set `url` (default `https://api.openai.com/v1`) and `name` | if the service needs one |
| `ollama` | a local model through [Ollama](https://ollama.com), default `url` `http://localhost:11434`. `ollama pull` the model first | none |

```toml
filing = "03:00"

[model]
provider = "ollama"
name = "qwen2.5:7b"
url = "http://localhost:11434"
```

The API key is kept like the bot token: in a file called `api-key` in the settings folder, readable only by you, and
never printed or logged; `ENGRAM_API_KEY` can give it instead. The background service (`engram service install`)
doesn't see `ENGRAM_API_KEY`, only the file, so setup offers to keep the key there too, and `engram doctor` warns
when it's only in the variable. `engram doctor` also checks that the model answers, with a request that costs
nothing. Engram asks each service for answers in the plan's format (structured output where it has it), but checks
every answer itself all the same.

### What leaves your computer

Only for AI filing, only to the service you chose, and only these three things:

- your filing rules page;
- a map of your whole vault: the path, title and headings of every page outside hidden folders and Engram's own.
  Not what your pages say. A big vault's map is trimmed to its most recently changed pages;
- the inbox notes being filed, as Engram wrote them: your words, a transcript, or for a link its title and a short
  excerpt, with the paths of what was saved with it. The full article, captions or files saved beside a note are not
  sent.

With Ollama on your own computer, nothing leaves it at all. With Claude or another service, their own privacy terms
apply to what is sent; Anthropic's SDK, which Engram uses for Claude, also sends your operating system, processor
type and Python version with each request. Without a model, Engram sends nothing to any AI service.

Apart from filing, Engram reaches out only for what you send it: the links in a message (the first five are opened;
any more, and links hidden behind words in a forwarded post, are saved as links without being opened), never an
address on your computer or local network, and the speech model, downloaded once from Hugging Face with the first
voice note.

## Install

You need Python 3.11 or newer, and git.

**On a Mac** (with [Homebrew](https://brew.sh)):

```sh
brew install ffmpeg whisper-cpp
git clone https://github.com/adriandrotar/engram-vault.git
cd engram-vault
python3 -m venv .venv
.venv/bin/pip install .
```

Text in images is read by Apple's Vision, which is built into macOS.

**On Linux or a Raspberry Pi** (Debian, Ubuntu, Raspberry Pi OS):

```sh
sudo apt install git python3-venv ffmpeg tesseract-ocr
git clone https://github.com/adriandrotar/engram-vault.git
cd engram-vault
python3 -m venv .venv
.venv/bin/pip install ".[speech]"
```

`[speech]` brings faster-whisper for voice notes. It needs Python 3.14 or older for now: one of its parts
(onnxruntime) has no build for 3.15 yet. For text in images in other languages, add Tesseract's language
packs (`sudo apt install tesseract-ocr-deu`, for example) and list them in the settings.

For AI filing with Claude, add `[claude]` (Anthropic's SDK): `.venv/bin/pip install ".[claude]"` on a Mac, or
`".[speech,claude]"` on Linux. OpenAI-compatible APIs and Ollama need nothing extra.

The speech model (Whisper *small*, multilingual: about 190 MB on a Mac, 480 MB on Linux) downloads by itself the
first time you send a voice note, and is checked against a pinned SHA-256 before it is used.

`.venv/bin/engram doctor` shows what's installed, what's missing and the line that installs it. (Activate the venv,
or add `.venv/bin` to your `PATH`, to type just `engram`.)

## Set it up

```sh
.venv/bin/engram setup
```

It walks you through three things, and an optional fourth:

1. **Your bot.** In Telegram, open a chat with **@BotFather**, send `/newbot`, and choose a name and a username
   ending in `bot`. BotFather replies with a token like `123456789:AAH…`. Paste it when Engram asks; it isn't shown
   as you type. Engram checks it with Telegram.
2. **You.** Engram asks you to send your new bot any message, such as "hello" (anything sent to it before that is
   ignored). When it arrives, Engram shows the name and the numeric Telegram user id it came from, and asks you to
   confirm it's you: type `y`. That account is now the only one it answers. (If you already know your numeric
   Telegram user id, `--owner 123456789` skips this.)
3. **Your vault.** The folder your notes are in, and the inbox folder inside it (`inbox` unless you say otherwise).
4. **AI filing, if you want it.** Which model (`none`, `claude`, `openai` or `ollama`), its name and address, and its
   API key if it needs one (it isn't shown as you type). Choosing one sets filing to 03:00 each night and writes a
   starter `engram/filing-rules.md` into your vault (never over yours).

A first setup also writes the three starter [prefixes](#prefixes-straight-to-your-pages) into the settings, where you
can see and change them; running setup again keeps yours as they are. Settings from before prefixes existed are
offered the starters with one question. If `config.toml` has a mistake in it, setup stops and says what to put
right, rather than writing over it.

Every answer can also be given as a flag: `engram setup --vault ~/Notes --inbox Inbox --owner 123456789`, and
`--model ollama --model-name qwen2.5:7b` (or `--model none`). The token can come from `ENGRAM_BOT_TOKEN` and the API
key from `ENGRAM_API_KEY`, which keeps them out of your shell history. Setup saves the token, but keeps the API key
from `ENGRAM_API_KEY` only if you say yes when it asks; with `--no-input` it doesn't, and warns that the background
service won't have the key: run `engram setup` once in a terminal to keep it.

The settings live in `~/Library/Application Support/engram/` on a Mac and `~/.config/engram/` on Linux:
`config.toml`, which you can edit, and `token` (and `api-key` for a filing model), readable only by you. Neither is
ever printed or logged.

## Run it

Try it in the foreground first:

```sh
.venv/bin/engram run
```

Send your bot something, and it appears in your inbox. Ctrl-C stops it.

To keep it running in the background, starting again after a restart:

```sh
.venv/bin/engram service install     # launchd on a Mac, a systemd user service on Linux
.venv/bin/engram service remove      # stop it and take it out again
```

On a Mac the log is at `~/Library/Logs/engram/engram.log`; on Linux, `journalctl --user -u engram -f`. On Linux, to
keep it running while you're logged out, run `sudo loginctl enable-linger $USER` once.

On a Mac, if your vault is in Documents, Desktop or iCloud Drive, macOS may stop a background service from writing
there. If notes don't appear and the log says "Operation not permitted", give the Python inside `.venv` Full Disk
Access in System Settings › Privacy & Security (`engram doctor` prints its path).

### With Docker

On a home server that already runs Docker, edit the vault path and your time zone (`TZ`) in
`docker-compose.yml`, then:

```sh
docker compose run --rm engram setup --vault /vault
docker compose up -d
docker compose logs -f
```

The image includes Claude's SDK. For Ollama running on the same machine (not in the container), choose `ollama` with
the address `http://host.docker.internal:11434`; on Linux, Ollama must listen beyond localhost
(`OLLAMA_HOST=0.0.0.0`, see `docker-compose.yml`). `docker compose run --rm engram undo` undoes the last filing run.

## Settings

`config.toml` holds everything except the token:

| Setting | Default | What it does |
|---|---|---|
| `owner` | (from setup) | the only Telegram user id Engram answers |
| `vault` | (from setup) | your notes folder |
| `inbox` | `"inbox"` | where capture notes land, inside the vault |
| `sources` | `"engram/sources"` | where full texts go |
| `attachments` | `"engram/attachments"` | where images, recordings and files go |
| `link_style` | `"wikilink"` | `"wikilink"` (`[[…]]`, Obsidian) or `"markdown"` (`[…](…)`, any Markdown app) |
| `voice_language` | `"auto"` | what you speak in voice notes (`"en"`, `"de"`…); `"auto"` lets Whisper tell |
| `ocr_languages` | `"eng"` | Tesseract's languages on Linux (`"eng+deu"`); a Mac needs none |
| `caption_languages` | `["en"]` | YouTube captions to prefer; otherwise the video's own language |
| `morning_summary` | `"off"` (setup writes `"08:00"`) | when the summary of what came in is sent, in local time; `"off"` for none |
| `filing` | `"off"` (setup writes `"03:00"` with a model) | when the model files the inbox each night, in local time; `"off"` for never |
| `[model]` | none | the filing model: `provider`, `name`, `url` (see [The models](#the-models)) |
| `[prefixes]` | (from setup) | prefixes that go straight to a page (see [Prefixes](#prefixes-straight-to-your-pages)) |

Run `engram doctor` after a change to check it, and restart Engram (or the service) to use it.

## Privacy

Telegram bots work through Telegram's servers, so what you send your bot passes through Telegram, as any message
does. Everything after that happens on your computer: Engram keeps the token and your notes locally, transcribes
voice notes and reads images on your own machine, and sends your captures nowhere else.

The only other requests Engram makes are the ones your captures need: fetching the page or video you sent it (with a
plain browser identity, no names attached), X's public embed for a post, and the one-off download of the speech
model. There is no telemetry.

For the morning summary, Engram keeps a small log of what it captured (when, the kind, the title, the page) in its
cache folder, readable only by you, outside your vault. It holds only what the next summary still needs.

AI filing is off unless you choose a model. With one, what it's sent is set out in
[What leaves your computer](#what-leaves-your-computer): with Ollama, nothing leaves your machine. Snapshots of the
files a filing run touched are kept in the cache folder (readable only by you) for the last 10 runs, so they can be
undone.

## Roadmap

1. **Capture**: everything into the inbox, on a Mac and on Linux.
2. **Rules filing**: prefixes you choose (`todo:`, `journal:`…) go straight to pages you name, a morning summary of
   what came in, and audio files transcribed like voice notes.
3. **AI filing, optional** (this release): the rest is filed by a model you pick (Claude, an OpenAI-compatible API,
   or a local model through Ollama). The model only proposes a plan in a strict format; Engram checks it against the
   vault, takes a snapshot, applies it, and leaves a review list. A failed run is undone whole.
4. **Fabrica on Telegram, optional**: if [Fabrica](https://github.com/adriandrotar/fabrica) is installed, files
   sent to the bot can be converted, compressed or upscaled and sent back.

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -e ".[dev,claude]"
.venv/bin/ruff check . && .venv/bin/mypy && .venv/bin/pytest -q
```

The tests never reach the network, Telegram or a model: they use stand-ins for all three, and AI filing is tested
with a stand-in model against a real vault in a temporary folder. Tests that need FFmpeg, Tesseract or
Apple's Vision run when those are installed and are skipped otherwise. `ENGRAM_TEST_SPEECH=1` also runs a real
transcription on a Mac (it downloads the speech model).

## Licence

MIT. See [LICENSE](LICENSE).
