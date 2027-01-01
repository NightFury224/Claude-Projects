# Jarvis

A personal memory assistant. Your phone listens, the Pi stores and transcribes, and later you can ask
questions about past conversations.

**Built so far:** step 1 of 3.

1. **Capture** (this folder): the phone app records in 5-minute chunks and uploads them to the Pi over
   Tailscale; the Pi receiver stores them.
2. **Transcription and speaker labels** (next): which model and where depends on the benchmark in
   progress. English lecture audio is already accurate with `small` on the Pi; Hindi is not.
3. **Ask-anything memory** (after that): search over transcripts on the Pi, answers from a stronger model.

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

Before using it around other people, settle your own rules: who you record, how long raw audio is kept,
and whether audio may ever go to a cloud service. Recording students (minors) in particular is better
kept out of it — that's what quiet hours are for.

---

## 1. Set up the Pi

Copy `pi/receiver.py` to the Pi as `~/jarvis/receiver.py`, then:

```bash
python3 ~/jarvis/receiver.py          # first run: creates the token, shows the address; Ctrl+C to stop
cat ~/.config/jarvis/token            # you'll paste this into the app
```

Run it permanently with systemd (the unit assumes the Pi user `voldemort`; edit it if yours differs).
On this Pi, follow its house rules while doing it: a `.bak-YYYY-MM-DD-HHMM` copy of anything replaced,
a line in `~/pi-setup-log.md`, and a TALK post.

```bash
sudo cp jarvis-receiver.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now jarvis-receiver
journalctl -u jarvis-receiver -f      # see uploads arrive
```

Chunks land in `~/jarvis/inbox/` as `<start ms>_<duration ms>.aac`. The receiver refuses uploads when
free space drops below 1.5 GB (the phone keeps them and retries), which matters on the 32 GB SD card.

**Before relying on it, fix the Pi's power supply.** The current one negotiates only 900 mA and the Pi has
had under-voltage resets; sustained recording and transcription will make that worse. The official 27 W
supply very likely also gets the NVMe HAT detected, which solves storage.

## 2. Install the app

On the phone, open **github.com/NightFury224/Claude-Projects → Releases → "Jarvis (latest build)"** and
install **Jarvis.apk** (allow installing unknown apps; choose *Install anyway* if Play Protect warns).

In the app:
1. **Pi** section: the address is `http://pi5.tail6fb6c6.ts.net:8770` (already filled in). Paste the
   token, tap **Test connection**. It should say *Connected* and how much space the Pi has.
2. Set **Quiet hours** if you want them, then **Save settings**.
3. Tap **Let Jarvis run in the background**, and also allow background activity in Realme's battery
   settings for Jarvis. Realme closes background apps aggressively otherwise.
4. Tap **Start listening**. Allow the microphone and notifications.
5. Add the **Jarvis** tile: pull down Quick Settings → edit (pencil) → drag *Jarvis* in.

Tailscale must be on on the phone for uploads. Chunks wait on the phone until it is.

## Known limits of this first version

- **A ~0.3 s gap every 5 minutes**, when one chunk ends and the next starts. Rarely clips a word.
- **It doesn't restart itself after the phone reboots.** Android doesn't allow a microphone service to
  start from boot; open Jarvis and tap Start.
- **"Upload on Wi-Fi only"** relies on Tailscale reporting the Wi-Fi as unmetered. If chunks wait
  forever while you're on Wi-Fi, turn that switch off.
- **Silence is uploaded too** (~14 MB an hour). Trimming silence on the phone would cut that a lot; for
  now the Pi will do it before transcription.
- Audio is AAC, 16 kHz mono, 32 kbps: a clean format for speech recognition, unlike a 24 kbps MP3.

## Files

| Path | What it is |
|---|---|
| `android/` | The phone app (Kotlin, no libraries). Built by `.github/workflows/build-jarvis.yml`. |
| `pi/receiver.py` | The upload receiver (Python standard library only). |
| `pi/test_receiver.py` | Its tests: `cd pi && python3 -m unittest test_receiver` |
| `pi/jarvis-receiver.service` | systemd unit for the receiver. |
