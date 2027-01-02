# Jarvis

A personal memory assistant. Your phone listens, the Pi stores and transcribes, and later you can ask
questions about past conversations.

**Built:** milestones M0 to M7 of the plan and the approved Beyond builds (M7's hardware isn't bought yet). Tested in the cloud, including
real speech and real Claude Code; **not yet run on the Pi or your phone**.

1. **Capture**: the phone app records in 5-minute chunks and uploads them to the Pi over Tailscale.
2. **Transcripts**: the Pi skips silence, tells your voice from others, transcribes English and Hindi,
   and groups lines into conversations. Everything the phone hears while recording is kept.
3. **Memory**: full-text search, conversation notes and dated facts, promises.
4. **Ask**: from the app, Telegram, or any Claude chat on the Pi (MCP). Answers cite the moments they
   use, and you can replay them.
5. **Approvals**: a Pi chat's permission request can arrive on your phone with Allow / Deny.
6. **Brain 2** (M3): search by meaning in any script, people/places/projects pages, a vault that no model
   ever sees, nightly reflection at 03:15, morning and evening briefs, and a weekly memory exam.
7. **Life timeline** (M4): places (OwnTracks), health (Health Connect), money from bank SMS (read-only),
   a library of PDFs, notes and links, laptop activity, all on one day view at `http://<pi>:8770/ui`.
8. **Beyond**: DDP lab journal and weekly draft, AI & Data drills, brag document, idea journal, startup
   radar, interview copilot, prototype factory, founder CRM, Accenture joining checklist.
9. **DDP and career** (M5): a paper library with citations and a nightly paper watch, the lab journal as a
   structured experiment log with photos and data files, your analysis rerun on new data, thesis chapter
   drafts from your own notes, and an Accenture joining copilot that reads your offer and HR mail.

Speech engines (see `BAKEOFF.md`): Whisper `small` decides each piece of speech (up to 28 s) among English,
Hindi and Marathi. English goes to `small`; Hindi and Marathi go to AI4Bharat's IndicConformer (one file per
language), which writes Devanagari, English words included. On FLEURS test audio in the phone's format it
made about 7 errors per 100 on Marathi and 2-9 on Hindi, and it is three to five times faster than the
earlier Hinglish model (Apex), which stays as the fallback and as a setting.

---

## How it handles privacy

These are on from day one, not bolted on later:

- **It records only while its notification is showing**, and Android adds its green microphone dot.
- **Pause without unlocking**: the notification's Pause button and the Quick Settings tile both work from
  the lock screen.
- **Quiet hours**: nothing at all is recorded in a window you choose, e.g. school hours. Tapping Resume
  inside the window records anyway, for the rest of that day only.
- **Phone calls aren't recorded.** Android silences other apps' microphone during calls.
- **The phone keeps audio only until the Pi has it**: each chunk is deleted once the Pi echoes back its
  exact SHA-256.
- **Tailscale only**: the receiver listens on the Pi's Tailscale address, so it can't be reached from the
  LAN or the internet, and the blog's Funnel on port 443 doesn't expose it. Every request needs a token.

On the Pi:

- **Everything the phone hears while recording is kept**, including talk you only listen to (someone
  briefing you). Your choice, Jan 2027. What keeps things out is not recording: quiet hours (set them to
  cover school hours, since you teach minors), Pause, and Forget. The earlier rule, keeping only
  conversations you speak in, is still there: `"keep_all_speech": false` in `~/jarvis/config.json`.
- **Your voice print** ("Teach it my voice" in the app) marks which lines are yours.
- **Class mode** (`only_me_windows` in `~/jarvis/config.json`): inside those hours only your own lines
  are stored.
- **Raw audio is deleted after 3 days**; transcripts stay. **Forget the last N minutes** from the app or
  Telegram deletes audio, transcripts and notes, including audio not yet transcribed.
- **Cloud models see only what one question needs**: the matching moments, not your whole memory.
  They run through Claude Code on your own plan.

Before using it around other people, settle your own rules: who you record, how long raw audio is kept,
and whether audio may ever go to a cloud service. Recording students (minors) in particular is better
kept out of it — that's what quiet hours are for.

