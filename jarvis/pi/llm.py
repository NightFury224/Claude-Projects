"""One way for every Jarvis service to ask a model something.

Order (config llm.order): Claude Code on this Pi, signed in with your Claude plan (no API key,
no extra cost), then Gemini if ~/.config/jarvis/gemini_key exists.

Claude Code runs headless from an empty folder with no tools, no MCP servers and only that
folder's (empty) settings, so your Pi chats' hooks and the TALK board are never triggered by
a Jarvis call, and nothing is saved to the session history.
"""
import json
import os
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path

from common import config, read_secret


class LLMError(RuntimeError):
    pass


def find_claude():
    for candidate in (shutil.which("claude"), Path.home() / ".local" / "bin" / "claude",
                      Path.home() / ".claude" / "local" / "claude"):
        if candidate and Path(candidate).exists():
            return str(candidate)
    return None


def claude(prompt, model="sonnet", timeout=180):
    program = find_claude()
    if not program:
        raise LLMError("Claude Code is not installed for this user")
    token = read_secret("claude_token")  # optional long-lived token from `claude setup-token`
    env = {**os.environ, **({"CLAUDE_CODE_OAUTH_TOKEN": token} if token else {})}
    with tempfile.TemporaryDirectory(prefix="jarvis-llm-") as work:
        args = [program, "-p", "--model", model, "--tools", "", "--strict-mcp-config",
                "--setting-sources", "local", "--no-session-persistence", "--max-turns", "2",
                "--output-format", "text"]
        try:
            out = subprocess.run(args, input=prompt, capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", cwd=work, env=env, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise LLMError(f"Claude took over {timeout} s") from None
    reply = (out.stdout or "").strip()
    if out.returncode != 0 or not reply:
        detail = (out.stderr or reply or f"exit code {out.returncode}").strip()[:300]
        raise LLMError(f"Claude Code failed: {detail}")
    return reply


def gemini(prompt, timeout=120, model="gemini-flash-latest"):
    key = read_secret("gemini_key")
    if not key:
        raise LLMError("no Gemini key")
    body = json.dumps({"contents": [{"role": "user", "parts": [{"text": prompt}]}],
                       "generationConfig": {"temperature": 0.2}}).encode()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json",
                                                          "x-goog-api-key": key})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.load(r)
        return "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"]).strip()
    except Exception as e:  # noqa: BLE001
        raise LLMError(f"Gemini failed: {e}") from None


def complete(prompt, cfg=None):
    """The first provider that answers wins. Raises LLMError listing every failure."""
    cfg = (cfg or config())["llm"]
    errors = []
    for name in cfg["order"]:
        try:
            if name == "claude":
                return claude(prompt, cfg.get("claude_model", "sonnet"), cfg.get("timeout_s", 180))
            if name == "gemini":
                return gemini(prompt, cfg.get("timeout_s", 120), cfg.get("gemini_model", "gemini-flash-latest"))
        except LLMError as e:
            errors.append(str(e))
    raise LLMError("; ".join(errors) or "no model configured")


def parse_json(reply):
    """The JSON object in a reply, tolerating a code fence or a sentence around it."""
    start, end = reply.find("{"), reply.rfind("}")
    if start < 0 or end <= start:
        raise LLMError(f"no JSON in reply: {reply[:200]}")
    return json.loads(reply[start:end + 1])
