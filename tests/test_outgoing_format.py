"""Offline tests for how outgoing mail is built. Synthetic data only, no network."""
import asyncio
import contextlib
import email
import email.policy
import importlib.util
import json
import re
import tempfile
import time
import unittest
from datetime import timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


MODULE_PATH = Path(__file__).resolve().parents[1] / "simple_email_mcp.py"
CODE = "synthetic-code"
FIXED_ZONE = timezone(timedelta(hours=-7))  # any fixed zone, so results do not depend on the computer
try:
    ZoneInfo("Asia/Tokyo")
    HAS_TZ_DATA = True
except ZoneInfoNotFoundError:
    HAS_TZ_DATA = False
# An account with none of the optional settings.
CONFIG = {
    "send_code": CODE,
    "accounts": [
        {
            "name": "shop",
            "address": "me@example.org",
            "password": "not-a-real-password",
            "imap_host": "imap.example.org",
            "smtp_host": "smtp.example.org",
            "display_name": "José Núñez, Example Store",
        }
    ],
}
ICS = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nMETHOD:REQUEST\r\nEND:VCALENDAR\r\n"


def make_original(body="Original body", sender="Max Muster <max@example.com>", date="Thu, 10 Dec 2026 09:03:59 -0800", **headers):
    msg = email.message.EmailMessage(policy=email.policy.SMTP)
    msg["From"] = sender
    msg["To"] = "Me <me@example.org>, Ana Prueba <ana@example.com>"
    msg["Cc"] = "Bob Test <bob@example.com>"
    msg["Subject"] = "Synthetic subject"
    if date is not None:
        msg["Date"] = date
    msg["Message-ID"] = "<orig-1@example.com>"
    for name, value in headers.items():
        msg[name] = value
    msg.set_content(body)
    return msg.as_bytes()