---

## 1. Set up the Pi

On the Pi, as your normal user (no sudo):

```bash
git clone -b claude/funny-newton-ouudph https://github.com/NightFury224/Claude-Projects.git ~/src/Claude-Projects
cd ~/src/Claude-Projects/jarvis/pi && ./install.sh
```

It copies the files to `~/jarvis`, makes a Python venv (faster-whisper, sherpa-onnx: ready-made for the
Pi), downloads the speaker model (29 MB), Whisper `small` (~480 MB), IndicConformer for Hindi and Marathi
(2 x 660 MB, checked against their SHA-256) and the search model (120 MB), and starts systemd **user**
services: `jarvis-server` (port 8770, Tailscale IP only), `jarvis-transcriber`, `jarvis-notes.timer`
(hourly) and, once its token exists, `jarvis-telegram`. It follows the Pi's house rules: `.bak` copies of
anything replaced and a line in `~/pi-setup-log.md`. Run it again to update. `pi/HANDOFF.md` has
ready-to-paste instructions for the Pi chat, one approval per section.

```bash
cat ~/.config/jarvis/token                  # paste into the app
journalctl --user -u jarvis-transcriber -f  # watch chunks being transcribed
python3 ~/jarvis/notes.py show              # latest conversation notes and open promises
~/jarvis/venv/bin/python ~/jarvis/transcriber.py calibrate   # after a day: tune the voice threshold
```

Settings live in `~/jarvis/config.json` (only what you change; defaults are in `pi/common.py`).
The receiver refuses uploads when free space drops below 1.5 GB (the phone keeps them and retries).

**Before relying on it, fix the Pi's power supply.** The current one negotiates only 900 mA and the Pi has
had under-voltage resets; sustained recording and transcription will make that worse. The official 27 W
supply very likely also gets the NVMe HAT detected, which solves storage.

## 2. Install the app

On the phone, open **github.com/NightFury224/Claude-Projects → Releases → "Jarvis (latest build)"** and
install **Jarvis.apk** (allow installing unknown apps; choose *Install anyway* if Play Protect warns).
Don't install **Jarvis-with-SMS.apk** from the phone: Play Protect's fraud protection in India blocks
sideloaded apps that read SMS. It's the same app plus automatic bank SMS reading, for installing from a
computer (`adb install -r Jarvis-with-SMS.apk` with USB debugging on).

In the app:
1. **Pi** section: the address is `http://pi5.tail6fb6c6.ts.net:8770` (already filled in). Paste the
   token, tap **Test connection**. It should say *Connected* and how much space the Pi has.
2. Set **Quiet hours** if you want them, then **Save settings**.
3. Tap **Let Jarvis run in the background**, and also allow background activity in Realme's battery
   settings for Jarvis. Realme closes background apps aggressively otherwise.
4. Tap **Teach it my voice** and talk for 30 seconds (English and Hindi, as you normally speak), so
   your own lines are marked as yours.
5. Tap **Start listening**. Allow the microphone and notifications.
6. Add the **Jarvis** tile: pull down Quick Settings → edit (pencil) → drag *Jarvis* in.

Tailscale must be on on the phone for uploads. Chunks wait on the phone until it is.

## 3. Ask it things

- **App → Ask Jarvis**: type or tap 🎤. Tap a moment under the answer to hear it (for 3 days).
  *Remember this* saves the text as a note; *Forget the last 10 minutes* deletes them.
- **Telegram**: make a bot with @BotFather, save its token on the Pi
  (`~/.config/jarvis/telegram_token`, mode 600), run `install.sh` again, then send
  `/pair CODE` (from `~/.config/jarvis/telegram_pair_code`) to the bot. It answers only you.
  Ask anything; voice notes are saved as memos; `/search`, `/today`, `/promises`, `/forget N`, `/status`.
- **Any Claude chat on the Pi**: `claude mcp add --scope user jarvis -- python3 ~/jarvis/mcp_server.py`.
- **Approvals on your phone**: the hook snippet at the top of `pi/approve_hook.py`, in one session's
  `.claude/settings.local.json`. No answer in 5 minutes means the normal prompt decides, never yes.

