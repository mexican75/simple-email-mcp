"""Offline tests for mail that comes in: attached mails, the body, links and broken mails. Synthetic data only, no network."""
import base64
import email
import itertools
import json
import quopri
import time
import unittest
from unittest import mock

from test_outgoing_format import OutgoingTestCase

HEADERS = "From: Max Muster <max@example.com>\nTo: me@example.org\nSubject: Outer\nMessage-ID: <outer@example.com>\nMIME-Version: 1.0\n"
COVER_HTML = "<p>Cover note</p>"
INNER_HEADERS = "From: x@example.com\nSubject: Inner subject\nMIME-Version: 1.0\n"
_counter = itertools.count()


def part(content, content_type="text/plain; charset=utf-8", *headers):
    return "\n".join([f"Content-Type: {content_type}", *headers, "", content])


def multipart(subtype, *parts, headers=()):
    boundary = f"boundary-{next(_counter)}-x"
    body = "".join(f"--{boundary}\n{p}\n" for p in parts) + f"--{boundary}--\n"
    return part(body, f'multipart/{subtype}; boundary="{boundary}"', *headers)


PLAIN = part("Cover note")
HTML = part(COVER_HTML, "text/html; charset=utf-8")
HTML_WITH_ID = part(COVER_HTML, "text/html; charset=utf-8", "Content-ID: <cover@x>")
INNER_PLAIN = part("INNER text https://inner.example.com/INNER")
INNER_HTML = part('<p>INNER <a href="https://inner.example.com/INNER">link</a></p>', "text/html; charset=utf-8")


def attached_mail(*headers, content=INNER_PLAIN, content_type="message/rfc822"):
    return part(INNER_HEADERS + content, content_type, *headers)


class IncomingTestCase(OutgoingTestCase):
    def receive(self, raw, headers=HEADERS):
        raw = raw if isinstance(raw, bytes) else raw.encode("utf-8")
        self.original = headers.encode("utf-8") + raw

    def read(self):
        result = self.call("read", uid="1")
        self.assertTrue(result.startswith("{"), result)
        return json.loads(result)

    def send(self, action):
        self.smtp.reset_mock()
        params = {"to": "d@example.com"} if action == "forward" else {"body": "My answer"}
        return self.deliver(action, uid="1", **params)


