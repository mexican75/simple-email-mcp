# Changelog

## 2.3.0

### Security

- **Versions up to 2.2.0 are affected, please upgrade.** A mail attached to another mail could be taken for the text of that mail, for example when the outer mail had only HTML or when the attached mail came first. `read` then showed the attached mail as the body, and `reply`, `reply_all` and `forward` quoted it to the recipients. Attached mails and other attachments are now never used as the text.
- **Versions up to 2.2.0 are affected.** An address written inside the encoded display name of somebody in `From`, `Reply-To`, `To` or `Cc` could become a recipient of `reply` or `reply_all`. Display names are now never read as addresses.

### Changed

- Attached mails are now listed as attachments, can be saved, and are forwarded as one `.eml` file. The files inside an attached mail are no longer listed on their own.
- `reply` and `reply_all` never leave out a recipient without telling you. When an address in the original cannot be read, nothing is sent and the error names the header. When `Reply-To` has several addresses, the reply goes to all of them.
- When `Reply-To` is there but empty, or is a group without an end or without addresses, `reply` and `reply_all` send nothing and tell you. Before, the reply could go to `From` instead.
- `send` and `forward` send nothing when an address in `to`, `cc` or `bcc` cannot be read, and the error names it. Before, such an address was left out without telling you. This includes addresses without a full domain, such as `jane@localhost`.
- The original in a reply or forward is cut after 200,000 characters, with `[...]` at the end.
- `read` now returns readable text for mails that have only HTML, instead of the HTML source. The same goes for mails whose plain text only says that your program cannot show HTML. New fields: `has_html`, `html_length`, `body_from_html` and `links` (up to 30 `http`, `https` and `mailto` links found in that HTML).
- `accounts.json` is read as UTF-8 on every system. On Windows, save it as UTF-8 if it contains accents or other special characters.
- The line above a quoted mail is no longer always English with the raw `Date` header. By default it has no words: `John Doe <john@example.com>, 2026-12-10 10:03:`. Dates in replies and forwards are in local time, and a date that cannot be read is left out.
- `send`, `reply`, `reply_all` and `forward` now send plain text plus HTML (`multipart/alternative`). Without `body_html`, the HTML is made from the plain text: escaped, with paragraphs, line breaks, clickable links and the original as a quote. Set `generate_html` to `false` on an account to keep sending plain text only.
- Calendar invites now carry the HTML part too. Before, `body_html` was dropped from invites.

### Added

- `quote_line` parameter for `reply` and `reply_all`: the line above the quoted mail, in any language, with the placeholders `{name}`, `{email}`, `{date}` and `{time}`.
- `forward_header` parameter for `forward`: the block above the forwarded mail, in any language.
- `cc` and `bcc` parameters for `forward`. Before, they were ignored without telling you.
- `read` shows `reply_to`, the addresses that a reply goes to, when the mail has a `Reply-To`. When a mail has more than one `From`, `To` or `Cc`, `read` now shows the addresses of all of them.
- Optional account settings `quote_line`, `timezone` and `generate_html`, with the environment variables `EMAIL_QUOTE_LINE`, `EMAIL_TIMEZONE` and `EMAIL_GENERATE_HTML`. Configurations without them keep working. `validate_config` warns about an unknown time zone.

### Fixed

- An unknown or broken character set in a mail no longer stops `read`, `list_emails`, `search` or a reply.
- Replies carry forward the `References` of the original, up to 30, so mail programs keep long conversations together.
- `reply` and `reply_all` work when the name of a sender or recipient is the address itself (`a@example.com <a@example.com>`). Before, this could also drop the other recipients.
- Addresses with a quoted first part (`"a,b"@example.com`) and comments inside comments work in replies.
- `Support@example.com` and `support@example.com` count as two addresses, so both get the mail.
- A calendar invite without a file name is listed as `invite.ics`, so it can be saved and forwarded.
- Names with accents in `to` and `cc` no longer garble the address next to them.
- A mail that consists of a single file, such as a PDF, now lists it as an attachment, and `forward` passes it on.
- Long subjects and long recipient lists are split over several header lines, as mail servers require.
- When `body_html` is a whole HTML document, the quoted original goes inside its body instead of after its end.

## 2.2.0

### Fixed

- Attachment detection (`read`, `save_attachment`, `get_attachment`) no longer requires `Content-Disposition: attachment`. Real-world clients such as Apple Mail send file attachments as `Content-Disposition: inline` or with no `Content-Disposition` header at all, relying on a `filename`/`name` parameter instead; these are now correctly detected as attachments rather than being silently dropped.
- Body extraction now uses the same attachment classification, so a `text/plain` or `text/html` part carrying a filename is never mistaken for the message body.
- `forward` with `include_attachments` now carries inline-dispositioned file attachments through instead of silently dropping them.

### Added

- The `attachments` list returned by `read` now includes a `disposition` field (`attachment`, `inline`, or empty) per entry, so callers can distinguish inline images (e.g. signature logos) from classic attachments.

## 2.1.1

### Fixed

- Fixed `reply` and `reply_all` for Outlook messages whose display names contain unquoted commas (for example, `Doe, Jane <jane@example.com>`).
- SMTP envelope recipients are now parsed as RFC address lists instead of being split on commas, preserving quoted display names and rejecting invalid recipients before delivery.
- Constrained the MCP runtime dependency to compatible 1.x releases; MCP 2.0 removes the FastMCP import used by this server.

## 2.1.0

### Added

- Added `validate_config` action to check `accounts.json` or environment configuration without logging into IMAP/SMTP.
- Added v1-to-v2 migration notes for clients with hardcoded old tool names.

## 2.0.0

### Changed

- Replaced the many individual MCP tools with a single `email` dispatcher tool and lazy action discovery to reduce client context use.

### Added

- Added `send_as` account configuration and `SEND_AS` environment variable support for provider-authorized sender aliases.
- Added `display_name`/`from_name` and `description` account metadata. `display_name` is used in the `From` header, and `description` is returned by `list_accounts`.

### Fixed

- `reply_all` now excludes both the login address and configured sender alias from copied recipients.
- Parameterless actions such as `list_accounts` can now be executed with `params={}` while still supporting schema discovery when `params` is omitted.