## 4. Your life on the timeline

- **Dashboard**: open `http://pi5.tail6fb6c6.ts.net:8770/ui` on any tailnet device and paste the token once.
- **Location**: install [OwnTracks](https://owntracks.org/) (the F-Droid / GitHub build has no Google
  services). Preferences → Connection: Mode **HTTP**, URL `http://pi5.tail6fb6c6.ts.net:8770/owntracks`,
  Identification: any username, **password = the Pi's token**. Then `/here Thermal lab` names where you are,
  `/remind at Thermal lab: collect the sample` fires when you next arrive, `/where Thermal lab` says when
  you were last there. To bring in your past: export your Google Maps Timeline on the phone (Settings →
  Location → Timeline → Export), copy the file to the Pi, and run
  `~/jarvis/venv/bin/python ~/jarvis/timeline.py import Timeline.json`.
- **Health**: app → Life timeline → Allow health data (Android 14+), turn the switch on, Save.
- **Money**: in Messages, long-press a bank SMS → Share → Jarvis: it goes into the ledger (anything that
  looks like an OTP is refused, and the same message shared twice counts once). With the SMS version
  installed from a computer: app → Allow bank SMS, turn Money memory on, Save, and bank-style senders are read
  automatically. `/money`, `/subs`, or the dashboard's Money tab.
- **Library**: Share → Jarvis from any app (links, PDFs, images, documents), or send a file or link to the
  Telegram bot. Answers cite the page.
- **Laptop**: `laptop_events` accepts `POST /laptop {"events": [{"ts_ms", "app", "window", "text"}]}`; a
  Windows sender for screenpipe is the next step.

## 5. DDP and career (M5)

- **Papers**: `/paper 10.xxxx/...` or an arXiv id or link adds it (details from Crossref or arXiv; arXiv PDFs
  come too). Send a PDF with caption **paper** and its DOI is found on the first page. `/papers`, `/reading N`,
  `/read N`, `/pnote N TEXT`, `/cite 1 3 ieee` (or `apa`, `bibtex`), `/bib` sends everything as BibTeX.
  `/watch add visual SLAM for factory trolleys`: each night at 02:30 new papers from arXiv and OpenAlex
  arrive as a morning card; `/paper s12` adds one.
- **Lab log**: `/lab TEXT` or a voice note starting "lab". Every few minutes new entries are turned into
  experiment, parameters, results, issues and next steps. Photos and files sent with caption **lab** or
  **data** are linked to the entry from the last 6 hours (data files also go to `~/jarvis/ddp/data`).
- **Analysis**: put your script in `~/jarvis/ddp/analysis`, then `/analyse set python3 analyse.py` once.
  `/analyse` runs it (it gets `DATA_DIR` and `OUT_DIR`), sends the figures it writes to `OUT_DIR`, and says what
  changed since the last run.
- **Thesis**: `/thesis` shows the outline and the countdown (report 23 June, presentation 30 June; change them
  with `"ddp": {"report_day": ..., "talk_day": ...}` in `~/jarvis/config.json`). `/thesis outline A | B | C`
  sets chapters. `/chapter N` assembles a draft from your lab log, papers, library and notes, cites only papers
  in your library (`[@key]`), marks what's missing as `[TODO]`, and sends it with `references.bib`. It is a
  starting point from your own material: rewrite it in your words and follow your department's and guide's
  rules on AI assistance.
- **Accenture**: send your offer letter or HR mail as a file with caption **accenture** (or **hr**, **offer**):
  its steps, due dates, documents and joining date go into `/joining`. `/joining questions` gives questions for
  your first weeks; `/joining role TITLE`; `/learn path` makes a 12-week path that the daily drills follow;
  `/cert add NAME by YYYY-MM-DD`; `/brag review` drafts a self-review from your brag document. Jarvis never
  touches Accenture's own systems.
- The morning brief carries the DDP and joining countdowns, steps due this week and certification targets.
  The dashboard's **Work** tab shows all of it.

## 6. Hands (M6)