class AttachedMailTests(IncomingTestCase):
    """What is inside an attached mail must never show up as the body of the mail it is attached to."""

    def layouts(self):
        eml = 'Content-Disposition: attachment; filename="private.eml"'
        ics = part("BEGIN:VCALENDAR\nEND:VCALENDAR", "text/calendar; method=REQUEST")
        yield "html cover, attached mail", multipart("mixed", HTML, attached_mail(eml))
        yield "plain cover, attached mail", multipart("mixed", PLAIN, attached_mail(eml))
        yield "attached mail first", multipart("mixed", attached_mail(eml), PLAIN)
        yield "no file name, no disposition", multipart("mixed", HTML, attached_mail())
        yield "shown inline", multipart("mixed", HTML, attached_mail("Content-Disposition: inline"))
        yield "capital letters", multipart("mixed", HTML, attached_mail(content_type="MESSAGE/RFC822"))
        yield "message/global", multipart("mixed", HTML, attached_mail(content_type="message/global"))
        yield "attached html mail", multipart("mixed", PLAIN, attached_mail(content=INNER_HTML))
        yield "attached mail with parts", multipart("mixed", HTML, attached_mail(content=multipart("alternative", INNER_PLAIN, INNER_HTML)))
        yield "mail in a mail in a mail", multipart("mixed", HTML, attached_mail(content=multipart("mixed", attached_mail(), INNER_PLAIN)))
        yield "inside nested parts", multipart("mixed", multipart("related", multipart("alternative", HTML), attached_mail()), attached_mail())
        yield "digest", multipart("mixed", HTML, multipart("digest", "\n" + INNER_HEADERS + INNER_PLAIN, "\n" + INNER_HEADERS + INNER_HTML))
        yield "attached group of parts", multipart("mixed", HTML, multipart("mixed", INNER_PLAIN, INNER_HTML, headers=["Content-Disposition: attachment"]))
        yield "attached text, capital letters", multipart("mixed", HTML, part("INNER", "text/plain", "Content-Disposition: ATTACHMENT"))
        yield "base64", multipart("mixed", HTML, part(base64.b64encode((INNER_HEADERS + INNER_PLAIN).encode()).decode(), "message/rfc822", "Content-Transfer-Encoding: base64"))
        yield "delivery report", multipart("report", HTML, part("Reporting-MTA: dns; INNER.example.com\n", "message/delivery-status"), attached_mail())
        yield "invite", multipart("mixed", multipart("alternative", HTML, ics), attached_mail())
        yield "only an attached mail", multipart("mixed", attached_mail(eml))
        yield "the whole mail is an attached mail", attached_mail()
        private = 'Content-Disposition: inline; filename="private.eml"'
        yield "named group of parts", multipart("mixed", HTML, multipart("mixed", INNER_PLAIN, headers=[private]))
        yield "group of parts named by its type", multipart("mixed", HTML, multipart('mixed; name="private.eml"', INNER_PLAIN))
        yield "invite with a named group of parts", multipart("mixed", multipart("alternative", HTML, ics), multipart("mixed", INNER_PLAIN, headers=[private]))
        yield "named text shown inline", multipart("mixed", HTML, part("INNER", 'text/plain; name="private.eml"'), part("INNER", "text/html", private))
        yield "the whole mail is a group marked as attachment", multipart("mixed", INNER_PLAIN, INNER_HTML, headers=["Content-Disposition: attachment"])
        yield "the whole mail is a named group", multipart("mixed", INNER_PLAIN, headers=[private])
        yield "the whole mail is a file", part(INNER_HEADERS + INNER_PLAIN, "application/octet-stream", eml)
        yield "the whole mail is a file without a name", part(INNER_HEADERS + INNER_PLAIN, "application/octet-stream")
        yield "the whole mail is a named text", part("INNER", "text/plain", private)
        for start, parts in (('; start="<cover@x>"', (INNER_PLAIN, HTML_WITH_ID)), ("", (HTML, INNER_PLAIN)), ('; start="<none@x>"', (HTML, INNER_PLAIN))):
            yield f"resource next to the cover{start}", multipart("related" + start, *parts)
            yield f"resource next to the cover, inside{start}", multipart("mixed", multipart("related" + start, *parts), attached_mail(eml))
        yield "attached mail among alternatives", multipart("alternative", HTML, attached_mail(), multipart("mixed", INNER_PLAIN, headers=[private]))
        yield "returned headers", part("INNER: 1\nSubject: Inner subject", "text/rfc822-headers")
        yield "returned headers next to the cover", multipart("report", HTML, part("INNER: 1", "text/rfc822-headers"))
        yield "broken multipart", part("--a\n" + attached_mail() + "\n--a--\n", "multipart/mixed")

    def test_body_and_quote_never_show_the_attached_mail(self):
        encoded = base64.b64encode(b"INNER").decode()[:6]
        for name, raw in self.layouts():
            with self.subTest(name):
                self.receive(raw)
                has_cover = "Cover note" in raw
                result = self.read()
                self.assertNotIn("INNER", result["body"])
                self.assertNotIn(encoded, result["body"])
                self.assertNotIn("INNER", json.dumps(result.get("links", [])))
                if has_cover:
                    self.assertEqual(result["body"], "Cover note")
                for action in ("reply", "reply_all", "forward"):
                    msg = self.send(action)
                    for text in (self.plain(msg), self.html(msg)):
                        self.assertNotIn("INNER", text, action)
                        self.assertNotIn("Inner subject", text, action)
                        self.assertNotIn(encoded, text, action)
                        self.assertEqual("Cover note" in text, has_cover, action)
                    for p in msg.walk():
                        if not p.is_multipart() and p.get_content_disposition() != "attachment":
                            self.assertNotIn(b"INNER", p.get_payload(decode=True), action)

    def test_attached_mail_is_listed_and_can_be_saved(self):
        for name, raw in (
            ("after the text", multipart("mixed", HTML, attached_mail('Content-Disposition: attachment; filename="private.eml"'))),
            ("the whole mail", attached_mail()),
        ):
            with self.subTest(name):
                self.receive(raw)
                entries = [a for a in self.read()["attachments"] if a["content_type"] == "message/rfc822"]
                self.assertEqual(len(entries), 1)
                content = json.loads(self.call("get_attachment", uid="1", attachment_index=entries[0]["index"]))
                data = base64.b64decode(content["content_base64"])
                self.assertEqual(data.decode().strip(), (INNER_HEADERS + INNER_PLAIN).strip())
                self.assertEqual(entries[0]["size_bytes"], len(data))
                path = self.tmpdir / f"{entries[0]['index']}.eml"
                self.call("save_attachment", uid="1", attachment_index=entries[0]["index"], save_path=str(path))
                self.assertEqual(path.read_bytes(), data)

    def test_files_inside_an_attached_mail_are_not_listed(self):
        def pdf(name):
            return part(base64.b64encode(name.encode()).decode(), f'application/pdf; name="{name}"', "Content-Transfer-Encoding: base64")

        self.receive(multipart("mixed", HTML, attached_mail(content=multipart("mixed", INNER_PLAIN, pdf("in.pdf"))), pdf("out.pdf")))
        attachments = self.read()["attachments"]
        self.assertEqual([(a["content_type"], a["filename"]) for a in attachments], [("message/rfc822", "(unnamed)"), ("application/pdf", "out.pdf")])
        content = json.loads(self.call("get_attachment", uid="1", attachment_index=attachments[1]["index"]))
        self.assertEqual(base64.b64decode(content["content_base64"]), b"out.pdf")

    def test_files_in_a_group_marked_as_attachment(self):
        files = (part("aaa", 'text/plain; name="a.txt"'), part("INNER bbb", "text/plain"))
        group = multipart("appledouble", *files, headers=["Content-Disposition: attachment"])
        for raw in (multipart("mixed", PLAIN, group), group):
            self.receive(raw)
            attachments = self.read()["attachments"]
            self.assertEqual([a["filename"] for a in attachments], ["a.txt", "(unnamed)"])
            for entry, expected in zip(attachments, (b"aaa", b"INNER bbb")):
                content = json.loads(self.call("get_attachment", uid="1", attachment_index=entry["index"]))
                self.assertEqual(base64.b64decode(content["content_base64"]), expected)
            files_sent = list(self.send("forward").iter_attachments())
            self.assertEqual([f.get_filename() for f in files_sent], ["a.txt", "attachment"])

    def test_a_mail_that_is_one_file(self):
        self.receive(part("cGRm", 'application/pdf; name="a.pdf"', "Content-Transfer-Encoding: base64"))
        result = self.read()
        self.assertEqual((result["body"], [a["filename"] for a in result["attachments"]]), ("", ["a.pdf"]))
        msg = self.send("forward")
        files = list(msg.iter_attachments())
        self.assertEqual([(f.get_filename(), f.get_content()) for f in files], [("a.pdf", b"pdf")])
        self.assertIsNone(files[0]["From"])

    def test_attached_mail_that_is_encoded(self):
        inner = "X-Long: " + "word " * 40 + "end\n" + INNER_HEADERS + "X-Unbroken: " + "x" * 200 + "\n" + part("INNER one = two")
        for encoding, data in (
            ("base64", base64.encodebytes(inner.encode()).decode()), ("BASE64", base64.b64encode(inner.encode()).decode()),
            ("quoted-printable", quopri.encodestring(inner.encode()).decode()),
        ):
            with self.subTest(encoding):
                self.receive(multipart("mixed", HTML, part(data, "message/rfc822", f"Content-Transfer-Encoding: {encoding}")))
                entry = self.read()["attachments"][0]
                content = json.loads(self.call("get_attachment", uid="1", attachment_index=entry["index"]))
                self.assertEqual(base64.b64decode(content["content_base64"]).decode().strip(), inner)
                files = list(self.send("forward").iter_attachments())
                self.assertEqual(files[0].get_content().decode().strip(), inner)

    def test_only_an_attached_mail_gets_the_name_of_a_mail(self):
        self.receive(multipart("report", HTML, part("Status: 5.0.0\n", "message/delivery-status"), attached_mail(content_type="message/global")))
        self.assertEqual([f.get_filename() for f in self.send("forward").iter_attachments()], ["attachment", "message.eml"])

    def test_body_is_shown_when_the_attachments_cannot_be_listed(self):
        nested = INNER_PLAIN
        for _ in range(250):
            nested = attached_mail(content=nested)
        self.receive(multipart("mixed", PLAIN, nested))
        result = self.read()
        self.assertEqual((result["body"], len(result["attachments"])), ("Cover note", 1))
        for name in ("_attachment_bytes", "_list_attachments"):
            with mock.patch.object(self.mod, name, side_effect=RuntimeError("broken")):
                self.assertEqual(self.read()["body"], "Cover note")

    def test_forward_passes_the_attached_mail_on_as_one_file(self):
        pdf = part("cGRm", 'application/pdf; name="inner.pdf"', "Content-Transfer-Encoding: base64")
        inner = multipart("mixed", INNER_PLAIN, pdf)
        for name, raw, expected in (
            ("file name", multipart("mixed", HTML, attached_mail('Content-Disposition: attachment; filename="private.eml"', content=inner)), "private.eml"),
            ("no file name", multipart("mixed", HTML, attached_mail(content=inner)), "message.eml"),
            ("the whole mail", attached_mail(content=inner), "message.eml"),
        ):
            with self.subTest(name):
                self.receive(raw)
                files = list(self.send("forward").iter_attachments())
                self.assertEqual([f.get_filename() for f in files], [expected])
                self.assertEqual(files[0].get_content().decode().strip(), (INNER_HEADERS + inner).strip())

    def test_forward_without_attachments_leaves_the_attached_mail_out(self):
        self.receive(multipart("mixed", HTML, attached_mail()))
        self.deliver("forward", uid="1", to="d@example.com", include_attachments=False)
        mime = self.smtp.call_args.args[3]
        self.assertNotIn("INNER", mime)
        self.assertNotIn("message.eml", mime)

    def test_forward_of_an_attached_mail_that_is_not_ascii(self):
        for charset in ("", "; charset=utf-8", "; charset=x-no-such-charset"):
            with self.subTest(charset):
                inner = f"From: x@example.com\nSubject: Olá\nContent-Type: text/plain{charset}\nContent-Transfer-Encoding: 8bit\n\nINNER é"
                self.receive(multipart("mixed", HTML, part(inner, "message/rfc822")))
                files = list(self.send("forward").iter_attachments())
                self.assertEqual(files[0].get_content().decode().strip(), inner)