class OutgoingTestCase(unittest.TestCase):
    """Loads the module with a synthetic config that has a send code, and blocks every network path."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmpdir = Path(tmp.name)
        self.config = self.tmpdir / "accounts.json"
        self.configure()
        self.start(mock.patch.dict("os.environ", {"ACCOUNTS_FILE": str(self.config)}))

        spec = importlib.util.spec_from_file_location("simple_email_mcp_outgoing", MODULE_PATH)
        self.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mod)

        self.real_account_timezone = self.mod._account_timezone
        self.zone = self.start(mock.patch.object(self.mod, "_account_timezone", return_value=FIXED_ZONE))
        blocked = AssertionError("network access in a test")
        self.start(mock.patch.object(self.mod.smtplib, "SMTP", side_effect=blocked))
        self.start(mock.patch.object(self.mod.smtplib, "SMTP_SSL", side_effect=blocked))
        self.start(mock.patch.object(self.mod.imaplib, "IMAP4_SSL", side_effect=blocked))
        self.smtp = self.start(mock.patch.object(self.mod, "_smtp_send"))
        self.sent = self.start(mock.patch.object(self.mod, "_save_to_sent", return_value=None))
        self.original = make_original()
        self.imap_opened = 0

        test = self

        class FakeConn:
            def uid(self, command, uid, query):
                return "OK", [(b"1 (RFC822 {0})", test.original)]

        @contextlib.contextmanager
        def fake_imap_session(acct, folder=None, readonly=True):
            test.imap_opened += 1
            yield FakeConn()

        self.start(mock.patch.object(self.mod, "_imap_session", fake_imap_session))

    def start(self, patcher):
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def configure(self, **settings):
        """Write the account config, with optional account settings added. The module rereads it on every call."""
        account = {**CONFIG["accounts"][0], **settings}
        self.config.write_text(json.dumps({**CONFIG, "accounts": [account]}), encoding="utf-8")

    def call(self, action, **params):
        return asyncio.run(self.mod.email_dispatcher(action, params))

    def deliver(self, action, **params):
        """Run an action with the right code and return the message handed to SMTP."""
        result = self.call(action, confirmation_code=CODE, **params)
        self.assertIn('"status": "sent"', result)
        self.smtp.assert_called_once()
        return self.parse(self.smtp.call_args.args[3])

    @staticmethod
    def parse(mime_str):
        return email.message_from_string(mime_str, policy=email.policy.default)

    @staticmethod
    def part(msg, content_type):
        return next(p for p in msg.walk() if p.get_content_type() == content_type).get_content()

    def plain(self, msg):
        return self.part(msg, "text/plain").replace("\r\n", "\n").rstrip("\n")

    def html(self, msg):
        return self.part(msg, "text/html").replace("\r\n", "\n")


class QuoteLineTests(OutgoingTestCase):
    PACIFIC = "Thu, 10 Dec 2026 09:03:59 -0800"
    UTC = "Thu, 10 Dec 2026 17:03:59 +0000"
    NEUTRAL = "Max Muster <max@example.com>, 2026-12-10 10:03:"

    def line(self, template=None, sender="Max Muster <max@example.com>", date=PACIFIC):
        orig = email.message.Message()
        orig["From"] = sender
        if date is not None:
            orig["Date"] = date
        return self.mod._quote_line(template, self.mod._original_fields(orig, {}))

    def test_neutral_line(self):
        for date in (self.PACIFIC, self.UTC):
            self.assertEqual(self.line(date=date), self.NEUTRAL)
        for template in (None, "", "  \n "):
            self.assertEqual(self.line(template), self.NEUTRAL)

    def test_local_date_can_fall_on_the_previous_day(self):
        self.assertEqual(self.line("{date} {time}", date="Fri, 01 Jan 2027 03:30:00 +0000"), "2026-12-31 20:30")

    def test_date_without_zone_counts_as_utc(self):
        self.assertEqual(self.line("{time}", date="Thu, 10 Dec 2026 17:03:59 -0000"), "10:03")

    def test_unreadable_date(self):
        for date in (None, "", "yesterday", "Thu, 99 Foo 2026 99:99:99"):
            self.assertEqual(self.line(date=date), "Max Muster <max@example.com>:")
            self.assertEqual(self.line("El {date}, {name} escribió:", date=date), "Max Muster <max@example.com>:")
            self.assertEqual(self.line("{name} escribió:", date=date), "Max Muster escribió:")

    def test_sender_without_name_shows_only_the_address(self):
        for sender in ("x@example.com", "<x@example.com>", "x@example.com <x@example.com>", '"x@example.com" <x@example.com>'):
            self.assertEqual(self.line(sender=sender), "x@example.com, 2026-12-10 10:03:")
            self.assertEqual(self.line("{name} wrote:", sender=sender), "x@example.com wrote:")

    def test_sender_name_forms(self):
        for sender, expected in (
            ('"Doe, Jane" <x@example.com>', "Doe, Jane"),
            ("Doe, Jane <x@example.com>", "Doe, Jane"),
            ("x@example.com (Jane Doe)", "Jane Doe"),
            ('"=?utf-8?b?TXVzdGVyLCBKw7ZyZw==?=" <x@example.com>', "Muster, Jörg"),
            ("=?utf-8?q?Jos=C3=A9?=\r\n =?utf-8?q?_P=C3=A9rez?= <x@example.com>", "José Pérez"),
        ):
            self.assertEqual(self.mod._split_sender(sender), (expected, "x@example.com"))

    def test_any_language_and_script(self):
        for given, expected in (
            ("El jue, 10 dic 2026 a las {time}, {name} (<{email}>) escribió:", "El jue, 10 dic 2026 a las 10:03, Max Muster (<max@example.com>) escribió:"),
            ("{date} {time}、{name} <{email}> のメール:", "2026-12-10 10:03、Max Muster <max@example.com> のメール:"),
            ("{date} в {time}, {name} пишет:", "2026-12-10 в 10:03, Max Muster пишет:"),
        ):
            self.smtp.reset_mock()
            msg = self.deliver("reply", uid="1", body="OK", quote_line=given)
            self.assertIn(f"\n{expected}\n> Original body", self.plain(msg))
            self.assertIn(f'<p dir="auto">{expected.replace("<", "&lt;").replace(">", "&gt;")}</p>', self.html(msg))

    def test_right_to_left(self):
        for body, given, expected in (
            ("תודה רבה", "בתאריך {date} בשעה {time}, {name} כתב:", "בתאריך 2026-12-10 בשעה 10:03, Max Muster כתב:"),
            ("شكرا", "في {date} الساعة {time} كتب {name}:", "في 2026-12-10 الساعة 10:03 كتب Max Muster:"),
        ):
            self.smtp.reset_mock()
            self.original = make_original(body=body)
            msg = self.deliver("reply_all", uid="1", body=body, quote_line=given)
            self.assertEqual(self.plain(msg), f"{body}\n\n{expected}\n> {body}")
            self.assertEqual(self.html(msg).count(f'<p dir="auto">{body}</p>'), 2)
            self.assertIn(f'<p dir="auto">{expected}</p>', self.html(msg))

    def test_stray_braces_and_unknown_placeholders(self):
        for given, expected in (
            ("{", "{"), ("}{", "}{"), ("{}", "{}"), ("{0} {name", "{0} {name"), ("{unknown} {Name}", "{unknown} {Name}"),
            ("{{name}}", "{Max Muster}"), ("{name!r} {name.x} {name:>9}", "{name!r} {name.x} {name:>9}"), ("%s %(name)s \\1 \\g<0>", "%s %(name)s \\1 \\g<0>"),
        ):
            self.smtp.reset_mock()
            self.assertIn(f"\n{expected}\n> ", self.plain(self.deliver("reply", uid="1", body="OK", quote_line=given)))
            self.smtp.reset_mock()
            self.assertIn(expected, self.plain(self.deliver("forward", uid="1", to="d@example.com", forward_header=given)))

    def test_values_that_are_not_text_do_not_stop_a_send(self):
        for value in (5, True, ["x"], {"a": 1}, None):
            self.smtp.reset_mock()
            self.deliver("reply", uid="1", body="OK", quote_line=value)
            self.smtp.reset_mock()
            self.deliver("forward", uid="1", to="d@example.com", forward_header=value)

    def test_placeholders_inside_a_sender_name_are_not_replaced(self):
        self.assertEqual(self.line("{name}:", sender='"{email} {date}" <x@example.com>'), "{email} {date}:")

    def test_line_breaks_become_spaces(self):
        msg = self.deliver("reply", uid="1", body="OK", quote_line="One\r\ntwo\n\n three: four")
        self.assertIn("\nOne two three: four\n> ", self.plain(msg))

    def test_action_help(self):
        for action in ("reply", "reply_all"):
            schema = json.loads(asyncio.run(self.mod.email_dispatcher(action)))
            self.assertIn("in the language of your mail", schema["params"]["quote_line"])
        self.assertIn("forward_header", json.loads(asyncio.run(self.mod.email_dispatcher("forward")))["params"])


class StructureTests(OutgoingTestCase):
    def shape(self, msg):
        if msg.is_multipart():
            return [msg.get_content_type(), [self.shape(p) for p in msg.iter_parts()]]
        return msg.get_content_type()

    ALTERNATIVE = ["multipart/alternative", ["text/plain", "text/html"]]

    def test_without_attachments(self):
        for action, params in (
            ("send", {"to": "d@example.com", "subject": "s", "body": "Hola"}),
            ("reply", {"uid": "1", "body": "Hola"}),
            ("reply_all", {"uid": "1", "body": "Hola"}),
            ("forward", {"uid": "1", "to": "d@example.com"}),
        ):
            self.smtp.reset_mock()
            msg = self.deliver(action, **params)
            self.assertEqual(self.shape(msg), self.ALTERNATIVE, action)
            for part in msg.iter_parts():
                self.assertEqual(part.get_content_charset(), "utf-8")

    def test_with_file_attachment(self):
        path = self.tmpdir / "nota.pdf"
        path.write_bytes(b"synthetic pdf")
        msg = self.deliver("send", to="d@example.com", subject="s", body="Hola", attachments=str(path))
        self.assertEqual(self.shape(msg), ["multipart/mixed", [self.ALTERNATIVE, "application/pdf"]])
        attachment = list(msg.iter_attachments())[0]
        self.assertEqual((attachment.get_filename(), attachment.get_content()), ("nota.pdf", b"synthetic pdf"))

    def test_with_inline_attachment(self):
        inline = json.dumps([{"filename": "a.bin", "content_base64": "aGVsbG8=", "content_type": "application/octet-stream"}])
        msg = self.deliver("send", to="d@example.com", subject="s", body="Hola", attachments_inline=inline)
        self.assertEqual(self.shape(msg), ["multipart/mixed", [self.ALTERNATIVE, "application/octet-stream"]])

    def test_forward_keeps_the_original_attachment(self):
        original = email.message_from_bytes(make_original(), policy=email.policy.SMTP)
        original.add_attachment(b"synthetic pdf", maintype="application", subtype="pdf", filename="plan.pdf")
        self.original = original.as_bytes()
        msg = self.deliver("forward", uid="1", to="d@example.com")
        self.assertEqual(self.shape(msg), ["multipart/mixed", [self.ALTERNATIVE, "application/pdf"]])

    def test_calendar_invite_keeps_the_invite_last(self):
        msg = self.deliver("send", to="d@example.com", subject="s", body="Hola", calendar_ics=ICS)
        self.assertEqual(self.shape(msg), ["multipart/alternative", ["text/plain", "text/html", "text/calendar"]])
        self.assertEqual(list(msg.iter_parts())[2].get_param("method"), "REQUEST")

    def test_sent_copy_is_the_same_message(self):
        self.deliver("reply", uid="1", body="Hola")
        self.sent.assert_called_once()
        self.assertEqual(self.sent.call_args.args[1], self.smtp.call_args.args[3])

    def test_send_keeps_the_plain_text(self):
        body = "Hola Ana:\n\nAquí va la cotización.\nSaludos"
        msg = self.deliver("send", to="d@example.com", subject="s", body=body)
        self.assertEqual(self.plain(msg), body)

    def test_body_html_is_passed_through(self):
        own = "<p style='color:red'>Hola <b>Ana</b></p>"
        msg = self.deliver("send", to="d@example.com", subject="s", body="Hola Ana", body_html=own)
        self.assertEqual(self.shape(msg), self.ALTERNATIVE)
        self.assertEqual(self.html(msg).rstrip("\n"), own)
        self.assertEqual(self.plain(msg), "Hola Ana")

    def test_body_html_comes_first_in_reply_and_forward(self):
        own = "<p>Gracias por <b>todo</b></p>"
        for action, params in (("reply", {"body": "Gracias por todo"}), ("forward", {"to": "d@example.com"})):
            self.smtp.reset_mock()
            html = self.html(self.deliver(action, uid="1", body_html=own, **params))
            self.assertTrue(html.startswith(own), action)
            self.assertIn("<blockquote", html)
            self.assertIn("Max Muster &lt;max@example.com&gt;, 2026-12-10" if action == "reply" else "From: Max Muster", html)

    def test_quote_goes_inside_a_whole_html_document(self):
        for start, end in (
            ("<html><body>Hi", "</body></html>"),
            ("<!DOCTYPE html>\n<HTML>\n<BODY>\n<p>Hi</p>\n", "</BODY >\n</HTML>\n"),
            ("<html><p>Hi</p>", "</html>"),
            ("<html><body><p>The tag &lt;/body&gt; and <!-- </body> --> Hi</p>", "</body></html>"),
            ("<html><body>Hi", ""),
        ):
            for action, params in (("reply", {"body": "Hi"}), ("reply_all", {"body": "Hi"}), ("forward", {"to": "d@example.com"})):
                self.smtp.reset_mock()
                html = self.html(self.deliver(action, uid="1", body_html=start + end, **params))
                self.assertTrue(html.startswith(f"{start}<br><br><p"), html)
                self.assertTrue(html.rstrip("\n").endswith(f"</blockquote>{end}".rstrip("\n")), html)


class SettingsTests(OutgoingTestCase):
    def setUp(self):
        super().setUp()
        self.zone.side_effect = self.real_account_timezone

    def reply_text(self, **params):
        self.smtp.reset_mock()
        return self.plain(self.deliver("reply", uid="1", body="OK", **params))

    def warnings(self):
        result = self.mod._validate_config()
        self.assertTrue(result["ok"], result["errors"])
        return result["warnings"]

    def test_config_without_the_new_settings(self):
        self.assertIn("\nMax Muster <max@example.com>, 2026-12-1", self.reply_text())
        self.assertIn("text/html", self.smtp.call_args.args[3])
        self.assertEqual(self.warnings(), [])
        account = self.mod._accounts["shop"]
        self.assertEqual((account["timezone"], account["quote_line"], account["generate_html"]), ("", "", True))

    def test_quote_line_setting(self):
        self.configure(quote_line="{name} ({email})\nschrieb:")
        self.assertIn("\nMax Muster (max@example.com) schrieb:\n> ", self.reply_text())
        self.assertIn("\nMax Muster escribió:\n> ", self.reply_text(quote_line="{name} escribió:"))
        self.configure(quote_line=5)
        self.assertIn("\n5\n> ", self.reply_text())

    @unittest.skipUnless(HAS_TZ_DATA, "no time zone data on this computer")
    def test_timezone_setting(self):
        self.configure(timezone="Asia/Tokyo")
        self.assertIn(", 2026-12-11 02:03:", self.reply_text())
        self.configure(timezone="America/New_York")
        self.assertIn(", 2026-12-10 12:03:", self.reply_text())
        self.assertEqual(self.warnings(), [])

    def test_bad_timezone_name_uses_local_time_and_still_sends(self):
        local = parsedate_to_datetime("Thu, 10 Dec 2026 09:03:59 -0800").astimezone().strftime("%Y-%m-%d %H:%M")
        for name in ("Mars/Olympus", "America", "../../etc/passwd", "UTC+25", 5):
            self.configure(timezone=name)
            self.assertIn(f", {local}:", self.reply_text())
            self.assertIn("is unknown or time zone data is missing", self.warnings()[0])

    def test_missing_time_zone_data_uses_local_time_and_still_sends(self):
        local = parsedate_to_datetime("Thu, 10 Dec 2026 09:03:59 -0800").astimezone().strftime("%Y-%m-%d %H:%M")
        self.configure(timezone="Asia/Tokyo")
        with mock.patch.object(self.mod, "ZoneInfo", side_effect=ZoneInfoNotFoundError("no data")):
            self.assertIn(f", {local}:", self.reply_text())

    @unittest.skipUnless(hasattr(time, "tzset"), "the local time zone cannot be set on this system")
    def test_default_is_the_local_time_of_the_computer(self):
        self.addCleanup(time.tzset)
        for zone, expected in (("XST5", ", 2026-12-10 12:03:"), ("XST-9", ", 2026-12-11 02:03:")):
            with mock.patch.dict("os.environ", {"TZ": zone}):
                time.tzset()
                self.assertIn(expected, self.reply_text())

    def test_plain_text_only(self):
        pdf = self.tmpdir / "a.pdf"
        pdf.write_bytes(b"synthetic pdf")
        for off in (False, "false", 0):
            self.configure(generate_html=off)
            for action, params, expected in (
                ("send", {"to": "d@example.com", "subject": "s", "body": "Hola"}, ["text/plain"]),
                ("reply", {"uid": "1", "body": "Hola"}, ["text/plain"]),
                ("reply_all", {"uid": "1", "body": "Hola"}, ["text/plain"]),
                ("forward", {"uid": "1", "to": "d@example.com"}, ["text/plain"]),
                ("send", {"to": "d@example.com", "subject": "s", "body": "Hola", "attachments": str(pdf)}, ["multipart/mixed", "text/plain", "application/pdf"]),
                ("send", {"to": "d@example.com", "subject": "s", "body": "Hola", "calendar_ics": ICS}, ["multipart/alternative", "text/plain", "text/calendar"]),
                ("send", {"to": "d@example.com", "subject": "s", "body": "Hola", "body_html": "<p>x</p>"}, ["multipart/alternative", "text/plain", "text/html"]),
                ("reply", {"uid": "1", "body": "Hola", "body_html": "<p>x</p>"}, ["multipart/alternative", "text/plain", "text/html"]),
            ):
                self.smtp.reset_mock()
                msg = self.deliver(action, **params)
                self.assertEqual([p.get_content_type() for p in msg.walk()], expected, (off, action))
        self.assertEqual(self.warnings(), [])

    def test_html_can_be_switched_on_explicitly(self):
        for on in (True, "true", None, ""):
            self.configure(generate_html=on)
            self.reply_text()
            self.assertIn("text/html", self.smtp.call_args.args[3])

    def test_config_is_read_as_utf8_on_every_system(self):
        def open_with_old_default(file, mode="r", encoding=None, **kwargs):
            return open(file, mode, encoding=encoding or "cp1252", **kwargs)

        self.start(mock.patch.object(self.mod, "open", open_with_old_default, create=True))
        account = {**CONFIG["accounts"][0], "quote_line": "{name} さん、é:"}
        for start in (b"", b"\xef\xbb\xbf"):  # without and with a byte order mark
            self.config.write_bytes(start + json.dumps({**CONFIG, "accounts": [account]}, ensure_ascii=False).encode("utf-8"))
            self.assertIn("\nMax Muster さん、é:\n> ", self.reply_text())
            self.assertEqual(self.warnings(), [])

    def test_config_that_is_not_utf8_is_reported(self):
        self.config.write_bytes(json.dumps({**CONFIG, "note": "é"}, ensure_ascii=False).encode("cp1252"))
        self.mod._load_accounts()
        self.assertEqual(self.mod._accounts, {})
        result = self.mod._validate_config()
        self.assertFalse(result["ok"])
        self.assertIn("UTF-8", result["errors"][0])
        self.assertIn("No email accounts configured", self.call("read", uid="1"))

    def test_environment_variables(self):
        env = {
            "ACCOUNTS_FILE": str(self.tmpdir / "missing.json"), "EMAIL_ADDRESS": "me@example.org", "EMAIL_PASSWORD": "not-a-real-password",
            "EMAIL_TIMEZONE": "Asia/Tokyo", "EMAIL_QUOTE_LINE": "{name}:", "EMAIL_GENERATE_HTML": "false",
        }
        with mock.patch.dict("os.environ", env):
            self.mod._load_accounts()
            account = self.mod._accounts["default"]
            self.assertTrue(self.mod._validate_config()["ok"])
        self.assertEqual((account["timezone"], account["quote_line"], account["generate_html"]), ("Asia/Tokyo", "{name}:", False))


class HtmlTests(OutgoingTestCase):
    ATTACK = "<script>alert('x')</script> & <img src=x onerror=y>"

    def test_body_and_quote_are_escaped(self):
        self.original = make_original(body=self.ATTACK, sender='"<script>evil</script>" <max@example.com>')
        quote, header = {"quote_line": "<script> {name}"}, {"to": "d@example.com", "forward_header": "<script> {from_name}"}
        for action, extra in (("reply", {}), ("reply", quote), ("reply_all", quote), ("forward", {"to": "d@example.com"}), ("forward", header)):
            self.smtp.reset_mock()
            html = self.html(self.deliver(action, uid="1", body=self.ATTACK, **extra))
            self.assertNotIn("<script", html)
            self.assertNotIn("<img", html)
            self.assertEqual(html.count("&lt;script&gt;alert(&#x27;x&#x27;)&lt;/script&gt; &amp; &lt;img"), 2)

    def test_original_html_is_never_copied(self):
        original = email.message.EmailMessage(policy=email.policy.SMTP)
        original["From"] = "max@example.com"
        original["Message-ID"] = "<orig-2@example.com>"
        original.set_content('<p onclick="bad()">Hola <img src="https://tracker.example.com/p.gif"><b>Ana</b></p><script>bad()</script>', subtype="html")
        self.original = original.as_bytes()
        html = self.html(self.deliver("reply", uid="1", body="Gracias"))
        for banned in ("<script", "<img", "onclick", "tracker.example.com", "<b>", "bad()"):
            self.assertNotIn(banned, html)
        self.assertIn("Hola Ana", html)

    def test_paragraphs_and_line_breaks(self):
        self.assertEqual(
            self.mod._text_to_html("Hola Ana:\n\nUno\r\ndos\n\n\nTres"),
            '<p dir="auto">Hola Ana:</p>\n<p dir="auto">Uno<br>\ndos</p>\n<p dir="auto">Tres</p>',
        )
        self.assertEqual(self.mod._text_to_html("- a\n   b"), '<p dir="auto">- a<br>\n&nbsp;&nbsp; b</p>')

    def test_links(self):
        def links(line):
            return self.mod._line_to_html(line)

        self.assertEqual(
            links("Mira (https://example.com/a?b=1&c=2)."),
            'Mira (<a href="https://example.com/a?b=1&amp;c=2">https://example.com/a?b=1&amp;c=2</a>).',
        )
        self.assertEqual(links("https://example.com/x_(y), http://b.example.com!"),
                         '<a href="https://example.com/x_(y)">https://example.com/x_(y)</a>, <a href="http://b.example.com">http://b.example.com</a>!')
        for text in ("javascript:alert(1)", "ftp://example.com", "https://", "www.example.com"):
            self.assertNotIn("<a", links(text))
        self.assertNotIn('onclick="', links('https://example.com/"onclick="x'))

    def test_long_hostile_link_is_handled_quickly(self):
        self.assertIn('href="https://example.com"', self.mod._line_to_html("https://example.com" + ")" * 200000))

    def test_quote_has_a_thin_grey_border_and_no_other_styling(self):
        html = self.html(self.deliver("reply", uid="1", body="Gracias"))
        self.assertIn("border-left:1px solid #ccc", html)
        for banned in ("font", "color:", "background", "<img", "class="):
            self.assertNotIn(banned, html)

    def test_older_quotes_are_nested(self):
        self.assertEqual(self.mod._quoted_text_to_html("Uno\n> Dos\n>> Tres").count("<blockquote"), 2)
        deep = self.mod._quoted_text_to_html(">" * 5000 + " x")
        self.assertEqual(deep.count("<blockquote"), self.mod._MAX_QUOTE_DEPTH)


class ReplyTests(OutgoingTestCase):
    def test_reply_text(self):
        self.original = make_original(body="Hallo,\n\npasst das?\n")
        msg = self.deliver("reply", uid="1", body="Ja, das passt.\n\nViele Grüße")
        self.assertEqual(
            self.plain(msg),
            "Ja, das passt.\n\nViele Grüße\n\n"
            "Max Muster <max@example.com>, 2026-12-10 10:03:\n"
            "> Hallo,\n> \n> passt das?",
        )

    def test_reply_headers_unchanged(self):
        msg = self.deliver("reply", uid="1", body="Gracias")
        self.assertEqual(msg["To"], "max@example.com")
        self.assertIsNone(msg["Cc"])
        self.assertEqual(msg["Subject"], "Re: Synthetic subject")
        self.assertEqual(msg["In-Reply-To"], "<orig-1@example.com>")
        self.assertEqual(msg["References"], "<orig-1@example.com>")
        self.assertTrue(msg["Message-ID"].endswith("@example.org>"))
        self.assertEqual(
            sorted(msg.keys()),
            sorted(["Content-Type", "MIME-Version", "From", "To", "Subject", "Date", "Message-ID", "In-Reply-To", "References"]),
        )
        self.assertEqual(self.smtp.call_args.args[1:3], ("me@example.org", ["max@example.com"]))

    def test_reply_all_headers_unchanged(self):
        msg = self.deliver("reply_all", uid="1", body="Gracias")
        self.assertEqual(msg["To"], "max@example.com")
        self.assertEqual(msg["Cc"], "ana@example.com, bob@example.com")
        self.assertEqual(msg["In-Reply-To"], "<orig-1@example.com>")
        self.assertEqual(msg["References"], "<orig-1@example.com>")
        self.assertEqual(self.smtp.call_args.args[2], ["max@example.com", "ana@example.com", "bob@example.com"])

    def test_reply_to_mail_with_a_broken_date(self):
        self.original = make_original(date=None, **{"X-Test": "1"}).replace(b"X-Test: 1", b"Date: not a date")
        msg = self.deliver("reply", uid="1", body="Gracias")
        self.assertIn("\nMax Muster <max@example.com>:\n> Original body", self.plain(msg))

    def test_reply_to_mail_without_from(self):
        self.original = make_original(**{"Reply-To": "boss@example.com"}).replace(b"From: Max Muster <max@example.com>", b"X-From: none")
        msg = self.deliver("reply", uid="1", body="Gracias")
        self.assertIn("\nboss@example.com, 2026-12-10 10:03:\n> ", self.plain(msg))


class RecipientTests(OutgoingTestCase):
    """Every recipient of the original is found, or nothing is sent. An address inside a name must never get the mail."""

    NAMES = (
        "=?utf-8?q?Name=2C_other=40example=2Enet?=",
        "=?utf-8?q?other=40example=2Enet=2C_Name?=",
        "=?utf-8?b?TmFtZSwgb3RoZXJAZXhhbXBsZS5uZXQ=?=",  # the same in base64
        "=?utf-8?q?Name=2C?= =?utf-8?q?_other=40example=2Enet?=",
        "=?utf-8?q?Name_=3Cother=40example=2Enet=3E=2C?=",
        "=?utf-8?q?other=40example=2Enet=3B_Name?=",
        '"Name, other@example.net"',
        '"Name <other@example.net>"',
    )

    def envelope(self, action, *headers, **params):
        self.smtp.reset_mock()
        self.original = "\n".join([*headers, "Subject: s", "Message-ID: <orig-1@example.com>", "", "Original body"]).encode("utf-8")
        msg = self.deliver(action, uid="1", **({"to": "d@example.com"} if action == "forward" else {"body": "OK"}), **params)
        recipients = self.smtp.call_args.args[2]
        self.assertEqual([a.addr_spec for name in ("To", "Cc") if msg[name] for a in msg[name].addresses], recipients)
        return msg, recipients

    def test_reply(self):
        for name in self.NAMES:
            with self.subTest(name):
                msg, recipients = self.envelope("reply", f"From: {name} <max@example.com>")
                self.assertEqual(recipients, ["max@example.com"])
                self.assertIn(" <max@example.com>:\n> Original body", self.plain(msg))
                _, recipients = self.envelope("reply", "From: max@example.com", f"Reply-To: {name} <boss@example.com>")
                self.assertEqual(recipients, ["boss@example.com"])

    def test_reply_all(self):
        for name in self.NAMES:
            with self.subTest(name):
                _, recipients = self.envelope(
                    "reply_all", f"From: {name} <max@example.com>", f"To: {name} <ana@example.com>, {name}\n <me@example.org>",
                    f"Cc: {name} <bob@example.com>, Max <max@example.com>",
                )
                self.assertEqual(recipients, ["max@example.com", "ana@example.com", "bob@example.com"])

    def test_our_own_address_in_the_name_of_somebody_else(self):
        _, recipients = self.envelope("reply_all", "From: max@example.com", "To: =?utf-8?q?me=40example=2Eorg?= <ana@example.com>, me@example.org")
        self.assertEqual(recipients, ["max@example.com", "ana@example.com"])

    def test_forward_header(self):
        for name in self.NAMES:
            with self.subTest(name):
                msg, recipients = self.envelope("forward", f"From: {name} <max@example.com>", "To: me@example.org", forward_header="{from_email}")
                self.assertEqual(recipients, ["d@example.com"])
                self.assertEqual(self.plain(msg).splitlines()[0], "max@example.com")

    def test_names_with_a_comma_that_is_not_quoted(self):
        for name in ("Doe, Jane", "Müller, Lena", "=?utf-8?q?M=C3=BCller=2C_Lena?=", "=?utf-8?q?M=C3=BCller,_Lena?="):
            with self.subTest(name):
                _, recipients = self.envelope("reply", f"From: {name} <jane@example.com>")
                self.assertEqual(recipients, ["jane@example.com"])
                _, recipients = self.envelope("reply_all", "From: max@example.com", f"To: {name} <jane@example.com>, {name} <rick@example.com>", f"Cc: {name} <me@example.org>")
                self.assertEqual(recipients, ["max@example.com", "jane@example.com", "rick@example.com"])

    def test_address_as_its_own_name(self):
        for header in ("From: a@example.com <a@example.com>", "From: max@example.com\nReply-To: a@example.com <a@example.com>"):
            _, recipients = self.envelope("reply", header)
            self.assertEqual(recipients, ["a@example.com"])
        _, recipients = self.envelope(
            "reply_all", "From: max@example.com <max@example.com>",
            "To: a@example.com <a@example.com>, Doe, Jane <jane@example.com>,\n me@example.org <me@example.org>, b@example.com",
            'Cc: "Roe, Rick" <rick@example.com>, other@example.net <c@example.com>, d@example.com (Doe, D), Müller, Lena <lena@example.com>',
        )
        self.assertEqual(recipients, [f"{name}@example.com" for name in ("max", "a", "jane", "b", "rick", "c", "d", "lena")])

    def test_other_headers_that_can_be_read(self):
        for header, expected in (
            ("To: undisclosed-recipients:;", []), ("To: Undisclosed recipients: ;", []), ("To:", []), ("X-Test: 1", []),
            ("To: Team: a@example.com, B <b@example.com>;", ["a", "b"]), ("To: a@example.com,, b@example.com,", ["a", "b"]), ("To: a@example.com; b@example.com", ["a", "b"]),
            ("Cc: a@example.com\nCc: b@example.com", ["a", "b"]), ("To: <a@example.com> (A, B), a@EXAMPLE.COM", ["a"]), ("To: O'Neil :( <o'neil+x=y@example.com>", ["o'neil+x=y"]),
        ):
            with self.subTest(header):
                _, recipients = self.envelope("reply_all", "From: max@example.com", header)
                self.assertEqual(recipients, ["max@example.com"] + [f"{name}@example.com" for name in expected])

    def test_nothing_is_sent_when_an_address_cannot_be_read(self):
        for entry in (
            "broken@", "Jane <jane>", "Jane <>", "Jane <jane@example.com> bob@example.com", "Jane <jane@example.com> <bob@example.com>", "<a@example.com,b@example.com>",
            '"jane@example.com"', "Doe, jane@example.com", "Jane jane@example.com", "jane@localhost", "jane@example.com)bob@example.com",
            "=?utf-8?q?Jos=C3=A9_=3Cjose=40example=2Ecom=3E?=", "=?utf-8?q?a@example.net", "jane@example.com, Doe", "Jane <mailto:jane@example.com>",
        ):
            for value in (entry, f"good@example.com, {entry}", f"{entry}, Good <good@example.com>"):
                if value == "jane@example.com, Doe, Good <good@example.com>":
                    continue  # a name with an unquoted comma
                for header, actions in (("From", ("reply", "reply_all")), ("Reply-To", ("reply", "reply_all")), ("To", ("reply_all",)), ("Cc", ("reply_all",))):
                    sender = "" if header == "From" else "From: max@example.com\n"
                    self.original = f"{sender}{header}: {value}\nMessage-ID: <a@example.com>\n\nOriginal body".encode("utf-8")
                    for action in actions:
                        with self.subTest(value, header=header, action=action):
                            result = self.call(action, uid="1", body="OK", confirmation_code=CODE)
                            self.assertTrue(result.startswith("Error"), result)
                            self.assertIn(f" {header} header", result)
                            self.assertIn("Nothing was sent", result)
        self.smtp.assert_not_called()
        self.sent.assert_not_called()

    def test_a_reply_does_not_need_the_other_recipients(self):
        _, recipients = self.envelope("reply", "From: max@example.com", "To: broken@", "Cc: broken@")
        self.assertEqual(recipients, ["max@example.com"])

    def test_read_shows_where_an_answer_goes(self):
        for headers, shown in (
            (["From: Max <max@example.com>", "To: Ana <ana@example.com>"], {"from": "Max <max@example.com>", "to": "Ana <ana@example.com>"}),
            (["From: max@example.com", "Reply-To: =?utf-8?q?max=40example=2Ecom?= <x@example.net>, B <b@example.com>"], {"from": "max@example.com", "reply_to": "x@example.net, b@example.com"}),
            (["From: max@example.com", "Reply-To: a@example.com", "Reply-To: B <b@example.com>"], {"reply_to": "a@example.com, b@example.com"}),
            (["From: Max <max@example.com>", "From: Doe, Jane <jane@example.com>"], {"from": "max@example.com, jane@example.com"}),
            (["From: max@example.com", "To: a@example.com", "To: b@example.com", "Cc: c@example.com", "Cc: d@example.com"], {"to": "a@example.com, b@example.com", "cc": "c@example.com, d@example.com"}),
        ):
            with self.subTest(headers):
                _, to = self.envelope("reply", *headers)
                _, everybody = self.envelope("reply_all", *headers)
                result = json.loads(self.call("read", uid="1"))
                self.assertEqual({name: result[name] for name in shown}, shown)
                self.assertEqual("reply_to" in result, "reply_to" in shown)
                destination = result.get("reply_to") or result["from"]
                self.assertEqual(re.findall(r"[\w.]+@[\w.]+", destination), to)
                self.assertEqual(re.findall(r"[\w.]+@[\w.]+", f"{destination} {result['to']} {result['cc']}"), everybody)

    def test_read_shows_headers_that_cannot_be_read(self):
        self.original = b"From: max@example.com\nReply-To: Helpdesk:\nTo: a@example.com\nTo: broken@\n\nOriginal body"
        result = json.loads(self.call("read", uid="1"))
        self.assertIn("cannot be read", result["reply_to"])
        self.assertIn("Helpdesk:", result["reply_to"])
        self.assertIn("cannot be read", result["to"])
        self.assertIn("a@example.com, broken@", result["to"])
        self.assertEqual(result["body"], "Original body")

    def test_help_says_where_a_reply_goes(self):
        for action in ("reply", "reply_all"):
            self.assertIn("oes to reply_to if the mail has one.", json.loads(asyncio.run(self.mod.email_dispatcher(action)))["description"])

    def test_nothing_is_sent_when_reply_to_is_not_complete(self):
        for value in (
            "", " ", ",", "Helpdesk:", "Helpdesk:;", "undisclosed-recipients:;", "Helpdesk: jane@example.com", "Helpdesk: Jane <jane@example.com>", "jane@example.com\nReply-To:",
            "helpdesk; Jane <jane@example.com>", "helpdesk;, Jane <jane@example.com>", "Jane <jane@example.com>; helpdesk", "Doe, Team: jane@example.com;", "Team: a@example.com, Doe; Jane <jane@example.com>",
            'Team: "Doe", jane@example.com;', "Helpdesk:, Team: jane@example.com;", "jane@example.com: bob@example.com;", "jane@example.com, Helpdesk:",
        ):
            for action in ("reply", "reply_all"):
                with self.subTest(value, action=action):
                    self.original = f"From: max@example.com\nReply-To: {value}\nMessage-ID: <a@example.com>\n\nOriginal body".encode()
                    result = self.call(action, uid="1", body="OK", confirmation_code=CODE)
                    self.assertTrue(result.startswith("Error"), result)
                    self.assertIn(" Reply-To header", result)
                    self.assertIn("Nothing was sent", result)
        self.smtp.assert_not_called()
        for value, expected in (("Team: Doe, Jane <jane@example.com>; bob@example.com", ["jane", "bob"]), ("bob@example.com; Doe, Jane <jane@example.com>", ["bob", "jane"])):
            _, recipients = self.envelope("reply", "From: max@example.com", f"Reply-To: {value}")
            self.assertEqual(recipients, [f"{name}@example.com" for name in expected])

    def test_valid_addresses_that_are_rare(self):
        for value, expected in (
            ('"a,b"@example.com', ['"a,b"@example.com']), ('Jane <"j d"@example.com>, bob@example.com', ['"j d"@example.com', "bob@example.com"]), ('"jane.doe"@example.com', ["jane.doe@example.com"]),
            ("alice@example.com (Sales (EMEA)), bob@example.com", ["alice@example.com", "bob@example.com"]), ("alice@example.com (Sales, (EMEA; x@example.net))", ["alice@example.com"]),
            ('=?utf-8?q?Name=2C_other=40example=2Enet?= <"a,b"@example.com>', ['"a,b"@example.com']),
        ):
            with self.subTest(value):
                _, recipients = self.envelope("reply", f"From: {value}")
                self.assertEqual(recipients, expected)
                _, recipients = self.envelope("reply_all", "From: max@example.com", f"Cc: {value}")
                self.assertEqual(recipients, ["max@example.com", *expected])
        for value in ('"=?utf-8?q?jane?="@example.com', "=?utf-8?q?jane?= @example.com", "jane@=?utf-8?q?example.com?=", "jane@[192.0.2.1]"):
            self.original = f"From: {value}\n\nOriginal body".encode()
            self.assertIn("Cannot read an address", self.call("reply", uid="1", body="OK", confirmation_code=CODE), value)

    def test_upper_and_lower_case(self):
        _, recipients = self.envelope("reply_all", "From: max@example.com", "To: Support@example.com, support@example.com, support@EXAMPLE.com", "Cc: Max@example.com, ME@example.org")
        self.assertEqual(recipients, ["max@example.com", "Support@example.com", "support@example.com", "Max@example.com"])

    def test_many_headers_are_read_quickly(self):
        self.original = b"From: max@example.com\n" + (b"To: " + b"(a)" * 650 + b"\n") * 50 + b"\nOriginal body"
        start = time.monotonic()
        self.call("read", uid="1")
        self.call("reply_all", uid="1", body="OK", confirmation_code=CODE)
        self.assertLess(time.monotonic() - start, 5)

    def test_result_shows_every_recipient(self):
        self.original = b"From: x@example.com\nReply-To: a@example.com, B <b@example.com>\nTo: me@example.org, c@example.com\nCc: d@example.com, B <b@example.com>\n\nOriginal body"
        for action, cc in (("reply", None), ("reply_all", "c@example.com, d@example.com")):
            self.smtp.reset_mock()
            result = json.loads(self.call(action, uid="1", body="OK", confirmation_code=CODE))
            self.assertEqual((result["to"], result.get("cc")), ("a@example.com, b@example.com", cc))
            self.assertEqual(self.smtp.call_args.args[2], ["a@example.com", "b@example.com"] + (cc.split(", ") if cc else []))

    def test_hostile_header_is_read_quickly(self):
        for piece in ('\\"', "(", "<", ":", "=?", "a@", ",", "a,", '"', "(\\("):
            self.original = f"From: max@example.com\nTo: {piece * (200_000 // len(piece))}\n\nOriginal body".encode()
            start = time.monotonic()
            self.call("reply_all", uid="1", body="OK", confirmation_code=CODE)
            self.assertLess(time.monotonic() - start, 5, piece)


class ThreadTests(OutgoingTestCase):
    def references(self, action="reply", **headers):
        self.smtp.reset_mock()
        self.original = make_original(**headers)
        params = {"to": "d@example.com", "subject": "s", "reply_to_uid": "1"} if action == "send" else {"uid": "1"}
        msg = self.deliver(action, body="Gracias", **params)
        self.assertEqual(msg["In-Reply-To"], "<orig-1@example.com>")
        return msg["References"]

    def test_the_chain_of_the_original_is_carried_forward(self):
        for action in ("reply", "reply_all", "send"):
            self.assertEqual(
                self.references(action, References="<root@example.com> <older@example.com>"),
                "<root@example.com> <older@example.com> <orig-1@example.com>",
            )

    def test_without_references_the_parent_of_the_original_is_used(self):
        self.assertEqual(self.references(**{"In-Reply-To": "<root@example.com>"}), "<root@example.com> <orig-1@example.com>")
        self.assertEqual(self.references(**{"In-Reply-To": "<a@example.com> <b@example.com>"}), "<orig-1@example.com>")
        self.assertEqual(self.references(), "<orig-1@example.com>")

    def test_only_valid_ids_once_and_the_original_last(self):
        self.assertEqual(
            self.references(References="nonsense <root@example.com> <> <two words@example.com> <orig-1@example.com> <root@example.com> <b@example.com"),
            "<root@example.com> <orig-1@example.com>",
        )

    def test_long_chain_is_shortened(self):
        ids = [f"<{i}-{'x' * 20}@example.com>" for i in range(1000)]
        kept = self.references(References=" ".join(ids)).split()
        self.assertEqual((kept[0], kept[-2], kept[-1]), (ids[0], ids[-1], "<orig-1@example.com>"))
        self.assertLess(len(kept), 50)

    def test_original_without_an_id(self):
        self.original = make_original(References="<root@example.com>").replace(b"Message-ID: <orig-1@example.com>", b"X-Test: 1")
        msg = self.deliver("reply", uid="1", body="Gracias")
        self.assertIsNone(msg["In-Reply-To"])
        self.assertIsNone(msg["References"])


class LongHeaderTests(OutgoingTestCase):
    def check_lines(self):
        for line in self.smtp.call_args.args[3].split("\n\n", 1)[0].splitlines():
            self.assertLessEqual(len(line), 998, line[:40])

    def test_long_subjects(self):
        for subject in ("x" * 2000, "word " * 400 + "end", "ñ" * 2000, "Größe " * 300 + "end", "short " + "x" * 2000 + " ñ", "https://example.com/" + "a" * 1500):
            self.smtp.reset_mock()
            msg = self.deliver("send", to="d@example.com", subject=subject, body="Hola")
            self.check_lines()
            self.assertEqual(msg["Subject"], subject)
            for word in self.smtp.call_args.args[3].split("\n\n", 1)[0].split():
                if word.startswith("=?"):
                    self.assertLessEqual(len(word), 75)

    def test_reply_to_a_long_subject(self):
        self.original = make_original().replace(b"Subject: Synthetic subject", b"Subject: " + b"x" * 900)
        for action in ("reply", "reply_all"):
            self.smtp.reset_mock()
            msg = self.deliver(action, uid="1", body="Hola")
            self.check_lines()
            self.assertEqual(msg["Subject"], "Re: " + "x" * 900)

    def test_many_recipients(self):
        people = [f"person{i}@example.com" for i in range(200)]
        msg = self.deliver("send", to=",".join(people), cc=", ".join(people), subject="s", body="Hola")
        self.check_lines()
        for name in ("To", "Cc"):
            self.assertEqual([a.addr_spec for a in msg[name].addresses], people)

    def test_line_break_in_a_subject_cannot_add_a_header(self):
        for subject in ("s\nBcc: x@example.com", "x" * 1000 + "\nBcc: x@example.com"):
            self.smtp.reset_mock()
            self.call("send", confirmation_code=CODE, to="d@example.com", subject=subject, body="Hola")
            for call in self.smtp.call_args_list:
                self.assertIsNone(self.parse(call.args[3])["Bcc"])
                self.assertEqual(call.args[2], ["d@example.com"])


class VersionTests(unittest.TestCase):
    def test_package_and_changelog_have_the_same_version(self):
        root = MODULE_PATH.parent
        package = re.search(r'^version = "(.+)"$', (root / "pyproject.toml").read_text(encoding="utf-8"), re.M).group(1)
        changelog = re.search(r"^## (.+)$", (root / "CHANGELOG.md").read_text(encoding="utf-8"), re.M).group(1)
        self.assertEqual(package, changelog.strip())


class ForwardTests(OutgoingTestCase):
    def forward(self, **params):
        self.smtp.reset_mock()
        return self.deliver("forward", uid="1", to="d@example.com", **params)

    def test_default_header(self):
        msg = self.forward(body="Hola")
        self.assertEqual(
            self.plain(msg),
            "Hola\n\n---------- Forwarded message ----------\nFrom: Max Muster <max@example.com>\nDate: 2026-12-10 10:03\n"
            "Subject: Synthetic subject\nTo: Me <me@example.org>, Ana Prueba <ana@example.com>\n\nOriginal body",
        )
        self.assertEqual(msg["Subject"], "Fwd: Synthetic subject")

    def test_own_header(self):
        msg = self.forward(forward_header="Von: {from_name} <{from_email}>\nDatum: {date} um {time} Uhr\nBetreff: {subject}\nAn: {to}")
        expected = ["Von: Max Muster <max@example.com>", "Datum: 2026-12-10 um 10:03 Uhr", "Betreff: Synthetic subject", "An: Me <me@example.org>, Ana Prueba <ana@example.com>"]
        self.assertEqual(self.plain(msg), "\n".join(expected) + "\n\nOriginal body")
        self.assertIn("Betreff: Synthetic subject<br>\nAn: Me &lt;me@example.org&gt;", self.html(msg))

    def test_lines_with_only_missing_values_are_left_out(self):
        self.original = make_original(date="broken")
        self.assertNotIn("Date:", self.plain(self.forward()))
        self.assertEqual(self.plain(self.forward(forward_header="Hola\nFecha: {date} {time}\nDe: {from_name}, {date}")), "Hola\nDe: Max Muster, \n\nOriginal body")


class TypedRecipientTests(OutgoingTestCase):
    """Every address that the caller types is used, or nothing is sent."""

    ACTIONS = (("send", {"subject": "s", "body": "b"}), ("forward", {"uid": "1"}))

    def test_nothing_is_sent_when_an_address_cannot_be_read(self):
        for action, params in self.ACTIONS:
            for field in ("to", "cc", "bcc"):
                for entry in ("broken@", "Jane", "jane@localhost", "josé@example.com", "Jane <jane>", "Team: t@example.com", "Team:", "jane@example.com bob@example.com"):
                    for value in (entry, f"good@example.com, {entry}", f"{entry}, good@example.com"):
                        with self.subTest(value, action=action, field=field):
                            result = self.call(action, **{"to": "d@example.com", **params, field: value}, confirmation_code=CODE)
                            self.assertTrue(result.startswith("Error"), result)
                            self.assertIn(f"'{field}'", result)
                            self.assertIn(entry.split(":")[0], result)
                            self.assertIn("Nothing was sent", result)
        self.smtp.assert_not_called()

    def test_every_address_gets_the_mail(self):
        for action, params in self.ACTIONS:
            self.smtp.reset_mock()
            msg = self.deliver(action, **params, to='Jane <jane@example.com>, "a,b"@example.com', cc="Doe, Max <max@example.com>; A@example.com, a@example.com", bcc="secret@example.com")
            self.assertEqual([a.addr_spec for a in msg["To"].addresses], ["jane@example.com", '"a,b"@example.com'])
            self.assertEqual([a.addr_spec for a in msg["Cc"].addresses], ["max@example.com", "A@example.com", "a@example.com"])
            self.assertNotIn("secret", self.smtp.call_args.args[3])
            self.assertEqual(self.smtp.call_args.args[2], ["jane@example.com", '"a,b"@example.com', "max@example.com", "A@example.com", "a@example.com", "secret@example.com"])

    def test_forward_help_lists_cc_and_bcc(self):
        params = json.loads(asyncio.run(self.mod.email_dispatcher("forward")))["params"]
        self.assertIn("cc", params)
        self.assertIn("bcc", params)


class RecipientNameTests(OutgoingTestCase):
    def test_names_with_accents(self):
        people = [("José Núñez", "jose@example.com"), ("Doe, Zoë", "zoe@example.com"), ("", "plain@example.com"), ("Max Muster", "max@example.com")]
        value = 'José Núñez <jose@example.com>, "Doe, Zoë" <zoe@example.com>, plain@example.com, Max Muster <max@example.com>'
        msg = self.deliver("send", to=value, cc=value, subject="s", body="Hola")
        for name in ("To", "Cc"):
            self.assertEqual([(a.display_name, a.addr_spec) for a in msg[name].addresses], people)
            raw = next(line for line in self.smtp.call_args.args[3].splitlines() if line.startswith(name + ": "))
            for _, address in people:
                self.assertIn(address, raw)
        self.assertEqual(self.smtp.call_args.args[2], [address for _, address in people])
        self.smtp.reset_mock()
        msg = self.deliver("forward", uid="1", to="José <jose@example.com>")
        self.assertEqual([(a.display_name, a.addr_spec) for a in msg["To"].addresses], [("José", "jose@example.com")])

    def test_other_ways_to_write_a_name(self):
        for value, expected in (
            ("=?utf-8?q?Jos=C3=A9_P=2E?= <jose@example.com>", ("José P.", "jose@example.com")),
            ("jose@example.com (José)", ("José", "jose@example.com")),
            ('"O\\"Neil" <x@example.com>', ('O"Neil', "x@example.com")),
        ):
            self.smtp.reset_mock()
            address = self.deliver("send", to=value, subject="s", body="Hola")["To"].addresses[0]
            self.assertEqual((address.display_name, address.addr_spec), expected)

    def test_line_break_in_a_recipient_cannot_add_a_header(self):
        for value in ("d@example.com\nBcc: x@example.com", '"a\nBcc: x@example.com" <d@example.com>', "José\nBcc: x <d@example.com>"):
            self.smtp.reset_mock()
            self.call("send", confirmation_code=CODE, to=value, cc=value, subject="s", body="Hola")
            for call in self.smtp.call_args_list:
                self.assertIsNone(self.parse(call.args[3])["Bcc"])
                self.assertEqual(call.args[2], ["d@example.com"])


class SenderNameTests(OutgoingTestCase):
    def test_accents_and_comma_survive(self):
        msg = self.deliver("send", to="d@example.com", subject="s", body="Hola")
        addresses = msg["From"].addresses
        self.assertEqual(len(addresses), 1)
        self.assertEqual(addresses[0].display_name, "José Núñez, Example Store")
        self.assertEqual(addresses[0].addr_spec, "me@example.org")
        raw = self.smtp.call_args.args[3]
        raw.encode("ascii")
        self.assertNotIn("\nFrom: José", raw)

    def test_comma_without_accents_is_quoted(self):
        self.assertEqual(
            self.mod._format_from_header({"address": "me@example.org", "display_name": "Jose Nunez, Tienda"}),
            '"Jose Nunez, Tienda" <me@example.org>',
        )


class GuardTests(OutgoingTestCase):
    ACTIONS = (
        ("send", {"to": "d@example.com", "subject": "s", "body": "b"}),
        ("reply", {"uid": "1", "body": "b"}),
        ("reply_all", {"uid": "1", "body": "b"}),
        ("forward", {"uid": "1", "to": "d@example.com"}),
    )

    def test_blocked_without_or_with_a_wrong_code(self):
        for action, params in self.ACTIONS:
            for extra in ({}, {"cc": "c@example.com", "bcc": "b@example.com"}, {"confirmation_code": ""}, {"confirmation_code": "wrong"}, {"lang": "es"}, {"lang": "fr"}, {"body_html": "<p>x</p>"}):
                self.assertTrue(self.call(action, **params, **extra).startswith("BLOCKED:"), (action, extra))
        self.smtp.assert_not_called()
        self.sent.assert_not_called()
        self.assertEqual(self.imap_opened, 0)


if __name__ == "__main__":
    unittest.main()