Every action is at a level: **notice**, **prepare** (a draft; nothing leaves the Pi), **act after your tap**
(Allow / Deny / Later on Telegram; messages and mail wait 30 s with **Undo**), or **act within a rule** you set.
Never, whatever asks: paying, transferring, trading, signing, final submits, links into Accenture's systems or
net banking. `/hands` shows each hand's level; `/trust HAND 1-4` changes it; `/stop` pauses every hand, `/go`
resumes. A new rule spends its first week in dry run (the evening digest says what it would have done).

- **Follow-ups**: your promises and other people's (`/waiting`), with a nudge drafted for you to send.
- **People and money**: `/keep NAME 14` (keep in touch), `/birthday NAME DD-MM`, `/owe`, `/upi NAME AMOUNT ID`
  (a link you open and pay yourself), bills coming from your repeating payments, vault expiry reminders.
- **Lists**: heard in conversation ("doodh khatam ho gaya" → shopping: milk), `/list`, `/got N`.
- **Calendar**: events heard in conversation are offered with one tap; `/cal add TITLE at YYYY-MM-DD HH:MM`;
  `/plan TASK 2h` finds free time. Your phone reads them from `http://pi5.tail6fb6c6.ts.net:8770/calendar.ics`
  (the ICSx5 app: any username, the token as password). A brief arrives 30 min before a meeting, notes after.
- **Mail**: put your account in `~/.config/jarvis/mail.env` yourself (see `pi/mailhand.py`). It reads without
  marking anything read, files receipts and bills, drafts replies in your voice, and sends only after your tap
  (reply to a draft with your own wording to change it). Work addresses are only drafted. `/unsubscribe`.
- **Work**: `/research TOPIC`, `/draft WHAT`, `/code FOLDER: TASK` (Claude Code on a copy of a git folder you
  listed in `"code_folders"`; you see the diff, one tap applies it, uncommitted), `/watchpage URL | CONDITION`.
- **Rules**: `/rule file every Swiggy payment as food`, `/rule when I arrive at the lab, turn on do not
  disturb`, `/rule when a meeting starts, turn on do not disturb`. `/rules`, `/unrule N`.
- **Phone**: `/alarm 6:30`, `/timer 10m`, `/navigate PLACE` arrive as a notification you tap; `/dnd on|off` runs
  by itself once you tap *Allow Do Not Disturb control* in the app.
- **Laptop**: run **JarvisLaptop.exe** (jarvis-latest release); in its Settings list the folders it may work
  in. `/laptop FOLDER: TASK` runs Claude Code there after your tap (file tools only). Its *Screen memory* (off
  until you tick it) puts the text of the window you're using on your timeline, never password managers,
  banking, UPI or trading apps, private windows or OTP screens.

## 7. Voice and wearables (M7)

- **Desk voice**: plug a USB speakerphone into the Pi and run `JARVIS_DESK=1 ./install.sh` once. Say "Hey
  Jarvis" (or "OK Jarvis"), then your question in English, Hindi or Marathi: timers, the time and "remember
  that …" are handled on the Pi; anything else is answered from your memory and read out (Hindi voice for
  Devanagari). The wake word runs locally and keeps nothing. `desk.py say hello` tests the speaker.
