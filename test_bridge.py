"""Tests for the part that turns a message into a Discord post. Run with: python -m unittest"""

import email
import email.policy
import json
import unittest
from email.message import EmailMessage

import bridge


def parse(raw: str):
    return email.message_from_bytes(raw.replace("\n", "\r\n").encode("utf-8"), policy=email.policy.default)


class BuildPost(unittest.TestCase):
    def test_plain_message(self):
        msg = EmailMessage()
        msg["From"] = "Pat Example <pat@example.org>"
        msg["Subject"] = "Repeater on my barn?"
        msg["Date"] = "Tue, 08 Dec 2026 14:03:00 -0600"
        msg.set_content("Hello,\n\nCould I host one?\n\n\n\nPat\n")
        post = bridge.build_post(parse(msg.as_string()))
        embed = post["embeds"][0]
        self.assertEqual(embed["author"]["name"], "Pat Example <pat@example.org>")
        self.assertEqual(embed["title"], "Repeater on my barn?")
        self.assertEqual(embed["description"], "Hello,\n\nCould I host one?\n\nPat")
        self.assertEqual(embed["timestamp"], "2026-12-08T14:03:00-06:00")
        self.assertNotIn("fields", embed)

    def test_nothing_can_ping(self):
        msg = EmailMessage()
        msg["From"] = "x@example.org"
        msg.set_content("@everyone look <@123>")
        post = bridge.build_post(msg)
        self.assertEqual(post["allowed_mentions"], {"parse": []})
        self.assertNotIn("content", post)

    def test_masked_links_and_code_are_escaped(self):
        msg = EmailMessage()
        msg["From"] = "x@example.org"
        msg["Subject"] = "[urgent](https://bad.example)"
        msg.set_content("Click [your bank](https://bad.example) ```now```")
        embed = bridge.build_post(msg)["embeds"][0]
        self.assertNotIn("[your bank](", embed["description"])
        self.assertIn("\\[your bank\\](https://bad.example)", embed["description"])
        self.assertNotIn("```", embed["description"])
        self.assertTrue(embed["title"].startswith("\\[urgent\\]"))

    def test_html_only_message(self):
        msg = EmailMessage()
        msg["From"] = "x@example.org"
        msg.set_content(
            "<html><head><style>p{color:red}</style></head><body><p>First &amp; second</p>"
            "<script>alert(1)</script><div>Third</div></body></html>",
            subtype="html",
        )
        text = bridge.build_post(parse(msg.as_string()))["embeds"][0]["description"]
        self.assertEqual(text, "First & second\n\nThird")

    def test_long_message_is_cut_within_discord_limits(self):
        msg = EmailMessage()
        msg["From"] = "x@example.org"
        msg["Subject"] = "s" * 600
        msg.set_content("word " * 5000)
        post = bridge.build_post(msg)
        embed = post["embeds"][0]
        self.assertLessEqual(len(embed["title"]), 256)
        self.assertLessEqual(len(embed["description"]), 4096)
        self.assertIn("the full message is in the mailbox", embed["description"])
        self.assertLess(len(json.dumps(post)), 6000)

    def test_attachments_are_named_not_copied(self):
        msg = EmailMessage()
        msg["From"] = "x@example.org"
        msg.set_content("See attached")
        msg.add_attachment(b"%PDF-1.4", maintype="application", subtype="pdf", filename="site plan.pdf")
        embed = bridge.build_post(parse(msg.as_string()))["embeds"][0]
        self.assertEqual(embed["description"], "See attached")
        self.assertEqual(embed["fields"][0]["name"], "Attachments (1, not copied here)")
        self.assertEqual(embed["fields"][0]["value"], "site plan.pdf")

    def test_reply_to_is_shown_when_different(self):
        msg = EmailMessage()
        msg["From"] = "Contact form <form@example.org>"
        msg["Reply-To"] = "visitor@example.net"
        msg.set_content("Hi")
        fields = bridge.build_post(msg)["embeds"][0]["fields"]
        self.assertEqual(fields[0], {"name": "Replies go to", "value": "visitor@example.net"})

    def test_failed_sender_check_adds_a_warning(self):
        raw = (
            "Authentication-Results: mx.example; dkim=none; spf=fail; dmarc=fail\n"
            "Authentication-Results: forged.example; dmarc=pass\n"
            "From: boss@example.org\nSubject: Hi\n\nSend gift cards\n"
        )
        fields = bridge.build_post(parse(raw))["embeds"][0]["fields"]
        self.assertTrue(fields[-1]["name"].endswith("Sender check failed"))
        passed = parse("Authentication-Results: mx.example; dmarc=pass\nFrom: a@example.org\n\nHi\n")
        self.assertNotIn("fields", bridge.build_post(passed)["embeds"][0])

    def test_empty_and_odd_messages_still_post(self):
        embed = bridge.build_post(parse("\n"))["embeds"][0]
        self.assertEqual(embed["author"]["name"], "Unknown sender")
        self.assertEqual(embed["title"], "(no subject)")
        self.assertEqual(embed["description"], "(no text in this message)")
        odd = parse("From: a@example.org\nContent-Type: text/plain; charset=no-such-charset\n\nstill readable\n")
        self.assertEqual(bridge.build_post(odd)["embeds"][0]["description"], "still readable")