class InviteTests(IncomingTestCase):
    def test_invite_without_a_file_name_can_be_saved(self):
        ics = "BEGIN:VCALENDAR\nEND:VCALENDAR"
        invite = part(ics, "text/calendar; method=REQUEST; charset=utf-8")
        for raw, body in ((invite, ""), (multipart("mixed", invite), ""), (multipart("alternative", PLAIN, HTML, invite), "Cover note")):
            self.receive(raw)
            result = self.read()
            self.assertEqual((result["body"], [a["filename"] for a in result["attachments"]]), (body, ["invite.ics"]))
            index, path = result["attachments"][0]["index"], self.tmpdir / "saved.ics"
            self.call("save_attachment", uid="1", attachment_index=index, save_path=str(path), overwrite=True)
            self.assertEqual(path.read_text().strip(), ics)
            self.assertEqual([f.get_filename() for f in self.send("forward").iter_attachments()], ["invite.ics"])


class BodyChoiceTests(IncomingTestCase):
    def body(self, plain, html="<p>From the HTML part</p>"):
        self.receive(multipart("alternative", part(plain), part(html, "text/html; charset=utf-8")))
        return self.read()["body"]

    def test_real_plain_text_is_kept(self):
        for plain in (
            "Read the HTML guide.", "Can you check the HTML email template?", "Our shop does not support HTML yet.",
            "HTML", "I sent you the HTML files. Please view them in your browser.", "This is about HTML.", "This message is short.",
            "This is an HTML message about billing. Pay invoice 123.", "This is an HTML message. Pay invoice 123.",
            "Your email client does not support HTML messages, but mine does.", "Please enable HTML to view this message in our shop.",
            "Please use the HTML version.", "Hello,\n\nyour email client does not support HTML messages?",
        ):
            with self.subTest(plain):
                self.assertEqual(self.body(plain), plain)
                self.assertIn("> " + plain.split("\n")[0], self.plain(self.send("reply")))

    def test_missing_or_empty_plain_text_uses_the_html(self):
        for plain in ("", " \n\n ", " "):
            self.assertEqual(self.body(plain), "From the HTML part")

    def test_known_placeholders_use_the_html(self):
        for plain in (
            "Your email client does not support HTML messages, please use another one.",
            "Your e-mail program doesn't support HTML.",
            "Your mail reader can’t display HTML emails",
            "This is an HTML email.",
            "THIS IS AN HTML MESSAGE!",
            "This email is in HTML format.",
            "This message was sent in HTML format",
            "To view the message, please use an HTML compatible email viewer!",
            "To view this email message, open it in a program that understands HTML!",
            "Please view this email in an HTML-capable email program.",
            "Please enable HTML to view this message.",
            "Ihr E-Mail-Programm unterstützt keine HTML-E-Mails.",
            "Ihr E-Mail-Client kann leider keine HTML-Nachrichten anzeigen",
            "Diese E-Mail ist im HTML-Format.",
            "Su cliente de correo electrónico no soporta mensajes en HTML.",
            "Tu programa de correo no puede mostrar HTML",
            "Este mensaje está en formato HTML.",
        ):
            with self.subTest(plain):
                self.assertEqual(self.body(plain.replace(" ", "\n", 1)), "From the HTML part")

    def test_only_alternatives_of_the_same_text_compete(self):
        placeholder, html = "This is an HTML email.", "<p>Something else</p>"
        for parts in ((part(placeholder), part(html, "text/html")), (multipart("alternative", part(placeholder)), multipart("alternative", part(html, "text/html")))):
            self.receive(multipart("mixed", *parts))
            self.assertEqual(self.read()["body"], f"{placeholder}\n\nSomething else")
        self.receive(multipart("alternative", part(placeholder), multipart("related", part(html, "text/html"))))
        self.assertEqual(self.read()["body"], "Something else")

    def test_texts_around_a_picture_are_joined(self):
        picture = part("cGRm", "image/png", "Content-Disposition: inline; filename=a.png", "Content-Transfer-Encoding: base64")
        signature = part("-- \nMax")
        self.receive(multipart("mixed", HTML, picture, signature))
        result = self.read()
        self.assertEqual((result["body"], len(result["attachments"])), ("Cover note\n\n-- \nMax", 1))
        msg = self.send("reply")
        self.assertTrue(self.plain(msg).endswith("\n> Cover note\n> \n> -- \n> Max"))
        both = multipart("alternative", part("Plain"), HTML)
        for raw, expected in (
            (multipart("mixed", PLAIN, picture, HTML, attached_mail(), signature), "Cover note\n\nCover note\n\n-- \nMax"),
            (multipart("mixed", both, signature), "Plain\n\n-- \nMax"),
            (multipart("mixed", part(" "), signature), "-- \nMax"),
            (multipart("alternative", part("Plain"), multipart("mixed", HTML, picture, signature)), "Plain"),
            (multipart("alternative", part("This is an HTML email."), multipart("mixed", HTML, picture, signature, HTML)), "Cover note\n\n--\nMax\n\nCover note"),
            (multipart("alternative", both, HTML), "Plain"),
            (multipart("related", HTML, signature), "Cover note"),
        ):
            self.receive(raw)
            self.assertEqual(self.read()["body"], expected)

    def test_only_plain_text_and_html_are_shown(self):
        for kind in ("text/rfc822-headers", "text/csv", "application/json"):
            self.receive(part("INNER", kind))
            self.assertEqual(self.read()["body"], "(The text of this mail could not be read.)")
        self.receive(part(""))
        self.assertEqual(self.read()["body"], "")

    def test_long_text_is_never_a_placeholder(self):
        plain = "This is an HTML email. " + "But here comes a long and real text. " * 20
        self.assertEqual(self.body(plain), plain)


