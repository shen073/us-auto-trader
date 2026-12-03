"""Alerts (optional): Telegram and/or Discord. Configure either or both in Settings.

Telegram: talk to @BotFather -> /newbot -> copy the token. Send any message to your new bot,
          then use the app's "Find my chat id" button.
Discord:  in your server, Channel settings -> Integrations -> Webhooks -> New Webhook ->
          Copy Webhook URL, and paste it into Settings.
Messages are sent on a background thread; failures are logged, never raised.
"""
import json
import logging
import queue
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger(__name__)
API = "https://api.telegram.org/bot{token}/{method}"
DISCORD_PREFIX = ("https://discord.com/api/webhooks/", "https://discordapp.com/api/webhooks/")
DISCORD_LIMIT = 1900  # Discord allows 2000 characters per message; leave room for the code fence
SEND_SPACING_S = 0.6  # pause between queued messages


class Notifier:
    def __init__(self, token="", chat_id="", throttle_s=1800, discord_webhook=""):
        self.token, self.chat_id, self.throttle_s = token.strip(), str(chat_id).strip(), throttle_s
        self.discord = discord_webhook.strip()
        self._last = {}
        self._queue = None

    @property
    def telegram_on(self):
        return bool(self.token and self.chat_id)

    @property
    def discord_on(self):
        return self.discord.startswith(DISCORD_PREFIX)

    @property
    def enabled(self):
        return self.telegram_on or self.discord_on

    def send(self, text, key=None, block=False):
        """Send to every configured channel. key: messages with the same key are sent at most
        once per throttle window. Returns True if it was sent (or queued) somewhere."""
        if not self.enabled:
            return False
        if key:
            now = time.time()
            if now - self._last.get(key, 0) < self.throttle_s:
                return False
            self._last[key] = now
        if block:
            return self._post_all(text)
        # one background sender per notifier, so bursts go out one by one (Discord rate-limits bursts)
        if self._queue is None:
            self._queue = queue.Queue()
            threading.Thread(target=self._sender, daemon=True).start()
        self._queue.put(text)
        return True

    def _sender(self):
        while True:
            text = self._queue.get()
            self._post_all(text)
            time.sleep(SEND_SPACING_S)

    def _post_all(self, text):
        ok = []
        if self.telegram_on:
            ok.append(self._post(text))
        if self.discord_on:
            ok.append(self._post_discord(text))
        return bool(ok) and all(ok)

    def _post(self, text):
        try:
            body = urllib.parse.urlencode({"chat_id": self.chat_id, "text": text}).encode()
            with urllib.request.urlopen(API.format(token=self.token, method="sendMessage"), body, timeout=10) as r:
                return json.load(r).get("ok", False)
        except Exception as e:  # noqa: BLE001
            log.warning("Telegram send failed: %s", e)
            return False

    def _post_discord(self, text):
        """Multi-line messages (like the daily report) go in a code block so columns line up;
        long ones are split into several messages."""
        try:
            multi = "\n" in text
            chunks, cur = [], ""
            for line in text.splitlines() or [""]:
                if len(cur) + len(line) + 1 > DISCORD_LIMIT:
                    chunks.append(cur)
                    cur = ""
                cur += line + "\n"
            chunks.append(cur)
            for c in chunks:
                content = f"```\n{c}```" if multi else c.strip()
                req = urllib.request.Request(self.discord, data=json.dumps({"content": content}).encode(),
                                             headers={"Content-Type": "application/json",
                                                      "User-Agent": "US-Auto-Trader"})
                for attempt in range(4):
                    try:
                        with urllib.request.urlopen(req, timeout=10) as r:
                            if r.status not in (200, 204):
                                return False
                        break
                    except urllib.error.HTTPError as e:
                        if e.code != 429 or attempt == 3:
                            raise
                        wait = min(float(e.headers.get("Retry-After") or 1), 10)  # Discord says how long
                        log.info("Discord rate limit, retrying in %.1fs", wait)
                        time.sleep(wait + 0.2)
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("Discord send failed: %s", e)
            return False


def find_chat_id(token):
    """Chat id of the most recent message sent to the bot, or None."""
    with urllib.request.urlopen(API.format(token=token.strip(), method="getUpdates"), timeout=10) as r:
        res = json.load(r).get("result", [])
    for upd in reversed(res):
        msg = upd.get("message") or upd.get("channel_post")
        if msg:
            return str(msg["chat"]["id"])
    return None
