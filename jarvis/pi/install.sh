#!/usr/bin/env bash
# Install or update Jarvis on the Pi, as your normal user (no sudo). Safe to run again for updates.
#
#   git clone -b claude/funny-newton-ouudph https://github.com/NightFury224/Claude-Projects.git
#   cd Claude-Projects/jarvis/pi && ./install.sh
#
# Follows the Pi's house rules: every file it replaces is first copied to
# ~/jarvis/.bak/NAME.bak-YYYY-MM-DD-HHMM, and one line is added to ~/pi-setup-log.md.
# It does NOT register the MCP server or the approval hook: those change your Claude Code settings,
# so it prints the commands instead.
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/jarvis"
UNITS="$HOME/.config/systemd/user"
STAMP="$(date +%Y-%m-%d-%H%M)"
ME="${USER:-$(id -un)}"
REV="$(git -C "$SRC" rev-parse --short HEAD 2>/dev/null || echo unknown)"
SPEAKER_MODEL="3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx"
SPEAKER_URL="https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/$SPEAKER_MODEL"
# Hindi and Hinglish: Oriserve's Whisper-Hindi2Hinglish-Apex (Apache-2.0), converted by this repo's
# "Build Jarvis models" workflow. It won the bake-off: ~4% errors on Hindi where Whisper small had ~43%.
APEX_URL="https://github.com/NightFury224/Claude-Projects/releases/download/jarvis-models/apex-ct2-int8.tar.gz"
# Hindi and Marathi: AI4Bharat IndicConformer 600M (MIT) packaged for sherpa-onnx, one file per language,
# pinned to one revision and checked against its SHA-256 (bake-off 2 winner for Marathi and Hindi).
IC_URL="https://huggingface.co/Gowtham-Docglasses-AI/indic-conformer-600m-sherpa-onnx-int8/resolve/9fa6d9a76a863c4449935086f56155d3bc3994c1"
IC_SHA_hi="e7d10ea05377022004fb548c3d59bc0c114bd62276f0190410c0da64e16d4930"
IC_SHA_mr="c032dd8418d50de53de1b7314bb8a8d85552d4e4c2b011e0f7807bf82b73f9c4"
IC_SHA_tokens="d4130fcac3d8300b5c225070b01a23487087835465b6898ea5ebf7023e7e55b4"
# Search by meaning: multilingual-e5-small, int8 ONNX (MIT), pinned to one revision.
E5_URL="https://huggingface.co/Xenova/multilingual-e5-small/resolve/761b726dd34fb83930e26aab4e9ac3899aa1fa78"

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
# fetch URL FILE: download with resume, retrying any error (some networks drop GitHub's file
# server often: TLS errors and timeouts). Writes FILE only when the download is complete.
fetch() {
  local url="$1" out="$2" try
  for try in $(seq 1 30); do
    if curl -fL --connect-timeout 20 --retry 3 --retry-all-errors --retry-delay 2 -C - -o "$out.part" "$url"; then
      mv "$out.part" "$out"
      return 0
    fi
    echo "  download interrupted (try $try of 30); resuming in 5 s..."
    sleep 5
  done
  echo "Couldn't download $url after 30 tries. Run install.sh again later; it resumes."
  return 1
}
[ "$(id -u)" -ne 0 ] || { echo "Run this as your normal user, not root."; exit 1; }
for tool in python3 ffmpeg tailscale; do
  command -v "$tool" >/dev/null || { echo "Missing: $tool"; exit 1; }
done
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || { echo "Needs Python 3.10 or newer."; exit 1; }
python3 -c 'import sqlite3; sqlite3.connect(":memory:").execute("CREATE VIRTUAL TABLE t USING fts5(x)")' \
  || { echo "This Python's SQLite lacks FTS5 full-text search."; exit 1; }
FREE_MB=$(df -Pm "$HOME" | awk 'NR==2 {print $4}')
NEED_MB=3500; [ -d "$HOME/jarvis/models" ] && NEED_MB=800   # an update downloads only what's new
[ "$FREE_MB" -gt "$NEED_MB" ] || { echo "Only ${FREE_MB} MB free; Jarvis needs about 2.5 GB for models plus room for audio."; exit 1; }