class LinkTests(IncomingTestCase):
    def read_link(self, href):
        self.receive(part(f'<p>Start <a href="{href}">click</a> end</p>', "text/html; charset=utf-8"))
        return self.read()

    def test_allowed(self):
        for href in (
            "https://example.com", "HTTP://example.com/a?b=c#d", "https://user@example.com:8443/x", "https://[2001:db8::1]/x",
            "https://bücher.example.com/ñ", "https://example.com/my file.pdf", "mailto:a@example.com", "mailto:a@example.com?subject=x",
        ):
            with self.subTest(href):
                result = self.read_link(href)
                self.assertEqual(result["links"], [{"text": "click", "url": href}])
                self.assertEqual(result["body"], f"Start click ({href}) end")

    def test_not_allowed(self):
        for href in (
            "javascript:example", "java&#9;script:example", "java&#10;script:example", " &#1;javascript:example", "data:text/plain,example",
            "vbscript:x", "file:///etc/hosts", "ftp://example.com", "tel:123", "cid:logo", "/relative", "//example.com", "page.html", "#top", "",
            "http:", "https://", "https:///path", "https://?x", "https://#x", "https://user@/x", "https://:443/x", "http:example.com", "https:/example.com",
            "https://example.com/&#13;&#10;x", "https://example.com/&#x202e;x", "https://example.com/&#x200b;x",
            "https://example.com&#92;@other.example.com", "https://[not-an-address", "mailto:", "mailto:a@example.com&#10;x",
        ):
            with self.subTest(href):
                result = self.read_link(href)
                self.assertNotIn("links", result)
                self.assertEqual(result["body"], "Start click end")

    def test_links_in_outgoing_html(self):
        for text in ("https://example.com/\x01x", "https://example.com/‮x", "https://example.com/" + "x" * 5000):
            self.assertEqual(self.mod._line_to_html(f"see {text} ok"), f"see {text} ok")