- **Pendant and glasses**: two Seeed XIAO ESP32-S3 Sense boards. Flash `JarvisPendant-xiao-esp32s3.bin` or
  `JarvisGlasses-xiao-esp32s3.bin` (jarvis-latest release) at 0x0, add a button between D1 and GND, then in the
  app: *Wearables → Connect wearables*. They record only while Jarvis is listening (quiet hours and Pause
  apply), their LED shows it, and the button bookmarks the moment. The pendant's audio becomes the usual chunks
  (the phone's microphone rests meanwhile); the glasses take a photo a minute and on the button, onto your
  timeline (kept 7 days unless bookmarked). Descriptions of photos by Claude are off unless you set
  `"photos": {"describe": true}`, because photos of people around you would go to Anthropic.

## Resources: what Jarvis costs each device

Every 5 minutes the Pi measures itself and each Jarvis service, and the phone, laptop and wearables send their own
figures. See them with Telegram `/resources [hours]`, the dashboard's **Resources** tab, or the evening brief.

| Device | Measured |
|---|---|
| Pi | CPU (average, peak), RAM and swap, temperature, CPU throttling and **under-voltage** (the power supply), input voltage, SD card free space and the size of each Jarvis folder, data over Tailscale; per service (server, transcriber, Telegram, desk) CPU, memory, swap and disk I/O; each one-shot job's CPU and peak memory (notes, briefs, hands, reflection, research); model calls (count, time, size, failures); data per server route. GPU: Jarvis runs nothing on it. |
| Phone | Jarvis's CPU time, memory, data on Wi-Fi and on mobile, storage it holds, time recorded, Bluetooth data; the battery level and how fast it falls while unplugged (Android gives apps no per-app battery figure: that's the whole phone; Settings → Battery shows Jarvis's share). |
| Laptop | The companion's CPU and memory (with any task it runs), its data, its GPU share (Windows counters, every 15 min), the battery. |
| Pendant, glasses | Uptime, free memory, chip temperature, battery voltage if you wire it (two 200 kΩ resistors from BAT+ to A0; set `BATTERY_PIN`). |

Telegram alerts (each at most every 6 hours): power supply under-voltage, the Pi at 80 °C, under 2 GB free, memory
nearly exhausted, more than 2 hours of recordings waiting, the phone under 15% while recording. History: 30 days in
`~/jarvis/resources.db`.

## 8. Telegram commands

| Command | What it does |
|---|---|
| any question · voice note · `/search` · `/today` | answers from memory; memos; search; today's conversations |
| `/remember` · `/forget N` · `/star [N]` | save a note; delete the last N minutes; mark the last N minutes important |
| `/resources [hours]` | what Jarvis used on the Pi, phone, laptop and wearables (default 24 h) |
| `/who NAME` · `/people [role]` · `/crm` | a person's page; everyone; mentors, investors, co-founders, customers |
| `/promises` · `/ideas` · `/brag [TEXT]` · `/howto TOPIC` | open promises; recurring ideas; your wins; how-tos |
| `/here` · `/where` · `/remind at PLACE: TEXT` · `/money` · `/subs` | places, arrival reminders, spending |
| `/lab TEXT` · `/ddp` | DDP lab journal; draft this week's update for your guide |
| `/learn` (reply to grade) · `/learn topics add X` | AI & Data drills with spaced repetition |
| `/radar add TOPIC` · `/radar now TOPIC` | startup radar: overnight web research into your library |
| `/interview start [NAME]` · `/interview stop` · `/board` | interview copilot and problem board (ask for consent first) |
| `/build IDEA` · `/builds` | prototype factory: built overnight, private `/p/...` link |
| `/joining [add ITEM / done N / date YYYY-MM-DD / scan / questions / role TITLE]` | Accenture joining copilot |
| `/learn path` · `/cert add NAME by DATE` · `/brag review` | learning path, certifications, self-review |
| `/paper` · `/papers` · `/read N` · `/cite N [style]` · `/bib` · `/watch add TOPIC` | paper library and watch |
| `/analyse [set CMD]` · `/thesis` · `/chapter N` | DDP analysis reruns and chapter drafts |
| `/exam add Q \| A` · `/status` | memory exam; Pi status |

Voice notes that start with **brag**, **idea** or **lab** are filed there automatically. A file's caption
(**paper**, **lab**, **data**, **accenture**) decides where it goes; with no caption it goes to your library.

## Known limits of this first version

- **A ~0.3 s gap every 5 minutes**, when one chunk ends and the next starts. Rarely clips a word.
- **It doesn't restart itself after the phone reboots.** Android doesn't allow a microphone service to
  start from boot; open Jarvis and tap Start.
- **"Upload on Wi-Fi only"** relies on Tailscale reporting the Wi-Fi as unmetered. If chunks wait
  forever while you're on Wi-Fi, turn that switch off.
- **Silence is uploaded too** (~14 MB an hour). The Pi discards it; trimming on the phone would save data.
- **Hindi and Marathi are written in Devanagari**, English words in them too ("ह्यूमिडिटी रेशियो"). Search by
  meaning finds them from English questions; word search needs the Devanagari spelling.
- **Hindi-English switching is the weak spot** (26 errors per 100 against Apex's 14.5 on the test clip). If
  your real Hinglish reads badly, the next step is an overnight Apex pass over mixed pieces.
- **Speed on the Pi** is estimated, not measured: about 0.6 s of computing per second of talk.
- **The voice threshold (0.4) was calibrated on two test speakers**, not your voice and phone. After a
  day, run `transcriber.py calibrate` and adjust `me_threshold` if needed. If your own lines come out as
  "other": learn the print again from several recordings of you (`transcriber.py enrol A.aac B.aac ...`,
  e.g. voice memos in each language; every kept line is then marked again), check where your voice scores
  with `transcriber.py calibrate --me A.aac B.aac`, and after changing `me_threshold` run
  `transcriber.py relabel --all`. The running service picks up a new voice print by itself.
- **Better code, old lines:** `transcriber.py retranscribe [YYYY-MM-DD ...]` transcribes kept chunks (those
  whose audio is still on the Pi) again and replaces their lines; conversations stay and their notes are
  rewritten. Stop `jarvis-transcriber` first, so the models aren't loaded twice.
- Audio is AAC, 16 kHz mono, 32 kbps: a clean format for speech recognition, unlike a 24 kbps MP3.

## Files

| Path | What it is |
|---|---|
| `android/` | The phone app (Kotlin, no libraries). Built by `.github/workflows/build-jarvis.yml`. |
| `pi/install.sh` | Installs or updates everything on the Pi (user services, no sudo). |
| `pi/HANDOFF.md` | Instructions to paste into the Pi chat, one approval per section. |
| `pi/receiver.py` | The server: uploads, ask, search, replay, enrol, memo, forget (standard library). |
| `pi/transcriber.py` | Silence, voice print, language, transcript, keep-or-drop. |
| `pi/voice.py` | Decoding, speech detection, the voice print. |
| `pi/memory.py` | The SQLite memory store with full-text search. |
| `pi/ask.py`, `pi/notes.py`, `pi/llm.py` | Answers, conversation notes and facts, the model router. |
| `pi/mcp_server.py` | Your memory for Claude chats on the Pi (MCP over stdio). |
| `pi/telegram_bot.py`, `pi/approve_hook.py` | Telegram front door; phone approvals for Claude Code. |
| `pi/common.py` | Paths and settings (defaults, `~/jarvis/config.json` overrides). |
| `pi/brain.py`, `pi/embed.py` | Brain 2: memory types, pages, vault, search by meaning (e5 + sqlite-vec). |
| `pi/reflect.py`, `pi/brief.py`, `pi/exam.py` | Nightly reflection, briefs and drills on Telegram, the memory exam. |
| `pi/timeline.py`, `pi/library.py`, `pi/ui.html` | Places, health, money, laptop; the library; the dashboard. |
| `pi/life.py`, `pi/research.py` | DDP journal, drills, interviews, prototypes, joining; radar and builds. |
| `pi/papers.py`, `pi/ddp.py` | Paper library and watch; structured lab log, analysis reruns, thesis drafts. |
| `pi/hands.py`, `pi/handsd.py`, `pi/rules.py` | The hands' levels, approvals, undo, audit; their clock; your rules. |
| `pi/everyday.py`, `pi/workhands.py`, `pi/mailhand.py`, `pi/calhand.py`, `pi/devices.py` | The hands themselves. |
| `pi/desk.py`, `pi/photos.py` | Desk voice; photos from the glasses. |
| `laptop/jarvis_laptop.py` | The Windows laptop companion. |
| `wearables/pendant`, `wearables/glasses` | ESP32-S3 firmware for the pendant and the memory glasses. |
| `BAKEOFF.md` | How the speech models were chosen, with results. |
| `pi/systemd/` | The user units. |
| `pi/test_*.py` | Tests. Stdlib ones: `python3 test_memory.py` etc.; `test_transcriber.py` needs the venv and audio. |
