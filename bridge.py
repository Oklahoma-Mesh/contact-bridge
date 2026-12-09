"""Posts new mail from one IMAP folder into a Discord channel.

Every minute it looks in the folder for messages that don't carry the "posted" keyword yet, posts each one to a
Discord webhook, and then sets the keyword on it. The mailbox is the only record: nothing is stored here, and a
message is never deleted, moved or marked as read.

Settings come from the environment (see README.md). Any of them can be given as NAME_FILE instead, holding the
path of a file with the value, which is how secrets are mounted.
"""

from __future__ import annotations

import argparse
import email
import email.policy
import imaplib
import json
import logging
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser

log = logging.getLogger("bridge")

# Discord's limits for one embed, with room to spare.
MAX_TITLE = 250
MAX_AUTHOR = 250
MAX_BODY = 3500
MAX_FIELD = 1000

USER_AGENT = "OklahomaMeshContactBridge (https://github.com/Oklahoma-Mesh/contact-bridge, 1)"


# --- Settings ---------------------------------------------------------------------------------------------------


def setting(name: str, default: str | None = None) -> str:
    """Read NAME_FILE (a path) or NAME from the environment."""
    path = os.environ.get(f"{name}_FILE")
    if path:
        return pathlib.Path(path).read_text(encoding="utf-8").strip()
    value = os.environ.get(name, default)
    if value is None or value == "":
        sys.exit(f"Missing setting: {name}")
    return value


class Settings:
    def __init__(self, need_webhook: bool = True) -> None:
        self.imap_host = setting("IMAP_HOST")
        self.imap_port = int(setting("IMAP_PORT", "993"))
        self.imap_user = setting("IMAP_USER")
        self.imap_password = setting("IMAP_PASSWORD")
        self.folder = setting("IMAP_FOLDER", "INBOX")
        self.keyword = setting("POSTED_KEYWORD", "$DiscordPosted")
        self.poll_seconds = max(15, int(setting("POLL_SECONDS", "60")))
        self.max_per_cycle = max(1, int(setting("MAX_PER_CYCLE", "10")))
        self.heartbeat = pathlib.Path(setting("HEARTBEAT_FILE", "/tmp/bridge-heartbeat"))
        self.webhook = setting("DISCORD_WEBHOOK_URL") if need_webhook else ""
        if need_webhook and not self.webhook.startswith("https://"):
            sys.exit("DISCORD_WEBHOOK_URL must start with https://")


# --- Turning a message into a Discord post ----------------------------------------------------------------------


