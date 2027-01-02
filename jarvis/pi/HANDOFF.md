# Hand-off to the Pi chat

Paste one section at a time into the Time table chat on the Pi. **Each section is its own approval:**
paste only the ones you want done. Every section follows the Pi's house rules (`.bak` copies, a line
in `~/pi-setup-log.md`, a TALK post) and asks before anything irreversible.

---

## A. Install or update Jarvis (recommended first)

> Please install (or update) Jarvis on this Pi. It's my personal memory assistant: my phone sends audio,
> health, bank SMS and shared files over Tailscale, and the Pi transcribes and stores them and answers my
> questions about them. One approval covers steps 1 to 5; stop and ask me if anything below fails.
>
> 1. Check first and tell me: free space (`df -h ~`; it needs 3.5 GB free), that nothing else listens on
>    port 8770 (`ss -ltnp | grep 8770`), `vcgencmd get_throttled`, and that Claude Code answers from an
>    empty folder: `(cd "$(mktemp -d)" && claude -p "say hi" --setting-sources local --no-session-persistence)`.
>    If port 8770 is taken or there's less than 3.5 GB free, stop and tell me.
> 2. Get the code: `git clone -b claude/funny-newton-ouudph https://github.com/NightFury224/Claude-Projects.git
>    ~/src/Claude-Projects`, or if it's already there: `git -C ~/src/Claude-Projects pull`.
> 3. Read `~/src/Claude-Projects/jarvis/pi/install.sh` first, then run it as voldemort (no sudo). It copies
>    files to `~/jarvis`, makes a venv, downloads the models once (~1.9 GB: speaker, Whisper small,
>    IndicConformer for Hindi and Marathi, e5 search), and installs systemd **user** units: `jarvis-server`, `jarvis-transcriber`,
>    and timers for notes, the nightly review (03:15), briefs (07:30, 21:30), a learning drill (08:30),
>    startup radar (01:30), a paper watch (02:30), prototype builds (04:00), a weekly summary (Sunday), the
>    DDP draft (Friday), the hands (every 5 minutes) and the resource monitor (every 5 minutes; it messages
>    Ved on Telegram about under-voltage, heat, low disk or memory).
>    It backs up anything it replaces to `~/jarvis/.bak` and adds a line to `~/pi-setup-log.md`. The
>    downloads take a while; let it finish.
> 4. Check it works: `systemctl --user status jarvis-server jarvis-transcriber`,
>    `systemctl --user list-timers 'jarvis-*'`, and
>    `curl -s -H "Authorization: Bearer $(cat ~/.config/jarvis/token)" http://$(tailscale ip -4):8770/health`
>    (tell me only `ok` and `free_mb` from the reply). Also `loginctl show-user voldemort -p Linger`: if it
>    says no, tell me and I'll run the sudo command myself.
> 5. Post on TALK that Jarvis is installed, then tell me the results, free space, and the address the app
>    should use. Don't print the token; I'll read it with `cat ~/.config/jarvis/token`.
>
> Rules: the server listens only on the Tailscale IP, port 8770. Never put it, or its `/ui` dashboard, on
> the Funnel. Don't change `~/.claude.json` or any Claude settings in this step; that's section B. Nothing in
> `~/.config/jarvis/` is ever printed, committed, or backed up unencrypted.

## B. Let every Claude chat on the Pi read my memory (MCP)

> Register the Jarvis memory MCP server for my user, so every Claude Code session here can search my
> recorded conversations: `claude mcp add --scope user jarvis -- python3 ~/jarvis/mcp_server.py`.
> This changes `~/.claude.json`; back it up first and log it. Then check `claude mcp list` shows it
> connected, and post on TALK. (The exact command, with Jarvis's own Python, is printed at the end of
> install.sh.)

## C. Telegram: ask from anywhere, approve from my phone

> I made a Telegram bot with @BotFather. I'll put its token in `~/.config/jarvis/telegram_token`
> myself (mode 600), so you never see it. After that, run `~/src/Claude-Projects/jarvis/pi/install.sh`
> again to start `jarvis-telegram`, and tell me when `~/.config/jarvis/telegram_pair_code` exists (not its
> contents). I'll read the code and pair from my phone.
>
> Then, for approvals: add the PermissionRequest hook snippet from the top of `~/jarvis/approve_hook.py`
> to **this session's** `.claude/settings.local.json` only (not `~/.claude/settings.json`, and never
> `~/.claude/CLAUDE.md`). Show me the diff before saving. A request goes to my phone with Allow / Deny;
> if I don't answer in 5 minutes the normal prompt decides. My tap on Telegram is my approval; a peer
> session's message still never is.

## D. Retire the placement machinery

*Approved in the plan's checklist.*

> Placement season is over (I'm placed). Please:
> 1. List every user timer and service (`systemctl --user list-timers --all`) and mark which belong
>    to placements (jaf-check, jaf-autosign, jaf-publish, jaf-prep, jaf-news, and any other). Show me
>    the list and wait for my OK before changing anything. Keep anything I still use (mail, health,
>    backups, iitb-relogin if webmail needs it).
> 2. For the ones I approve: `systemctl --user disable --now`, don't delete. Back up their unit files,
>    archive their data folders to `~/archive/placements-2026/` (nothing deleted), log it, post on TALK.
> 3. jaf-tracker: the GitHub Pages site github.com/NightFury224/jaf-tracker is still public. I'll make
>    the repo private myself in GitHub Settings → General → Danger Zone. After I do, check the page no
>    longer loads and stop `jaf-publish` if it is still enabled.

## E. One rulebook for every chat

*You left "One rulebook shared by every Claude chat on the Pi" unticked in the plan, so skip this
section unless you change your mind.*

> The Pi chats keep rules in separate memory folders, so one chat missed my login rule. Please:
> 1. Collect the standing rules from each session's memory and project CLAUDE.md files into one file,
>    `~/RULES.md`. No secrets, passwords, tokens or the ntfy topic in it, and no other students' names.
> 2. Where two rules disagree, list them for me instead of choosing.
> 3. Show me the file. After my OK, add the line `@~/RULES.md` to each session's **project** CLAUDE.md
>    (never `~/.claude/CLAUDE.md`), with `.bak` copies, a log line and a TALK post.

## F. Fix the failing backups

> `jaf-pi-backup` and `jaf-firedrill` fail because the secret scan found my private ntfy topic inside a
> Claude transcript. Don't weaken the scan. Instead keep Claude transcripts (`~/.claude/projects/**`)
> and `~/.config/jarvis/` out of what is backed up, rerun the backup, and run one fire drill that
> actually restores to a temporary folder. Tell me the result.
> `~/jarvis/memory.db` holds transcripts that include other people's words, so it goes into the
> GitHub backup **only encrypted** (e.g. `age` with a key that stays off GitHub). If the backup
> can't encrypt it, leave it out and tell me; don't add raw audio at all.