class FakeMailbox:
    """Just enough of imaplib's interface for run_once."""

    def __init__(self, messages: dict[bytes, bytes], permanent_flags: bytes = b"(\\Seen \\*)"):
        self.messages = messages
        self.permanent_flags = permanent_flags
        self.keyworded: set[bytes] = set()
        self.commands: list[tuple] = []

    def select(self, folder):
        self.commands.append(("SELECT", folder))
        return "OK", [b"2"]

    def response(self, code):
        return code, [self.permanent_flags if code == "PERMANENTFLAGS" else b"7"]

    def uid(self, command, *args):
        self.commands.append((command, *args))
        if command == "SEARCH":
            return "OK", [b" ".join(u for u in sorted(self.messages) if u not in self.keyworded)]
        if command == "FETCH":
            return "OK", [(b"1 (UID 1 BODY[] {5}", self.messages[args[0]]), b")"]
        if command == "STORE":
            self.keyworded.add(args[0])
            return "OK", [None]
        raise AssertionError(command)

    def logout(self):
        pass


class RunOnce(unittest.TestCase):
    def setUp(self):
        self.cfg = bridge.Settings.__new__(bridge.Settings)
        self.cfg.folder, self.cfg.keyword, self.cfg.max_per_cycle, self.cfg.webhook = "INBOX", "$DiscordPosted", 10, "w"
        self.posts: list[dict] = []
        self.saved = (bridge.connect, bridge.post_to_discord, bridge.time.sleep)
        bridge.post_to_discord = lambda webhook, payload: self.posts.append(payload)
        bridge.time.sleep = lambda seconds: None

    def tearDown(self):
        bridge.connect, bridge.post_to_discord, bridge.time.sleep = self.saved

    def test_each_message_is_posted_once_and_left_unread(self):
        box = FakeMailbox({b"1": b"From: a@example.org\r\nSubject: One\r\n\r\nHi\r\n", b"2": b"Subject: Two\r\n\r\nYo\r\n"})
        bridge.connect = lambda cfg: box
        self.assertEqual(bridge.run_once(self.cfg), 2)
        self.assertEqual([p["embeds"][0]["title"] for p in self.posts], ["One", "Two"])
        self.assertEqual(box.keyworded, {b"1", b"2"})
        fetches = [c for c in box.commands if c[0] == "FETCH"]
        self.assertTrue(all(c[2] == "(BODY.PEEK[])" for c in fetches))  # PEEK leaves the message unread.
        self.assertEqual(bridge.run_once(self.cfg), 0)
        self.assertEqual(len(self.posts), 2)

    def test_nothing_is_posted_if_the_keyword_cannot_be_saved(self):
        box = FakeMailbox({b"1": b"Subject: One\r\n\r\nHi\r\n"}, permanent_flags=b"(\\Seen \\Deleted)")
        bridge.connect = lambda cfg: box
        with self.assertRaises(RuntimeError):
            bridge.run_once(self.cfg)
        self.assertEqual(self.posts, [])

    def test_a_failed_post_is_tried_again_next_round(self):
        box = FakeMailbox({b"1": b"Subject: One\r\n\r\nHi\r\n"})
        bridge.connect = lambda cfg: box

        def refuse(webhook, payload):
            raise RuntimeError("Discord answered 500")

        bridge.post_to_discord = refuse
        with self.assertRaises(RuntimeError):
            bridge.run_once(self.cfg)
        self.assertEqual(box.keyworded, set())


class Helpers(unittest.TestCase):
    def test_folder_names_are_quoted(self):
        self.assertEqual(bridge.quoted('Shared Folders/hello "x"'), '"Shared Folders/hello \\"x\\""')


if __name__ == "__main__":
    unittest.main()