class _TextFromHtml(HTMLParser):
    """Keeps the words of an HTML message and drops the markup, scripts and styles."""

    BREAKS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote"}
    SKIP = {"script", "style", "head", "title"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skipping = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skipping += 1
        elif tag in self.BREAKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skipping:
            self.skipping -= 1
        elif tag in self.BREAKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skipping:
            self.parts.append(data)


def html_to_text(markup: str) -> str:
    parser = _TextFromHtml()
    try:
        parser.feed(markup)
        parser.close()
    except Exception:  # A broken page still gives us whatever came before the break.
        pass
    return "".join(parser.parts)


def _content(part: EmailMessage) -> str:
    try:
        content = part.get_content()
    except (LookupError, ValueError, UnicodeError):  # Unknown or wrong character set.
        payload = part.get_payload(decode=True) or b""
        content = payload.decode("utf-8", errors="replace")
    return content if isinstance(content, str) else ""


def body_text(msg: EmailMessage) -> str:
    """The message's text: the plain part if there is one, otherwise the HTML part without its markup."""
    try:
        plain = msg.get_body(preferencelist=("plain",))
        if plain is not None:
            return _content(plain)
        rich = msg.get_body(preferencelist=("html",))
        if rich is not None:
            return html_to_text(_content(rich))
    except Exception:
        log.warning("Could not read the body of a message", exc_info=True)
    return ""


def tidy(text: str) -> str:
    """Normalise line ends, trim trailing spaces and squeeze runs of blank lines."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def escape(text: str) -> str:
    """Stop Discord from turning a message's text into masked links or code blocks.

    A masked link, [friendly words](https://somewhere-else), is the one piece of Discord formatting that can
    mislead a reader, so square brackets are escaped. Plain addresses still show as what they are.
    """
    return re.sub(r"([\\`\[\]])", r"\\\1", text)


def cut(text: str, limit: int, note: str = "…") -> str:
    return text if len(text) <= limit else text[: limit - len(note)].rstrip() + note


def attachment_names(msg: EmailMessage) -> list[str]:
    try:
        return [part.get_filename() or part.get_content_type() for part in msg.iter_attachments()]
    except Exception:
        return []


def failed_sender_check(msg: EmailMessage) -> bool:
    """True when our own mail server recorded that the sender's address failed DMARC.

    Only the topmost Authentication-Results header counts, because that is the one the receiving server adds.
    This is only ever used to add a warning, never to vouch for a sender.
    """
    results = msg.get_all("Authentication-Results") or []
    return bool(results) and re.search(r"\bdmarc=fail\b", str(results[0]), re.I) is not None


def build_post(msg: EmailMessage) -> dict:
    """The JSON body for Discord's "execute webhook" call."""
    name, address = parseaddr(str(msg.get("From", "")))
    sender = f"{name} <{address}>" if name and address else (address or name or "Unknown sender")
    subject = tidy(str(msg.get("Subject", ""))) or "(no subject)"
    body = tidy(body_text(msg)) or "(no text in this message)"

    embed: dict = {
        "author": {"name": cut(sender, MAX_AUTHOR)},
        "title": cut(escape(subject), MAX_TITLE),
        "description": cut(escape(body), MAX_BODY, "\n\n… (cut short: the full message is in the mailbox)"),
    }

    fields = []
    reply_to = parseaddr(str(msg.get("Reply-To", "")))[1]
    if reply_to and reply_to.lower() != address.lower():
        fields.append({"name": "Replies go to", "value": cut(escape(reply_to), MAX_FIELD)})
    names = attachment_names(msg)
    if names:
        listed = ", ".join(escape(n) for n in names)
        fields.append({"name": f"Attachments ({len(names)}, not copied here)", "value": cut(listed, MAX_FIELD)})
    if failed_sender_check(msg):
        fields.append(
            {"name": "⚠ Sender check failed", "value": "This address did not pass verification and may be forged."}
        )
    if fields:
        embed["fields"] = fields

    try:
        embed["timestamp"] = parsedate_to_datetime(str(msg["Date"])).isoformat()
    except Exception:
        pass

    # Nothing in a message may ping anyone, whatever it contains.
    return {"allowed_mentions": {"parse": []}, "embeds": [embed]}


# --- Discord ----------------------------------------------------------------------------------------------------


def post_to_discord(webhook: str, payload: dict, attempts: int = 4) -> None:
    """Send one post. Raises if Discord doesn't accept it. The webhook address is never logged."""
    data = json.dumps(payload).encode("utf-8")
    url = webhook + ("&" if "?" in webhook else "?") + "wait=true"
    for attempt in range(1, attempts + 1):
        request = urllib.request.Request(
            url, data=data, method="POST", headers={"Content-Type": "application/json", "User-Agent": USER_AGENT}
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                response.read()
                return
        except urllib.error.HTTPError as error:
            status = error.code
            detail = error.read(2000).decode("utf-8", errors="replace")
            if status == 429 and attempt < attempts:
                try:
                    wait = float(json.loads(detail).get("retry_after", 5))
                except Exception:
                    wait = 5.0
                time.sleep(min(wait + 0.5, 60))
                continue
            if status >= 500 and attempt < attempts:
                time.sleep(5 * attempt)
                continue
            raise RuntimeError(f"Discord answered {status}") from None
        except urllib.error.URLError as error:
            if attempt < attempts:
                time.sleep(5 * attempt)
                continue
            raise RuntimeError(f"Could not reach Discord: {error.reason}") from None


# --- The mailbox ------------------------------------------------------------------------------------------------


def quoted(folder: str) -> str:
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


def connect(cfg: Settings) -> imaplib.IMAP4_SSL:
    imap = imaplib.IMAP4_SSL(cfg.imap_host, cfg.imap_port, timeout=60)
    imap.login(cfg.imap_user, cfg.imap_password)
    return imap


def can_keep_keyword(imap: imaplib.IMAP4_SSL, keyword: str) -> bool:
    """Whether the folder lets this login save our keyword on a message."""
    _, data = imap.response("PERMANENTFLAGS")
    text = b" ".join(d for d in (data or []) if d).decode("ascii", errors="replace").lower()
    flags = text.replace("(", " ").replace(")", " ").split()
    return "\\*" in flags or keyword.lower() in flags


# Messages posted in this run whose keyword could not be saved, so they are not posted twice.
_posted_without_keyword: set[tuple[str, bytes]] = set()


def run_once(cfg: Settings) -> int:
    """Post whatever is new. Returns how many messages were posted."""
    posted = 0
    imap = connect(cfg)
    try:
        status, _ = imap.select(quoted(cfg.folder))
        if status != "OK":
            raise RuntimeError(f"Could not open the folder {cfg.folder!r}")
        if not can_keep_keyword(imap, cfg.keyword):
            # Without the keyword every message would be posted again each minute, so post nothing.
            raise RuntimeError(f"The folder {cfg.folder!r} does not let this login save keywords on messages")
        _, validity_data = imap.response("UIDVALIDITY")
        validity = (validity_data[0] or b"").decode() if validity_data else ""

        status, found = imap.uid("SEARCH", None, "UNKEYWORD", cfg.keyword)
        if status != "OK":
            raise RuntimeError("The mailbox search failed")
        uids = [u for u in (found[0] or b"").split() if (validity, u) not in _posted_without_keyword]

        for uid in uids[: cfg.max_per_cycle]:
            status, fetched = imap.uid("FETCH", uid, "(BODY.PEEK[])")
            raw = next((part[1] for part in fetched or [] if isinstance(part, tuple)), None)
            if status != "OK" or raw is None:
                log.warning("Could not fetch message %s; it will be tried again", uid.decode())
                continue
            msg = email.message_from_bytes(raw, policy=email.policy.default)
            post_to_discord(cfg.webhook, build_post(msg))
            posted += 1
            status, _ = imap.uid("STORE", uid, "+FLAGS.SILENT", f"({cfg.keyword})")
            if status != "OK":
                _posted_without_keyword.add((validity, uid))
                log.error("Posted message %s but could not save the keyword on it", uid.decode())
            time.sleep(1)  # Stay well inside Discord's rate limit.

        if len(uids) > cfg.max_per_cycle:
            log.info("%d more messages are waiting for the next round", len(uids) - cfg.max_per_cycle)
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    return posted


def list_folders(cfg: Settings) -> None:
    imap = connect(cfg)
    try:
        _, folders = imap.list()
        for line in folders or []:
            if line:
                print(line.decode("utf-8", errors="replace"))
    finally:
        imap.logout()


# --- Entry point ------------------------------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--list-folders", action="store_true", help="print the folders this login can see, then stop")
    parser.add_argument("--once", action="store_true", help="post what is new, then stop")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)

    if args.list_folders:
        list_folders(Settings(need_webhook=False))
        return

    cfg = Settings()
    log.info("Watching %r on %s as %s, every %d seconds", cfg.folder, cfg.imap_host, cfg.imap_user, cfg.poll_seconds)
    failures = 0
    while True:
        try:
            count = run_once(cfg)
            if count:
                log.info("Posted %d message%s", count, "" if count == 1 else "s")
            cfg.heartbeat.touch()
            failures = 0
        except Exception as error:  # Keep going: the mail server or Discord may simply be away for a while.
            failures += 1
            log.error("Round failed (%d in a row): %s", failures, error)
        if args.once:
            sys.exit(1 if failures else 0)
        time.sleep(min(cfg.poll_seconds * max(1, failures), 900))


if __name__ == "__main__":
    main()