class SizeTests(IncomingTestCase):
    def test_read_stays_small(self):
        for name, html in (
            ("one long link", '<a href="https://example.com/%s">x</a>' % ("a" * 400_000)),
            ("many long links", "".join('<a href="https://example.com/%d%s">x</a>' % (i, "a" * 1900) for i in range(500))),
            ("long link text", '<a href="https://example.com/">%s</a>' % ("a" * 400_000)),
            ("much text", "<p>some text</p>" * 200_000),
        ):
            with self.subTest(name):
                self.receive(part(html, "text/html; charset=utf-8"))
                self.assertLess(len(self.call("read", uid="1")), 120_000)

    def test_links_below_the_limit_stay(self):
        href = "https://example.com/" + "a" * 1900
        self.receive(part(f'<a href="{href}">x</a>', "text/html"))
        self.assertEqual(self.read()["links"][0]["url"], href)

    def test_hostile_html_is_read_quickly(self):
        for piece in ("<a ", "<a x='", "&", "word R&D ", '<a x="', "<!--", "<a", "</", "<?", "<![CDATA[", "<script>", "<div>", "<", '<a href="https://example.com">x'):
            with self.subTest(piece):
                self.receive(part("<p>Hello</p>" + piece * (60_000 // len(piece)), "text/html"))
                start = time.monotonic()
                self.assertTrue(self.read()["body"].startswith("Hello"))
                self.assertLess(time.monotonic() - start, 5)

    def test_text_at_the_end_is_kept(self):
        for end in ("R&D", "a < b", "done"):
            self.receive(part("<p>Hello</p>" + "word " * 500 + end, "text/html"))
            self.assertTrue(self.read()["body"].endswith(end))

    def test_text_after_a_large_picture_is_kept(self):
        picture = '<img src="data:image/png;base64,%s">' % ("QUFB" * 400_000)
        self.receive(part(f"<p>Before</p>{picture}<p>After</p>", "text/html"))
        self.assertEqual(self.read()["body"], "Before\n\nAfter")

    def test_picture_data_in_visible_text_is_kept(self):
        for text in ("Copy data:image/png;base64,QUFB and click Save.", 'Write src="data:image/png;base64,QUFB" here.'):
            self.receive(part(f"<p>{text}</p>", "text/html"))
            self.assertEqual(self.read()["body"], text)

    def test_preformatted_text_keeps_its_spaces(self):
        code = "def f():\n    if x:\n\treturn  1\n\n\n\n# end"
        for raw in (code, code.replace("\n", "\r\n")):
            self.receive(part(f"<p>a\n  b</p><pre>{raw}</pre><p>c\n  d</p>", "text/html"))
            self.assertEqual(self.read()["body"], f"a b\n\n{code}\n\nc d")
        self.receive(part('<pre><a href="https://example.com/a">two\n  words</a></pre>', "text/html"))
        self.assertEqual(self.read()["links"], [{"text": "two words", "url": "https://example.com/a"}])

    def test_cut_html_is_marked(self):
        self.receive(part("<p>Hello</p>" + "<i></i>" * 200_000, "text/html"))
        self.assertEqual(self.read()["body"], "Hello\n[...]")

    def test_large_mail_is_read_quickly(self):
        self.receive(part("<p>a</p>" * 700_000, "text/html"))
        start = time.monotonic()
        self.assertEqual(len(self.read()["body"]), 50_000)
        self.assertLess(time.monotonic() - start, 10)

    def test_quote_stays_small(self):
        for name, text in (
            ("quotes in turn", "> x\nx\n" * 30_000),
            ("deep quotes in turn", ">>>>>>>>>> x\nx\n" * 20_000),
            ("tabs", "\t" * 180_000),
            ("quotation marks", '"' * 180_000),
            ("one letter per paragraph", "x\n\n" * 60_000),
            ("links", "http://a.example.com/&&&&&&&&&& " * 6_000),
            ("very long", "word " * 1_000_000),
        ):
            for action in ("reply", "forward"):
                with self.subTest(name, action=action):
                    self.receive(part(text))
                    start = time.monotonic()
                    msg = self.send(action)
                    self.assertLess(time.monotonic() - start, 10)
                    self.assertLess(len(self.html(msg)), 1_100_000)
                    self.assertLess(len(self.plain(msg)), 700_000)

    def test_normal_long_mail_is_quoted_in_full(self):
        text = "\n".join(f"Line {i} with some text" for i in range(4000))
        self.receive(part(text))
        for action in ("reply", "forward"):
            msg = self.send(action)
            for body in (self.plain(msg), self.html(msg)):
                self.assertIn("Line 3999 with some text", body)
                self.assertNotIn("[...]", body)

    def test_cut_text_is_marked(self):
        self.receive(part("word " * 100_000))
        msg = self.send("forward")
        self.assertTrue(self.plain(msg).endswith("\n[...]"))
        self.assertIn("[...]", self.html(msg))


class BrokenCharsetTests(IncomingTestCase):
    CHARSETS = ("idna", "undefined", "hex", "x-no-such-charset", "utf-8\x00x", "punycode")

    def test_broken_html_part_does_not_spoil_the_plain_text(self):
        for charset in self.CHARSETS:
            with self.subTest(charset):
                self.receive(multipart("alternative", part("Plain text"), part("<p>HTML text</p>", f'text/html; charset="{charset}"')))
                self.assertEqual(self.read()["body"], "Plain text")
                self.assertIn("> Plain text", self.plain(self.send("reply")))

    def test_part_with_a_broken_charset_is_read_as_utf8(self):
        for charset in self.CHARSETS:
            for subtype, text in (("plain", "Olá"), ("html", "<p>Olá</p>")):
                with self.subTest(charset, subtype=subtype):
                    self.receive(part(text, f'text/{subtype}; charset="{charset}"'))
                    self.assertEqual(self.read()["body"], "Olá")

    def test_slow_charset(self):
        self.receive(part("9ab" * 200_000, "text/plain; charset=punycode"))
        start = time.monotonic()
        self.read()
        self.assertLess(time.monotonic() - start, 5)

    def test_half_characters_do_not_stop_a_reply(self):
        for charset, text in (("unicode_escape", "a \\ud800 b"), ("utf-7", "a +2AA- b")):
            self.receive(part(text, f"text/plain; charset={charset}"))
            self.call("read", uid="1").encode("utf-8")
            self.send("reply")

    def test_broken_headers(self):
        for header in (
            "Subject: =?x-no-such-charset?q?Hello?=", "Subject: =?idna?q?Hello?=", "Subject: =?utf-8?b?a?=",
            "Reply-To: =?x-no-such-charset?q?Max?= <max@example.com>", "Cc: =?idna?q?Bob?= <bob@example.com>",
        ):
            with self.subTest(header):
                self.receive(part("Plain text"), headers=f"From: max@example.com\nMessage-ID: <a@example.com>\n{header}\n")
                self.assertEqual(self.read()["body"], "Plain text")
                self.assertIn("> Plain text", self.plain(self.send("reply_all")))

    def test_headers_with_raw_bytes(self):
        raw = b"From: max@example.com\nSubject: Caf\xe9\nDate: \xe9\nMessage-ID: <\xe9@example.com>\nIn-Reply-To: \xe9\n\nPlain text"
        self.receive(raw, headers="")
        self.assertEqual(self.read()["body"], "Plain text")
        json.dumps(self.mod._msg_to_summary(email.message_from_bytes(raw), "1"))
        self.assertIn("> Plain text", self.plain(self.send("reply")))

    def test_broken_attachment_name(self):
        for name in ("filename*=idna''abc", 'filename="=?x-no-such-charset?q?abc?="'):
            with self.subTest(name):
                self.receive(multipart("mixed", PLAIN, part("abc", "text/plain", f"Content-Disposition: attachment; {name}")))
                result = self.read()
                self.assertEqual(result["body"], "Cover note")
                self.assertEqual(len(result["attachments"]), 1)

    def test_broken_html_keeps_the_text_before_it(self):
        for broken in ("<![foo", "&#" + "9" * 5000 + ";"):
            with self.subTest(broken[:5]):
                self.receive(part("<p>Hello</p>" + broken + "<p>more</p>", "text/html"))
                self.assertTrue(self.read()["body"].startswith("Hello"))


if __name__ == "__main__":
    unittest.main()