say "1/5  Files -> $DEST (backups of replaced files in $DEST/.bak)"
mkdir -p "$DEST/.bak" "$UNITS"
changed=()
backup_copy() {  # backup_copy SOURCE TARGET
  if [ -e "$2" ] && ! cmp -s "$1" "$2"; then
    cp -p "$2" "$DEST/.bak/$(basename "$2").bak-$STAMP"
  fi
  if ! cmp -s "$1" "$2" 2>/dev/null; then
    cp "$1" "$2"
    changed+=("$(basename "$2")")
  fi
}
for f in "$SRC"/*.py "$SRC"/ui.html; do
  case "$(basename "$f")" in test_*) continue ;; esac
  backup_copy "$f" "$DEST/$(basename "$f")"
done
chmod +x "$DEST"/*.py
for f in "$SRC"/systemd/*; do
  backup_copy "$f" "$UNITS/$(basename "$f")"
done

say "2/5  Python packages in $DEST/venv (faster-whisper, sherpa-onnx; ~100 MB, ready-made for the Pi)"
[ -x "$DEST/venv/bin/python" ] || python3 -m venv "$DEST/venv"
"$DEST/venv/bin/pip" install -q --upgrade pip
"$DEST/venv/bin/pip" install -q "faster-whisper==1.2.1" "sherpa-onnx==2.0.4" numpy "sqlite-vec==0.1.9" \
  "pypdf==7.4.2" "trafilatura==2.4.0"

say "3/5  Models (speaker 29 MB, Whisper small ~480 MB, Hindi and Marathi 2 x 660 MB, meaning 120 MB; once)"
mkdir -p "$DEST/models"
if [ ! -s "$DEST/models/$SPEAKER_MODEL" ]; then
  fetch "$SPEAKER_URL" "$DEST/models/$SPEAKER_MODEL"
fi
mkdir -p "$DEST/models/indicconformer"
for part in hi mr tokens; do
  file="indicconformer-$part.int8.onnx"; [ "$part" = tokens ] && file="indicconformer-tokens.txt"
  target="$DEST/models/indicconformer/$file"
  want_var="IC_SHA_$part"
  if [ ! -s "$target" ] || ! echo "${!want_var}  $target" | sha256sum -c --status; then
    free_now=$(df -Pm "$HOME" | awk 'NR==2 {print $4}')
    [ "$part" = tokens ] || [ "$free_now" -gt 1500 ] || { echo "Only ${free_now} MB free; not downloading $file."; exit 1; }
    rm -f "$target"
    fetch "$IC_URL/$file" "$target"
    echo "${!want_var}  $target" | sha256sum -c --status || { rm -f "$target"; echo "$file damaged; run again."; exit 1; }
  fi
done
# Apex (the earlier Hindi model) is kept only where it's already installed, or with JARVIS_APEX=1.
if [ "${JARVIS_APEX:-0}" = 1 ] && [ ! -s "$DEST/models/apex-ct2-int8/model.bin" ]; then
  fetch "$APEX_URL" "$DEST/models/apex-ct2-int8.tar.gz"
  fetch "$APEX_URL.sha256" "$DEST/models/apex-ct2-int8.tar.gz.sha256"
  (cd "$DEST/models" && sha256sum -c apex-ct2-int8.tar.gz.sha256) \
    || { rm -f "$DEST/models/apex-ct2-int8.tar.gz"; echo "Apex download damaged; run again."; exit 1; }
  tar -xzf "$DEST/models/apex-ct2-int8.tar.gz" -C "$DEST/models"
  rm -f "$DEST/models/apex-ct2-int8.tar.gz" "$DEST/models/apex-ct2-int8.tar.gz.sha256"
fi
mkdir -p "$DEST/models/e5-small"
for f in onnx/model_quantized.onnx tokenizer.json; do
  target="$DEST/models/e5-small/$(basename "$f")"
  [ -s "$target" ] || fetch "$E5_URL/$f" "$target"
done
"$DEST/venv/bin/python" -c 'from faster_whisper import WhisperModel; WhisperModel("small", device="cpu", compute_type="int8")' \
  2>&1 | grep -v -i warn || true

# Desk voice (M7): only with a USB speakerphone. Turn on with: JARVIS_DESK=1 ./install.sh (remembered after).
DESK_KWS="sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01"
DESK_KWS_URL="https://github.com/k2-fsa/sherpa-onnx/releases/download/kws-models/$DESK_KWS.tar.bz2"
DESK_KWS_SHA="f170013b4716e41b62b9bfd809687c207cef798ef9bc6534d524e17af9b6561a"
DESK_VAD_URL="https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx"
DESK_VAD_SHA="9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6"
PIPER_URL="https://huggingface.co/rhasspy/piper-voices/resolve/8d2c956a41f53fda9e69322732b123196795ab29"
if [ "${JARVIS_DESK:-0}" = 1 ] || [ -e "$DEST/desk.on" ]; then
  say "     Desk voice: wake word, voice detection and two voices (~150 MB, once)"
  touch "$DEST/desk.on"
  command -v arecord >/dev/null || echo "NOTE: arecord/aplay missing; install them once with: sudo apt install alsa-utils"
  "$DEST/venv/bin/pip" install -q "piper-tts==1.9.3"
  D="$DEST/models/desk"; mkdir -p "$D/voices"
  if [ ! -s "$D/silero_vad.onnx" ]; then
    fetch "$DESK_VAD_URL" "$D/silero_vad.onnx"
    echo "$DESK_VAD_SHA  $D/silero_vad.onnx" | sha256sum -c --status || { rm -f "$D/silero_vad.onnx"; echo "VAD damaged; run again."; exit 1; }
  fi
  if [ ! -d "$D/$DESK_KWS" ]; then
    fetch "$DESK_KWS_URL" "$D/kws.tar.bz2"
    echo "$DESK_KWS_SHA  $D/kws.tar.bz2" | sha256sum -c --status || { rm -f "$D/kws.tar.bz2"; echo "Wake-word model damaged; run again."; exit 1; }
    tar -xjf "$D/kws.tar.bz2" -C "$D" && rm -f "$D/kws.tar.bz2"
  fi
  for v in en/en_US/lessac/medium/en_US-lessac-medium:5efe09e69902187827af646e1a6e9d269dee769f9877d17b16b1b46eeaaf019f \
           hi/hi_IN/pratham/medium/hi_IN-pratham-medium:169964b0871667f6793416d4b35e97357a68ba1ad01df8580c28048989ee7693; do
    path="${v%%:*}"; want="${v##*:}"; name="$(basename "$path")"
    if [ ! -s "$D/voices/$name.onnx" ] || ! echo "$want  $D/voices/$name.onnx" | sha256sum -c --status; then
      fetch "$PIPER_URL/$path.onnx" "$D/voices/$name.onnx"
      echo "$want  $D/voices/$name.onnx" | sha256sum -c --status || { rm -f "$D/voices/$name.onnx"; echo "$name damaged; run again."; exit 1; }
    fi
    [ -s "$D/voices/$name.onnx.json" ] || fetch "$PIPER_URL/$path.onnx.json" "$D/voices/$name.onnx.json"
  done
fi

say "4/5  Services (systemd user units)"
systemctl --user daemon-reload
systemctl --user enable --now jarvis-server.service jarvis-transcriber.service jarvis-notes.timer \
  jarvis-reflect.timer jarvis-brief-morning.timer jarvis-brief-evening.timer jarvis-weekly.timer \
  jarvis-radar.timer jarvis-build.timer jarvis-ddp.timer jarvis-brief-drill.timer jarvis-papers.timer \
  jarvis-hands.timer jarvis-resources.timer
systemctl --user restart jarvis-server.service jarvis-transcriber.service
(cd "$DEST" && "$DEST/venv/bin/python" embed.py backfill) || true   # index what's already stored
if [ -e "$DEST/desk.on" ]; then
  systemctl --user enable --now jarvis-desk.service
  systemctl --user restart jarvis-desk.service
fi
if [ -s "$HOME/.config/jarvis/telegram_token" ]; then
  systemctl --user enable --now jarvis-telegram.service
  systemctl --user restart jarvis-telegram.service
fi
if [ "$(loginctl show-user "$ME" -p Linger --value 2>/dev/null)" != "yes" ]; then
  echo "NOTE: user services stop when you log out. Once, run:  sudo loginctl enable-linger $ME"
fi
sleep 3
systemctl --user --no-pager --lines=0 status jarvis-server.service jarvis-transcriber.service | grep -E "●|Active:" || true

say "5/5  Setup log"
printf -- '- %s  Jarvis install/update (git %s): changed %s. Backups in ~/jarvis/.bak/*.bak-%s. Units in ~/.config/systemd/user/jarvis-*.\n' \
  "$(date '+%Y-%m-%d %H:%M')" "$REV" "${changed[*]:-nothing}" "$STAMP" >> "$HOME/pi-setup-log.md"
echo "Added a line to ~/pi-setup-log.md (remember the TALK post)."

HOST=$(tailscale status --json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' 2>/dev/null || echo "this-pi.ts.net")
cat <<EOF

Done. Next steps:
  • Phone app → Pi address:  http://$HOST:8770
               token:        cat ~/.config/jarvis/token
  • Phone app → "Teach it my voice", so your own lines are marked as yours.
  • Telegram: make a bot with @BotFather, then
        printf '%s\n' 'BOT_TOKEN' > ~/.config/jarvis/telegram_token && chmod 600 ~/.config/jarvis/telegram_token
        ./install.sh            # starts the bot
        cat ~/.config/jarvis/telegram_pair_code   # then send /pair CODE to your bot
  • Memory for every Claude chat on the Pi (changes ~/.claude.json; your call):
        claude mcp add --scope user jarvis -- $DEST/venv/bin/python $DEST/mcp_server.py
  • Approvals on your phone for one chat: see $DEST/approve_hook.py for the settings snippet.
  • Logs:  journalctl --user -u jarvis-transcriber -f
EOF
