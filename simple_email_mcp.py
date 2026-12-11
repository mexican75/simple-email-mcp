#!/usr/bin/env python3
"""
MCP Server for multi-account Email (IMAP/SMTP).

A provider-agnostic email MCP server that works with any IMAP/SMTP email provider.
Supports multiple accounts, attachments (file-based and base64 inline), calendar
invites, HTML emails, and optional send confirmation gates.

Configuration via accounts.json:
{
  "send_code": "OPTIONAL_CODE",
  "accounts": [
    {
      "name": "my-account",
      "address": "me@example.com",
      "password": "app-password",
      "provider": "purelymail"
    }
  ]
}
"""

import os, json, email, imaplib, smtplib, ssl, re, time, base64, mimetypes
from contextlib import contextmanager
from datetime import timezone, tzinfo
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.base import MIMEBase
from email import encoders
from email.errors import HeaderParseError
from email.header import Header, decode_header
from email.headerregistry import HeaderRegistry
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime, formatdate, make_msgid, getaddresses, formataddr
from html import escape as html_escape
from html.parser import HTMLParser
from itertools import groupby
from typing import Optional, Dict, Any
from pathlib import Path
from zoneinfo import ZoneInfo
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("simple-email-mcp")

PROVIDER_DEFAULTS: Dict[str, Dict[str, Any]] = {
    "purelymail": {"imap_host": "imap.purelymail.com", "imap_port": 993, "smtp_host": "smtp.purelymail.com", "smtp_port": 465, "smtp_security": "ssl"},
    "domainfactory": {"imap_host": "sslin.de", "imap_port": 993, "smtp_host": "sslout.de", "smtp_port": 465, "smtp_security": "ssl"},
    "gmail": {"imap_host": "imap.gmail.com", "imap_port": 993, "smtp_host": "smtp.gmail.com", "smtp_port": 465, "smtp_security": "ssl"},
    "outlook": {"imap_host": "outlook.office365.com", "imap_port": 993, "smtp_host": "smtp.office365.com", "smtp_port": 587, "smtp_security": "starttls"},
}

_accounts: Dict[str, Dict[str, Any]] = {}
_send_code: Optional[str] = None
_sent_folder_cache: Dict[str, str] = {}

def _int_config(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default

def _bool_config(value: Any, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "no", "off")
    return bool(value)

def _load_accounts() -> None:
    global _accounts, _send_code, _sent_folder_cache
    _accounts = {}
    _send_code = None
    _sent_folder_cache = {}
    config_path = os.environ.get("ACCOUNTS_FILE", str(Path(__file__).parent / "accounts.json"))
    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8-sig") as f:
                raw = json.load(f)
        except (OSError, ValueError):  # ValueError: not JSON or not UTF-8
            return
        if not isinstance(raw, dict):
            return
        code = raw.get("send_code", "")
        _send_code = code if code else None
        for acct in raw.get("accounts", []):
            if not isinstance(acct, dict) or not all(acct.get(field) for field in ("name", "address", "password")):
                continue
            name = acct["name"]
            provider = acct.get("provider", "")
            defaults = PROVIDER_DEFAULTS.get(provider, {})
            smtp_port = _int_config(acct.get("smtp_port", defaults.get("smtp_port", 465)), 465)
            smtp_security = acct.get("smtp_security", defaults.get("smtp_security", "starttls" if smtp_port == 587 else "ssl"))
            address = acct["address"]
            _accounts[name] = {
                "address": address, "password": acct["password"],
                "send_as": acct.get("send_as") or address,
                "display_name": acct.get("display_name") or acct.get("from_name") or "",
                "description": acct.get("description") or "",
                "timezone": acct.get("timezone") or "",
                "quote_line": acct.get("quote_line") or "",
                "generate_html": _bool_config(acct.get("generate_html"), True),
                "imap_host": acct.get("imap_host", defaults.get("imap_host", "imap.example.com")),
                "imap_port": _int_config(acct.get("imap_port", defaults.get("imap_port", 993)), 993),
                "smtp_host": acct.get("smtp_host", defaults.get("smtp_host", "smtp.example.com")),
                "smtp_port": smtp_port,
                "smtp_security": smtp_security,
            }
        return
    _send_code = os.environ.get("SEND_CODE") or None
    addr = os.environ.get("EMAIL_ADDRESS", "")
    pwd = os.environ.get("EMAIL_PASSWORD", "")
    if addr and pwd:
        smtp_port = _int_config(os.environ.get("SMTP_PORT", "465"), 465)
        _accounts["default"] = {
            "address": addr, "password": pwd,
            "send_as": os.environ.get("SEND_AS", addr),
            "display_name": os.environ.get("EMAIL_DISPLAY_NAME", ""),
            "description": os.environ.get("EMAIL_DESCRIPTION", ""),
            "timezone": os.environ.get("EMAIL_TIMEZONE", ""),
            "quote_line": os.environ.get("EMAIL_QUOTE_LINE", ""),
            "generate_html": _bool_config(os.environ.get("EMAIL_GENERATE_HTML"), True),
            "imap_host": os.environ.get("IMAP_HOST", "imap.example.com"),
            "imap_port": _int_config(os.environ.get("IMAP_PORT", "993"), 993),
            "smtp_host": os.environ.get("SMTP_HOST", "smtp.example.com"),
            "smtp_port": smtp_port,
            "smtp_security": os.environ.get("SMTP_SECURITY", "starttls" if smtp_port == 587 else "ssl"),
        }

_load_accounts()

def _refresh_runtime_config() -> None:
    _load_accounts()

def _check_confirmation_code(confirmation_code: Optional[str]) -> Optional[str]:
    _refresh_runtime_config()
    if _send_code:
        if not confirmation_code:
            return "BLOCKED: A confirmation code is required. Show the draft to the user and ask for their code."
        if confirmation_code.strip() != _send_code.strip():
            return "BLOCKED: Invalid confirmation code. The email was NOT sent."
    return None

def _looks_like_email(value: str) -> bool:
    _, addr = parseaddr(value or "")
    return bool(addr and "@" in addr and "." in addr.rsplit("@", 1)[-1])

def _coerce_port(value: Any, field: str, account_label: str, errors: list[str]) -> Optional[int]:
    try:
        port = int(value)
    except (TypeError, ValueError):
        errors.append(f"{account_label}: {field} must be an integer.")
        return None
    if not 1 <= port <= 65535:
        errors.append(f"{account_label}: {field} must be between 1 and 65535.")
        return None
    return port

def _validate_account_record(acct: Dict[str, Any], index: int, seen_names: set[str], errors: list[str], warnings: list[str]) -> Optional[dict]:
    label = f"accounts[{index}]"
    if not isinstance(acct, dict):
        errors.append(f"{label}: account must be an object.")
        return None

    name = str(acct.get("name", "")).strip()
    account_label = name or label
    if not name:
        errors.append(f"{label}: missing required field 'name'.")
    elif name.lower() in seen_names:
        errors.append(f"{account_label}: duplicate account name.")
    else:
        seen_names.add(name.lower())

    address = str(acct.get("address", "")).strip()
    if not address:
        errors.append(f"{account_label}: missing required field 'address'.")
    elif not _looks_like_email(address):
        errors.append(f"{account_label}: address does not look like an email address.")

    if not str(acct.get("password", "")).strip():
        errors.append(f"{account_label}: missing required field 'password'.")

    send_as = str(acct.get("send_as") or address).strip()
    if send_as and not _looks_like_email(send_as):
        errors.append(f"{account_label}: send_as does not look like an email address.")

    provider = str(acct.get("provider", "")).strip()
    defaults = PROVIDER_DEFAULTS.get(provider, {})
    if provider and provider not in PROVIDER_DEFAULTS:
        warnings.append(f"{account_label}: unknown provider '{provider}', using explicit host/port values or placeholders.")

    imap_host = str(acct.get("imap_host", defaults.get("imap_host", "imap.example.com"))).strip()
    smtp_host = str(acct.get("smtp_host", defaults.get("smtp_host", "smtp.example.com"))).strip()
    if not imap_host:
        errors.append(f"{account_label}: imap_host is empty.")
    if not smtp_host:
        errors.append(f"{account_label}: smtp_host is empty.")
    if not provider and imap_host == "imap.example.com":
        warnings.append(f"{account_label}: no provider or imap_host configured; IMAP will use placeholder host.")
    if not provider and smtp_host == "smtp.example.com":
        warnings.append(f"{account_label}: no provider or smtp_host configured; SMTP will use placeholder host.")

    imap_port = _coerce_port(acct.get("imap_port", defaults.get("imap_port", 993)), "imap_port", account_label, errors)
    smtp_port = _coerce_port(acct.get("smtp_port", defaults.get("smtp_port", 465)), "smtp_port", account_label, errors)

    smtp_security = str(acct.get("smtp_security", defaults.get("smtp_security", "starttls" if smtp_port == 587 else "ssl"))).strip().lower()
    if smtp_security not in {"ssl", "starttls"}:
        errors.append(f"{account_label}: smtp_security must be 'ssl' or 'starttls'.")

    summary = {
        "name": name,
        "address": address,
        "send_as": send_as or address,
        "provider": provider or None,
        "imap_host": imap_host,
        "imap_port": imap_port,
        "smtp_host": smtp_host,
        "smtp_port": smtp_port,
        "smtp_security": smtp_security,
        "password_configured": bool(str(acct.get("password", "")).strip()),
    }
    if acct.get("display_name") or acct.get("from_name"):
        summary["display_name"] = acct.get("display_name") or acct.get("from_name")
    if acct.get("description"):
        summary["description"] = acct.get("description")
    if acct.get("timezone"):
        summary["timezone"] = acct["timezone"]
        if _account_timezone(acct) is None:
            warnings.append(f"{account_label}: timezone '{acct['timezone']}' is unknown or time zone data is missing; using this computer's local time.")
    return summary

def _validate_config() -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    config_path = os.environ.get("ACCOUNTS_FILE", str(Path(__file__).parent / "accounts.json"))

    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8-sig") as f:
                raw = json.load(f)
        except UnicodeDecodeError as e:
            return {"ok": False, "source": "accounts_file", "config_path": config_path, "errors": [f"Config file is not saved as UTF-8: {e}"], "warnings": [], "accounts": []}
        except json.JSONDecodeError as e:
            return {"ok": False, "source": "accounts_file", "config_path": config_path, "errors": [f"Invalid JSON: {e}"], "warnings": [], "accounts": []}
        except OSError as e:
            return {"ok": False, "source": "accounts_file", "config_path": config_path, "errors": [f"Could not read config file: {e}"], "warnings": [], "accounts": []}

        if not isinstance(raw, dict):
            return {"ok": False, "source": "accounts_file", "config_path": config_path, "errors": ["Config root must be an object."], "warnings": [], "accounts": []}

        raw_accounts = raw.get("accounts", [])
        if not isinstance(raw_accounts, list):
            errors.append("'accounts' must be a list.")
            raw_accounts = []
        if not raw_accounts:
            errors.append("No accounts configured.")

        seen_names: set[str] = set()
        accounts = []
        for index, acct in enumerate(raw_accounts):
            summary = _validate_account_record(acct, index, seen_names, errors, warnings)
            if summary:
                accounts.append(summary)

        return {
            "ok": not errors,
            "source": "accounts_file",
            "config_path": config_path,
            "send_code_configured": bool(raw.get("send_code")),
            "accounts": accounts,
            "errors": errors,
            "warnings": warnings,
        }

    addr = os.environ.get("EMAIL_ADDRESS", "")
    pwd = os.environ.get("EMAIL_PASSWORD", "")
    smtp_port = os.environ.get("SMTP_PORT", "465")
    env_account = {
        "name": "default",
        "address": addr,
        "password": pwd,
        "send_as": os.environ.get("SEND_AS", addr),
        "display_name": os.environ.get("EMAIL_DISPLAY_NAME", ""),
        "description": os.environ.get("EMAIL_DESCRIPTION", ""),
        "timezone": os.environ.get("EMAIL_TIMEZONE", ""),
        "imap_host": os.environ.get("IMAP_HOST", "imap.example.com"),
        "imap_port": os.environ.get("IMAP_PORT", "993"),
        "smtp_host": os.environ.get("SMTP_HOST", "smtp.example.com"),
        "smtp_port": smtp_port,
        "smtp_security": os.environ.get("SMTP_SECURITY", "starttls" if smtp_port == "587" else "ssl"),
    }
    if not addr and not pwd:
        errors.append("No accounts.json found and EMAIL_ADDRESS/EMAIL_PASSWORD are not configured.")

    seen_names: set[str] = set()
    summary = _validate_account_record(env_account, 0, seen_names, errors, warnings)
    return {
        "ok": not errors,
        "source": "environment",
        "config_path": config_path,
        "send_code_configured": bool(os.environ.get("SEND_CODE")),
        "accounts": [summary] if summary else [],
        "errors": errors,
        "warnings": warnings,
    }

def _resolve_account(account: Optional[str]) -> Dict[str, Any]:
    _refresh_runtime_config()
    if not _accounts:
        raise RuntimeError("No email accounts configured.")
    if not account:
        if len(_accounts) == 1:
            return next(iter(_accounts.values()))
        available = ", ".join(f"'{n}' ({c['address']})" for n, c in _accounts.items())
        raise ValueError(f"Multiple accounts configured. You must specify which one: {available}")
    key = account.lower().strip()
    for name, cfg in _accounts.items():
        if key == name.lower() or key == cfg["address"].lower():
            return cfg
    partial_matches = []
    for name, cfg in _accounts.items():
        if key in name.lower() or key in cfg["address"].lower():
            partial_matches.append((name, cfg))
    if len(partial_matches) == 1:
        return partial_matches[0][1]
    if len(partial_matches) > 1:
        available = ", ".join(f"'{name}' ({cfg['address']})" for name, cfg in partial_matches)
        raise ValueError(f"Account '{account}' is ambiguous. Matches: {available}")
    available = ", ".join(f"'{n}'" for n in _accounts)
    raise ValueError(f"Account '{account}' not found. Available: {available}")

def _imap_connect(acct: Dict[str, Any]) -> imaplib.IMAP4_SSL:
    ctx = ssl.create_default_context()
    conn = imaplib.IMAP4_SSL(acct["imap_host"], acct["imap_port"], ssl_context=ctx)
    conn.login(acct["address"], acct["password"])
    return conn

@contextmanager
def _imap_session(acct: Dict[str, Any], folder: Optional[str] = None, readonly: bool = True):
    last_err = None
    for attempt in range(3):
        try:
            conn = _imap_connect(acct)
            if folder:
                status, data = conn.select(folder, readonly=readonly)
                if status != "OK":
                    detail = ""
                    if data and data[0]:
                        detail = data[0].decode("utf-8", errors="replace") if isinstance(data[0], bytes) else str(data[0])
                    raise RuntimeError(f"Could not select folder '{folder}'" + (f": {detail}" if detail else ""))
            break
        except Exception as e:
            last_err = e
            if attempt < 2:
                time.sleep(1 * (attempt + 1))
    else:
        raise last_err
    try:
        yield conn
    finally:
        try:
            conn.logout()
        except Exception:
            pass

def _decode_imap_utf7(s: str) -> str:
    result = []
    i = 0
    while i < len(s):
        if s[i] == '&':
            j = s.index('-', i + 1) if '-' in s[i + 1:] else len(s)
            if j == i + 1:
                result.append('&')
            else:
                encoded = s[i + 1:j].replace(',', '/')
                encoded += '=' * (4 - len(encoded) % 4) if len(encoded) % 4 else ''
                try:
                    result.append(base64.b64decode(encoded).decode('utf-16-be'))
                except Exception:
                    result.append(s[i:j + 1])
            i = j + 1
        else:
            result.append(s[i])
            i += 1
    return ''.join(result)

_IMAP_LIST_RE = re.compile(r'\((?P<flags>[^)]*)\)\s+"(?P<delim>[^"]+)"\s+(?P<name>.+)')

def _parse_imap_list_response(raw_list: list) -> list[dict]:
    folders = []
    for item in raw_list:
        if not isinstance(item, bytes):
            continue
        line = item.decode("utf-8", errors="replace")
        m = _IMAP_LIST_RE.match(line)
        if m:
            raw_name = m.group("name").strip().strip('"')
            folders.append({"name": _decode_imap_utf7(raw_name), "raw_name": raw_name, "delimiter": m.group("delim"), "flags": m.group("flags")})
        else:
            parts = line.rsplit(None, 1)
            if parts:
                raw_name = parts[-1].strip('"')
                folders.append({"name": _decode_imap_utf7(raw_name), "raw_name": raw_name, "delimiter": ".", "flags": ""})
    return folders

def _decode_bytes(data: bytes, charset: Optional[str]) -> str:
    """Bytes to text. A charset that is unknown or cannot decode them counts as UTF-8."""
    if not charset or charset.lower() == "punycode":  # punycode is for host names and takes minutes on a long text
        charset = "utf-8"
    try:
        text = data.decode(charset, errors="replace")
    except (LookupError, ValueError):
        text = data.decode("utf-8", errors="replace")
    return text.encode("utf-8", errors="replace").decode("utf-8")  # some charsets give half characters, which cannot be sent

def _decode_header_value(value: Any) -> str:
    if not value:
        return ""
    try:
        parts = decode_header(value)
    except HeaderParseError:
        return str(value)
    return " ".join(_decode_bytes(part, charset) if isinstance(part, bytes) else part for part, charset in parts)

class _Mail(Message):
    """A received mail. An attached mail in base64 or quoted-printable stays one file, because Python would read it without decoding it."""

    def get_content_maintype(self):
        encoded = str(self.get("Content-Transfer-Encoding", "")).lower() in ("base64", "quoted-printable")
        return "application" if encoded and self.get_content_type().startswith("message/") else super().get_content_maintype()

def _part_filename(part: Message) -> Optional[str]:
    """The file name of a part, or None when it has none. A calendar invite always has one."""
    try:
        name = part.get_filename()
    except ValueError:  # the name has a broken charset
        return "(unnamed)"
    if name is None:
        return "invite.ics" if part.get_content_type() == "text/calendar" else None
    return _decode_header_value(name) or "(unnamed)"

def _is_attachment_part(part: Message) -> bool:
    """Attached mails, and everything marked as an attachment or with a file name."""
    return (
        part.get_content_type().startswith("message/")
        or "attachment" in str(part.get("Content-Disposition", "")).lower()
        or _part_filename(part) is not None
    )

def _walk(part: Message, attached: bool = False):
    """Every part of a mail, with whether it is an attachment. An attached mail is one part, nobody looks inside."""
    attached = attached or _is_attachment_part(part)
    if part.get_content_maintype() == "multipart" and part.is_multipart():
        yield part, False
        for child in part.get_payload():
            yield from _walk(child, attached)
    else:
        yield part, attached

def _attachment_bytes(part: Message) -> bytes:
    """The content of an attachment. For an attached mail that is the whole mail."""
    if part.is_multipart():
        return b"".join(inner.as_bytes() for inner in part.get_payload())
    return part.get_payload(decode=True) or b""

def _as_file(part: Message) -> Message:
    """A part that cannot be forwarded as it is, such as an attached mail, as a normal attachment."""
    fallback = "message.eml" if part.get_content_type() in ("message/rfc822", "message/global") else "attachment"
    file = MIMEBase("application", "octet-stream")
    file.set_payload(_attachment_bytes(part))
    encoders.encode_base64(file)
    file.add_header("Content-Disposition", "attachment", filename=" ".join((_part_filename(part) or fallback).split()))
    return file

_HTML_BLOCK_TAGS = {"p", "div", "tr", "li", "ul", "ol", "table", "blockquote", "pre", "section", "article", "h1", "h2", "h3", "h4", "h5", "h6"}
_HTML_SKIP_TAGS = {"script", "style", "head"}
# The complete plain text, when a program sends the real mail only as HTML.
_HTML_PLACEHOLDER_RE = re.compile("|".join((
    r"your e?-?mail (client|program|reader|app|software|viewer) (does not|doesn.?t|cannot|can.?t) (support|display|show|read) html( e?-?mails?| messages?)?(, please use another one)?",
    r"this is an html (e?-?mail|message)",
    r"this (e?-?mail|message) (is|was sent) in html( format)?",
    r"to (view|read|see) (this|the) (e?-?mail|message|e?-?mail message),? (please use an html[ -]compatible e?-?mail viewer|open it in a program that understands html)",
    r"please (view|read|open) this (e?-?mail|message) (in|with) an html[ -](capable|compatible|enabled) (e?-?mail )?(client|program|reader|viewer)",
    r"please enable html to (view|read|see|display) this (e?-?mail|message)",
    r"(ihr|dein) e?-?mail-?(programm|client) (unterstützt|kann) (leider )?keine? html(-e?-?mails|-nachrichten)?( anzeigen)?",
    r"diese (e?-?mail|nachricht) ist im html-?format",
    r"(su|tu) (cliente|programa|lector) de (correo|e?-?mail)( electrónico)? no (soporta|admite|permite|puede (ver|leer|mostrar)) ((mensajes|correos) )?(en )?(formato )?html",
    r"este (correo|mensaje)( electrónico)? está en (formato )?html",
)), re.IGNORECASE)
_MAX_LINKS = 30
_MAX_LINK_CHARS = 2000
_MAX_HTML_CHARS = 1_000_000  # read from an HTML mail
_MAX_QUOTE_CHARS = 200_000  # of the original in a reply or forward
_MAX_QUOTE_HTML_CHARS = 1_000_000
_LINK_RE = re.compile(r"https?://([^\s/?#@\\]+@)?(\w[\w.-]*|\[[0-9a-f:.]+\])(:\d*)?([/?#].*)?|mailto:.+", re.IGNORECASE)

def _is_link(url: str) -> bool:
    """A web address with a host, or a mail address, without control characters or other invisible ones."""
    return len(url) <= _MAX_LINK_CHARS and url.isprintable() and _LINK_RE.fullmatch(url) is not None

# Whitespace inside <pre> is kept: it passes the cleanup of the other text as private characters.
_PRE_HIDE = str.maketrans(" \t\n", "\ue000\ue001\ue002", "\r")
_PRE_SHOW = str.maketrans("\ue000\ue001\ue002", " \t\n")

class _HTMLToText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.links: list[dict] = []
        self._skip = self._pre = 0
        self._href: Optional[str] = None
        self._link_text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in _HTML_SKIP_TAGS:
            self._skip += 1
        elif tag in _HTML_BLOCK_TAGS or tag in ("br", "hr"):
            self.out.append("\n")
        elif tag in ("td", "th"):
            self.out.append(" ")
        if tag == "pre":
            self._pre += 1
        elif tag == "li":
            self.out.append("- ")
        elif tag == "a" and not self._skip:
            self._href = (dict(attrs).get("href") or "").strip()
            self._link_text = []

    def handle_endtag(self, tag):
        if tag in _HTML_SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
        elif tag in _HTML_BLOCK_TAGS:
            self.out.append("\n")
            if tag == "pre":
                self._pre = max(0, self._pre - 1)
        elif tag == "a" and self._href is not None:
            href, text = self._href, " ".join("".join(self._link_text).split())
            self._href = None
            if _is_link(href):
                self.out.append(href if not text else ("" if text == href else f" ({href})"))
                self.links.append({"url": href} if text in ("", href) else {"text": text[:80], "url": href})

    def handle_data(self, data):
        if self._skip:
            return
        self.out.append(data.translate(_PRE_HIDE) if self._pre else re.sub(r"\s+", " ", data))
        if self._href is not None:
            self._link_text.append(data)

def _html_to_text(html: str) -> tuple[str, list[dict]]:
    parser = _HTMLToText()
    html = re.sub(r"(<\w[^<>]*)data:image/[\w.+-]+;base64,[\w+/=\s]+", r"\1", html)  # pictures inside a tag
    try:
        parser.feed(html[:_MAX_HTML_CHARS])
        # What is left now is the last text, or a tag that never ends. Closing a long one of those can take minutes.
        if len(parser.rawdata) < 1000 or "<" not in parser.rawdata:
            parser.close()
    except (AssertionError, ValueError):  # HTML the parser cannot handle: keep the text before it
        pass
    text = "\n".join(line.strip() for line in "".join(parser.out).split("\n"))
    seen: set[str] = set()
    links = [l for l in parser.links if not (l["url"] in seen or seen.add(l["url"]))]
    text = re.sub(r"\n{3,}", "\n\n", text).strip().translate(_PRE_SHOW)
    return text if len(html) <= _MAX_HTML_CHARS else text + "\n[...]", links

def _decode_part(part: email.message.Message) -> str:
    return _decode_bytes(part.get_payload(decode=True) or b"", part.get_content_charset())

def _find_body(part: Message) -> list[tuple[str, str]]:
    """The texts of a mail in order, each as plain text and as HTML. Attachments, and everything inside them, are left out."""
    kind = part.get_content_type()
    if _is_attachment_part(part):
        return []
    if not part.is_multipart():
        text = _decode_part(part) if kind in ("text/plain", "text/html") else ""
        return [] if not text.strip() else [(text, "")] if kind == "text/plain" else [("", text)]
    children = part.get_payload()
    if kind == "multipart/related":  # one text with its pictures
        start = str(part.get_param("start", "")).strip()
        children = [c for c in children if start and str(c.get("Content-ID", "")).strip() == start][:1] or children[:1]
    found = [texts for texts in map(_find_body, children) if texts]
    if kind == "multipart/alternative" and found:  # the same text in several formats
        plain = next((texts for texts in found if all(p for p, _ in texts)), [])
        html = next((texts for texts in found if any(h for _, h in texts)), [])
        return [("\n\n".join(p for p, _ in plain), "\n".join(h or _text_to_html(p) for p, h in html))]
    return [text for texts in found for text in texts]

def _extract_body_info(msg: email.message.Message) -> dict:
    texts, links, html_length, from_html = [], [], 0, False
    for text, html in _find_body(msg):
        # HTML is used when there is no plain text, or only one that says the program cannot show HTML.
        if html and (not text or _HTML_PLACEHOLDER_RE.fullmatch(" ".join(text.split()).rstrip(".! "))):
            text, found = _html_to_text(html)
            links += found
            from_html = True
        html_length += len(html)
        texts.append(text)
    body = "\n\n".join(texts)
    if not msg.is_multipart() and not _is_attachment_part(msg) and msg.get_content_type() not in ("text/plain", "text/html"):
        body = "(The text of this mail could not be read.)"
    return {"body": body, "html_length": html_length, "from_html": from_html, "links": links}

def _extract_body(msg: email.message.Message) -> str:
    """The text to quote in a reply or forward. A very long one is cut."""
    body = _extract_body_info(msg)["body"]
    return body if len(body) <= _MAX_QUOTE_CHARS else body[:_MAX_QUOTE_CHARS] + "\n[...]"

def _list_attachments(msg: email.message.Message) -> list[dict]:
    attachments = []
    for idx, (part, attached) in enumerate(_walk(msg)):
        if not attached:
            continue
        disp = str(part.get("Content-Disposition", "")).lower()
        disposition = "attachment" if "attachment" in disp else ("inline" if "inline" in disp else "")
        filename = _part_filename(part)
        try:
            size = len(_attachment_bytes(part))
        except Exception:  # a damaged attachment must not hide the others
            size = None
        attachments.append({"index": idx, "filename": filename or "(unnamed)", "size_bytes": size, "content_type": part.get_content_type(), "disposition": disposition})
    return attachments

def _msg_to_summary(msg: email.message.Message, uid: str) -> dict:
    date_str = str(msg.get("Date", ""))
    try:
        date_formatted = parsedate_to_datetime(date_str).strftime("%Y-%m-%d %H:%M")
    except Exception:
        date_formatted = date_str
    # list_emails/search only fetch RFC822.HEADER, so parts can't be walked here;
    # fall back to the top-level Content-Type as a heuristic.
    has_attachments = msg.get_content_type() in ("multipart/mixed", "multipart/related")
    return {"uid": uid, "from": _decode_header_value(msg.get("From")), "to": _decode_header_value(msg.get("To")), "subject": _decode_header_value(msg.get("Subject")), "date": date_formatted, "has_attachments": has_attachments}

def _find_sent_folder(conn: imaplib.IMAP4_SSL, acct: Dict[str, Any]) -> str:
    cache_key = acct["address"]
    if cache_key in _sent_folder_cache:
        return _sent_folder_cache[cache_key]
    try:
        status, folder_list = conn.list()
        if status == "OK" and folder_list:
            parsed = _parse_imap_list_response(folder_list)
            for f in parsed:
                if "\\sent" in f["flags"].lower():
                    _sent_folder_cache[cache_key] = f["raw_name"]
                    return f["raw_name"]
            for f in parsed:
                if f["raw_name"].lower() in ("sent", "inbox.sent", "sent items", "sent messages"):
                    _sent_folder_cache[cache_key] = f["raw_name"]
                    return f["raw_name"]
    except Exception:
        pass
    return "Sent"

def _save_to_sent(acct: Dict[str, Any], mime_message: str) -> Optional[str]:
    """Returns a warning string on failure, None on success."""
    try:
        with _imap_session(acct) as conn:
            sent_folder = _find_sent_folder(conn, acct)
            date_time = imaplib.Time2Internaldate(time.time())
            status, response = conn.append(sent_folder, "\\Seen", date_time, mime_message.encode("utf-8"))
            if status != "OK":
                return f"Email sent, but failed to save to Sent folder ({status})"
    except Exception as e:
        return f"Email sent, but failed to save to Sent folder ({e})"
    return None

def _smtp_send(acct: Dict[str, Any], sender: str, recipients: list[str], mime_str: str) -> None:
    ctx = ssl.create_default_context()
    if acct.get("smtp_security") == "starttls":
        with smtplib.SMTP(acct["smtp_host"], acct["smtp_port"]) as server:
            server.starttls(context=ctx)
            server.login(acct["address"], acct["password"])
            server.sendmail(sender, recipients, mime_str)
    else:
        with smtplib.SMTP_SSL(acct["smtp_host"], acct["smtp_port"], context=ctx) as server:
            server.login(acct["address"], acct["password"])
            server.sendmail(sender, recipients, mime_str)

# ─── Outgoing format: quote line, forward header, HTML part ──────────────────

def _account_timezone(acct: Dict[str, Any]) -> Optional[tzinfo]:
    """The account's time zone. None means this computer's local time: not set, unknown name, or no tz data."""
    try:
        return ZoneInfo(acct["timezone"]) if acct.get("timezone") else None
    except Exception:
        return None

def _clean_header(value: Any) -> str:
    """Decode a header and put it on one line."""
    return " ".join(_decode_header_value(value).split())

def _split_sender(header: Any) -> tuple[str, str]:
    """Split a From header into (display name, address). The name is empty when there is none."""
    value = " ".join(str(header or "").split())
    match = re.match(r'((?:"(?:[^"\\]|\\.)*"|[^"<])*)<([^<>]+)>', value)  # a "<" inside quotes belongs to the name
    name, addr = (match.group(1), match.group(2)) if match else parseaddr(value)
    name, addr = _clean_header(name).strip('"\' ').replace('\\"', '"'), addr.strip() or value
    return ("" if name.lower() == addr.lower() else name), addr

def _original_fields(orig: Message, acct: Dict[str, Any], fallback_sender: str = "") -> Dict[str, str]:
    """What a quote_line or forward_header can show about the original mail."""
    name, addr = _split_sender(orig.get("From") or fallback_sender)
    try:
        when = parsedate_to_datetime(orig.get("Date"))
        # A date without a zone is UTC.
        when = (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).astimezone(_account_timezone(acct))
        date, clock = f"{when:%Y-%m-%d}", f"{when:%H:%M}"
    except Exception:
        date = clock = ""
    return {
        "name": name or addr, "email": addr, "from_name": name or addr, "from_email": addr,
        "sender": f"{name} <{addr}>" if name else addr, "date": date, "time": clock,
        "subject": _clean_header(orig.get("Subject")), "to": _clean_header(orig.get("To")),
    }

_PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")

def _fill(template: str, fields: Dict[str, str]) -> str:
    """Replace known {placeholders} once. Unknown ones and stray braces stay as they are."""
    return _PLACEHOLDER_RE.sub(lambda m: fields.get(m.group(1), m.group()), template)

def _quote_line(template: Any, fields: Dict[str, str]) -> str:
    """The line above a quoted original: the template on one line, or a neutral line without words."""
    template = " ".join(str(template or "").split())
    date_missing = not fields["date"] and ("{date}" in template or "{time}" in template)
    if not template or date_missing:
        template = "{sender}, {date} {time}:" if fields["date"] else "{sender}:"
    return _fill(template, fields)

_FORWARD_HEADER = "---------- Forwarded message ----------\nFrom: {sender}\nDate: {date} {time}\nSubject: {subject}\nTo: {to}"

def _forward_header(template: Any, fields: Dict[str, str]) -> str:
    """The block above a forwarded original. Lines that would show only missing values are left out."""
    lines = str(template or _FORWARD_HEADER).splitlines()
    names = [_PLACEHOLDER_RE.findall(line) for line in lines]
    return "\n".join(_fill(line, fields) for line, used in zip(lines, names) if not used or any(fields.get(n, n) for n in used))

def _quote_body(body: str, quote_line: str) -> str:
    quoted = "\n".join(f"> {line}" for line in body.splitlines())
    return f"{quote_line}\n{quoted}"

_URL_RE = re.compile(r"https?://\w[^\s<>\"]*", re.IGNORECASE)
_MAX_QUOTE_DEPTH = 10

def _trim_url(url: str) -> str:
    """Drop sentence punctuation that follows a link, and a closing bracket the link did not open."""
    end, extra_closing = len(url), url.count(")") - url.count("(")
    while end and (url[end - 1] in ".,;:!?'" or (url[end - 1] == ")" and extra_closing > 0)):
        if url[end - 1] == ")":
            extra_closing -= 1
        end -= 1
    return url[:end]

def _escape_text(text: str) -> str:
    escaped = html_escape(text.expandtabs(4))
    return re.sub(r" {2,}", lambda m: "&nbsp;" * (len(m.group()) - 1) + " ", escaped)

def _line_to_html(line: str) -> str:
    out, pos = [], 0
    for match in _URL_RE.finditer(line):
        url = _trim_url(match.group())
        if not _is_link(url):
            continue
        out.append(_escape_text(line[pos:match.start()]))
        out.append(f'<a href="{html_escape(url)}">{html_escape(url)}</a>')
        pos = match.start() + len(url)
    out.append(_escape_text(line[pos:]))
    return "".join(out)

def _text_to_html(text: str) -> str:
    """Plain text to simple HTML: blank lines separate paragraphs, line breaks stay, links are clickable."""
    lines = [line.rstrip() for line in text.splitlines()]
    return "\n".join(
        '<p dir="auto">' + "<br>\n".join(_line_to_html(line) for line in group) + "</p>"
        for has_text, group in groupby(lines, key=bool) if has_text
    )

def _blockquote(inner_html: str) -> str:
    return f'<blockquote type="cite" style="margin:0 0 0 0.8ex;border-left:1px solid #ccc;padding-left:1ex">\n{inner_html}\n</blockquote>'

def _quoted_text_to_html(text: str, depth: int = 0) -> str:
    """HTML for the plain text of an original mail. Lines it already quoted with '>' become nested quotes."""
    out = []
    for is_quote, group in groupby(text.splitlines(), key=lambda line: line.startswith(">")):
        if is_quote and depth < _MAX_QUOTE_DEPTH:
            inner = "\n".join(re.sub(r"^> ?", "", line) for line in group)
            out.append(_blockquote(_quoted_text_to_html(inner, depth + 1)))
        else:
            out.append(_text_to_html("\n".join(group)))
    return "\n".join(block for block in out if block)

def _original_to_html(text: str) -> str:
    """The original mail as HTML. When its quotes or characters make that far too long, it stays plain lines."""
    html = _quoted_text_to_html(text)
    return html if len(html) <= _MAX_QUOTE_HTML_CHARS else f'<pre style="white-space:pre-wrap">{html_escape(text, quote=False)}</pre>'

def _html_document(inner_html: str) -> str:
    return f'<!DOCTYPE html>\n<html>\n<head><meta charset="utf-8"></head>\n<body>\n{inner_html}\n</body>\n</html>\n'

def _html_with_original(acct: Dict[str, Any], body: str, body_html: Optional[str], intro: str, original: str) -> Optional[str]:
    """HTML part for a reply or forward: our text, the intro line(s), then the original as a quote."""
    if not body_html and not acct.get("generate_html", True):
        return None
    quote = f"{_text_to_html(intro)}\n{_blockquote(_original_to_html(original))}"
    if body_html:
        # In a whole HTML document the quote goes before the last </body>, else at the end.
        ends = list(re.finditer(r"</body\s*>", body_html, re.IGNORECASE)) or list(re.finditer(r"</html\s*>", body_html, re.IGNORECASE))
        end = ends[-1].start() if ends else len(body_html)
        return f"{body_html[:end]}<br><br>{quote}{body_html[end:]}"
    return _html_document(f"{_text_to_html(body)}\n{quote}".lstrip("\n"))

# What can hold a comma, or even an address, and still is only a name: quotes, comments and encoded words.
_NAME_RE = re.compile(r'"(?:[^"\\]|\\.)*"|\((?:[^()\\]|\\.)*\)|=\?[^?\s]*\?[^?\s]*\?[^?\s]*\?=|\\.')
_ADDRESS_ENTRY_RE = re.compile(rf"((?:{_NAME_RE.pattern}|<[^<>]*>|[^,;:])*)([,;:]|$)")
_ADDRESS_RE = re.compile(r"""(?:[\w!#$%&'*+/=?^`{|}~.-]+|"(?:[^"\\]|\\.)+")@[\w-]+(?:\.[\w-]+)+""", re.ASCII)

def _is_address(value: str) -> bool:
    return bool(_ADDRESS_RE.fullmatch(value)) and "=?" not in value  # never from an encoded word

def _address_key(address: str) -> str:
    """Only the domain is the same in upper and lower case."""
    local, _, domain = address.rpartition("@")
    return f"{local}@{domain.lower()}"

def _read_addresses(value: Any, open_group: bool = False) -> list[str]:
    """The addresses in a field such as To. Raises ValueError with the entry that cannot be read, so that nobody is left out unnoticed.

    Takes a header as it is, not decoded: an encoded name may contain ", other@example.com", which is not a recipient.
    ``open_group`` accepts a group without its end, such as "Team: a@example.com".
    """
    value = " ".join(str(value or "").split())
    if len(value) <= 2000:  # Python's parser takes very long for a long hostile value
        try:
            # It would decode encoded words, so it gets "=?" as the name instead.
            field = HeaderRegistry()("To", _NAME_RE.sub(lambda m: '"=?"' if "=?" in m.group() else m.group(), value))
            addresses = [a.addr_spec for a in field.addresses]
            if not field.defects and all(map(_is_address, addresses)):
                return addresses
        except Exception:  # it fails on some invalid values
            pass
    # Not valid, but common: names with an unquoted comma or an unquoted address, and semicolons between addresses.
    addresses = []
    name_start, groups = "", 0  # name_start is Doe in: Doe, Jane <jane@example.com>
    for entry, separator in _ADDRESS_ENTRY_RE.findall(value):
        plain = _NAME_RE.sub(" ", entry).strip()
        if separator == ":":  # a group starts
            if name_start or "@" in plain:
                raise ValueError(name_start or entry)
            groups += 1
        elif entry.strip():
            match = re.fullmatch(r"[^<>]*<([^<>]*)>", plain)
            address = match.group(1).strip() if match else plain
            if "<" not in plain and "@" not in _decode_header_value(entry):
                name_start = entry
            elif (name_start and not match) or not _is_address(address):
                raise ValueError(name_start or entry)
            else:
                name_start = ""
                addresses.append(address)
        if name_start and separator != ",":
            raise ValueError(name_start)
        if separator == ";":
            groups = max(0, groups - 1)
    if groups and not open_group:
        raise ValueError(value)
    return addresses

def _parse_address_list(*fields: Optional[str]) -> list[str]:
    """The addresses in some fields, each one once. Raises ValueError like _read_addresses."""
    addresses: Dict[str, str] = {}
    for field in fields:
        for address in _read_addresses(field):
            addresses.setdefault(_address_key(address), address)
    return list(addresses.values())

def _header_addresses(msg: Message, *headers: str) -> list[str]:
    """The addresses in some headers of a received mail, each one once. Raises ValueError when one cannot be read."""
    addresses: Dict[str, str] = {}
    for header in headers:
        for value in msg.get_all(header, []):
            try:
                found = _read_addresses(value, open_group=header != "Reply-To")
                if not found and header == "Reply-To":
                    raise ValueError(value)
            except ValueError as e:
                raise ValueError(f"Cannot read an address in the {header} header of the original: {str(e).strip()[:100] or '(empty)'}. Nothing was sent. Use send with explicit addresses.") from None
            for address in found:
                addresses.setdefault(_address_key(address), address)
    return list(addresses.values())

def _shown_addresses(msg: Message, header: str) -> str:
    """What read shows: one From, To or Cc as it is. Of several, and of Reply-To, the addresses that an answer would go to."""
    values = msg.get_all(header, [])
    if len(values) < 2 and header != "Reply-To":
        return _decode_header_value(msg.get(header))
    try:
        return ", ".join(_header_addresses(msg, header))
    except ValueError:
        return f"(cannot be read, an answer to it would not be sent) {', '.join(map(_decode_header_value, values))}"

def _reply_addresses(msg: Message) -> list[str]:
    """Who gets a reply: everybody in Reply-To, or else in From."""
    return _header_addresses(msg, "Reply-To") or _header_addresses(msg, "From")

_MESSAGE_ID_RE = re.compile(r"<[!-;=?-~]+>")
_MAX_REFERENCES = 30

def _thread_headers(orig: Message) -> Dict[str, Optional[str]]:
    """In-Reply-To and References for an answer: the chain of the original, then the original itself."""
    raw_id = str(orig.get("Message-ID") or "").strip()
    if not raw_id:
        return {"in_reply_to": None, "references": None}
    parent = (_MESSAGE_ID_RE.findall(raw_id) or [raw_id])[0]
    chain = _MESSAGE_ID_RE.findall(str(orig.get("References") or ""))
    if not chain:
        chain = _MESSAGE_ID_RE.findall(str(orig.get("In-Reply-To") or ""))
        if len(chain) > 1:  # not clear which one is the parent
            chain = []
    chain = [i for i in dict.fromkeys(chain) if i != parent]
    if len(chain) > _MAX_REFERENCES:  # the first one and the latest ones hold a thread together
        chain = chain[:1] + chain[1 - _MAX_REFERENCES:]
    return {"in_reply_to": parent, "references": " ".join(chain + [parent])}

def _split_attachment_paths(file_attachments: Optional[str]) -> list[str]:
    if not file_attachments:
        return []
    return [filepath.strip() for filepath in file_attachments.split(",") if filepath.strip()]

def _collect_attachment_metadata(file_attachments: Optional[str]) -> tuple[list[dict], int]:
    attachment_info = []
    total_size = 0
    for filepath in _split_attachment_paths(file_attachments):
        resolved_path = str(Path(filepath).expanduser().resolve(strict=False))
        exists = os.path.isfile(filepath)
        size_bytes = os.path.getsize(filepath) if exists else None
        content_type, _ = mimetypes.guess_type(filepath)
        if content_type is None:
            content_type = "application/octet-stream"
        entry = {
            "path": filepath,
            "resolved_path": resolved_path,
            "filename": os.path.basename(filepath),
            "exists": exists,
            "size_bytes": size_bytes,
            "content_type": content_type,
        }
        attachment_info.append(entry)
        if size_bytes is not None:
            total_size += size_bytes
    return attachment_info, total_size

def _sender_address(acct: Dict[str, Any]) -> str:
    return acct.get("send_as") or acct["address"]

def _format_from_header(acct: Dict[str, Any]) -> str:
    sender = _sender_address(acct)
    display_name = (acct.get("display_name") or "").strip()
    if display_name:
        return formataddr((display_name, sender))
    return sender

def _address_header(value: str) -> str:
    """A To or Cc header. Only the names are encoded, so that mail programs can read the addresses."""
    names = {addr: _clean_header(name) for name, addr in getaddresses([re.sub(r"\r?\n[ \t]*", " ", value)])}
    return ", ".join(formataddr((names.get(addr, ""), addr)) for addr in _parse_address_list(value))

def _compose_and_send(
    acct: Dict[str, Any], to: str, subject: str, body: str,
    body_html: Optional[str] = None, cc: Optional[str] = None, bcc: Optional[str] = None,
    in_reply_to: Optional[str] = None, references: Optional[str] = None,
    file_attachments: Optional[str] = None, inline_attachments: Optional[str] = None,
    calendar_ics: Optional[str] = None, forwarded_parts: Optional[list] = None,
) -> dict:
    for field, value in (("to", to), ("cc", cc), ("bcc", bcc)):
        try:
            _read_addresses(value)
        except ValueError as e:
            return {"error": f"Cannot read an address in '{field}': {str(e).strip()[:100]}. Nothing was sent."}
    has_attachments = bool(file_attachments and file_attachments.strip()) or bool(inline_attachments) or bool(forwarded_parts)
    # Plain text plus HTML. Without body_html, the HTML is made from the plain text unless the account turns that off.
    if not body_html and acct.get("generate_html", True):
        body_html = _html_document(_text_to_html(body))
    body_part = MIMEText(body, "plain", "utf-8")
    if body_html or calendar_ics:
        alternative = MIMEMultipart("alternative")
        alternative.attach(body_part)
        body_part = alternative
    if body_html:
        body_part.attach(MIMEText(body_html, "html", "utf-8"))
    if calendar_ics:
        ics_part = MIMEText(calendar_ics, "calendar", "utf-8")
        ics_part.replace_header("Content-Type", "text/calendar; method=REQUEST; charset=utf-8")
        body_part.attach(ics_part)
    # Only wrap in multipart/mixed if there are attachments
    if has_attachments:
        mime = MIMEMultipart("mixed")
        mime.attach(body_part)
    else:
        mime = body_part
    sender = _sender_address(acct)
    mime["From"] = _format_from_header(acct)
    mime["To"] = _address_header(to)
    # A header line may have 998 characters and is split at spaces. A longer word has to be encoded.
    long_word = any(len(word) > 900 for word in subject.split())
    mime["Subject"] = Header(subject, "utf-8" if long_word else None, header_name="Subject").encode(maxlinelen=75)
    mime["Date"] = formatdate(localtime=True)
    mime["Message-ID"] = make_msgid(domain=sender.split("@", 1)[1])
    if cc: mime["Cc"] = _address_header(cc)
    if in_reply_to: mime["In-Reply-To"] = in_reply_to
    if references: mime["References"] = references
    if file_attachments:
        for filepath in file_attachments.split(","):
            filepath = filepath.strip()
            if not filepath: continue
            if not os.path.isfile(filepath):
                return {"error": f"Attachment not found: {filepath}"}
            filename = os.path.basename(filepath)
            ctype, _ = mimetypes.guess_type(filepath)
            if ctype is None: ctype = "application/octet-stream"
            maintype, subtype = ctype.split("/", 1)
            with open(filepath, "rb") as f:
                part = MIMEBase(maintype, subtype)
                part.set_payload(f.read())
            encoders.encode_base64(part)
            part.add_header("Content-Disposition", "attachment", filename=filename)
            mime.attach(part)
    if inline_attachments:
        try:
            for att in json.loads(inline_attachments):
                filename = att.get("filename", "attachment")
                content_type = att.get("content_type", "application/octet-stream")
                maintype, subtype = content_type.split("/", 1)
                file_data = base64.b64decode(att["content_base64"])
                part = MIMEBase(maintype, subtype)
                part.set_payload(file_data)
                encoders.encode_base64(part)
                part.add_header("Content-Disposition", "attachment", filename=filename)
                mime.attach(part)
        except json.JSONDecodeError:
            return {"error": "attachments_inline must be a valid JSON array."}
        except Exception as e:
            return {"error": f"Error processing inline attachment: {e}"}
    if forwarded_parts:
        for part in forwarded_parts:
            mime.attach(part)
    to_recipients = _parse_address_list(to)
    if not to_recipients:
        return {"error": "No valid recipient address found in 'to'."}
    recipients = _parse_address_list(to, cc, bcc)
    mime_str = mime.as_string(maxheaderlen=900)
    _smtp_send(acct, sender, recipients, mime_str)
    sent_warning = _save_to_sent(acct, mime_str)
    result = {"status": "sent", "from": sender, "to": to, "subject": subject}
    if cc: result["cc"] = cc
    if bcc: result["bcc"] = bcc
    if sent_warning: result["warning"] = sent_warning
    return result

# ─── Action schemas for lazy discovery ──────────────────────────────────────
_QUOTE_LINE_HELP = (
    "str, optional but please always pass it: the line above the quoted mail. Write it in the language of your mail, the way "
    "normal mail programs do. German example: 'Am 10.12.2026 um {time} schrieb {name} <{email}>:'. "
    "Placeholders: {name}, {email}, {date} (2026-12-10), {time} (10:03). Default: 'Name <x@example.com>, 2026-12-10 10:03:'"
)
_FORWARD_HEADER_HELP = (
    "str, optional: the lines above the forwarded mail, in the language of your mail. "
    "Placeholders: {from_name}, {from_email}, {date}, {time}, {subject}, {to}. Default: From, Date, Subject and To in English"
)
ACTION_SCHEMAS: Dict[str, Any] = {
    "validate_config":    {"description": "Validate accounts.json or environment configuration without logging into IMAP/SMTP.", "params": {}},
    "list_accounts":      {"description": "List configured email accounts.", "params": {}},
    "list_folders":       {"description": "List IMAP folders.", "params": {"account": "str, optional"}},
    "list_emails":        {"description": "List recent emails.", "params": {"account": "str, optional", "folder": "str, default=INBOX", "limit": "int, default=20, max=100"}},
    "search":             {"description": "Search emails (IMAP: FROM, TO, SUBJECT, BODY, SINCE, BEFORE, UNSEEN, SEEN, FLAGGED). Example: 'FROM john SINCE 01-Feb-2025'", "params": {"query": "str, required", "account": "str, optional", "folder": "str, default=INBOX", "limit": "int, default=20"}},
    "read":               {"description": "Read full email by UID.", "params": {"uid": "str, required", "account": "str, optional", "folder": "str, default=INBOX"}},
    "send":               {"description": "Send email. confirmation_code required if send_code configured.", "params": {"to": "str, required", "subject": "str, required", "body": "str, required", "account": "str, optional", "cc": "str, optional", "bcc": "str, optional", "body_html": "str, optional", "attachments": "str, optional (comma-separated paths)", "attachments_inline": 'str, optional (JSON: [{"filename":"f.pdf","content_base64":"...","content_type":"..."}])', "calendar_ics": "str, optional", "confirmation_code": "str, optional"}},
    "reply":              {"description": "Reply to an email. Goes to reply_to if the mail has one.", "params": {"uid": "str, required", "body": "str, required", "account": "str, optional", "folder": "str, default=INBOX", "body_html": "str, optional", "attachments": "str, optional", "quote_line": _QUOTE_LINE_HELP, "confirmation_code": "str, optional"}},
    "reply_all":          {"description": "Reply to all recipients. Goes to reply_to if the mail has one.", "params": {"uid": "str, required", "body": "str, required", "account": "str, optional", "folder": "str, default=INBOX", "body_html": "str, optional", "attachments": "str, optional", "quote_line": _QUOTE_LINE_HELP, "confirmation_code": "str, optional"}},
    "forward":            {"description": "Forward an email.", "params": {"uid": "str, required", "to": "str, required", "cc": "str, optional", "bcc": "str, optional", "account": "str, optional", "folder": "str, default=INBOX", "body": "str, optional", "include_attachments": "bool, default=true", "attachments": "str, optional", "forward_header": _FORWARD_HEADER_HELP, "confirmation_code": "str, optional"}},
    "move":               {"description": "Move email to another folder.", "params": {"uid": "str, required", "destination_folder": "str, required", "account": "str, optional", "source_folder": "str, default=INBOX"}},
    "mark":               {"description": "Mark email read/unread/flag/unflag.", "params": {"uid": "str, required", "action": "read|unread|flag|unflag", "account": "str, optional", "folder": "str, default=INBOX"}},
    "save_attachment":    {"description": "Save attachment to disk.", "params": {"uid": "str, required", "attachment_index": "int, required", "save_path": "str, required", "account": "str, optional", "folder": "str, default=INBOX", "overwrite": "bool, default=false"}},
    "get_attachment":     {"description": "Get attachment as base64 (prefer save_attachment).", "params": {"uid": "str, required", "attachment_index": "int, required", "account": "str, optional", "folder": "str, default=INBOX"}},
    "prepare_attachments":{"description": "Inspect local files before attaching.", "params": {"attachments": "str, required (comma-separated paths)"}},
}

# ─── Internal handlers ───────────────────────────────────────────────────────

async def _do_list_accounts() -> str:
    _refresh_runtime_config()
    if not _accounts:
        return "No accounts configured. See README for setup."
    accounts_info = []
    for name, cfg in _accounts.items():
        info = {
            "name": name,
            "address": cfg["address"],
            "send_as": _sender_address(cfg),
            "imap_host": cfg["imap_host"],
            "smtp_host": cfg["smtp_host"],
        }
        if cfg.get("display_name"): info["display_name"] = cfg["display_name"]
        if cfg.get("description"): info["description"] = cfg["description"]
        accounts_info.append(info)
    return json.dumps({"accounts": accounts_info, "count": len(accounts_info)}, indent=2)

async def _do_validate_config() -> str:
    return json.dumps(_validate_config(), indent=2)

async def _do_list_folders(account: Optional[str] = None) -> str:
    try:
        acct = _resolve_account(account)
        with _imap_session(acct) as conn:
            status, folder_list = conn.list()
            if status != "OK":
                return "Error: Could not retrieve folder list."
            parsed = _parse_imap_list_response(folder_list)
            folder_info = []
            for f in parsed:
                entry = {"name": f["name"], "raw_name": f["raw_name"]}
                flags_lower = f["flags"].lower()
                if "\\sent" in flags_lower: entry["type"] = "sent"
                elif "\\trash" in flags_lower or "\\deleted" in flags_lower: entry["type"] = "trash"
                elif "\\drafts" in flags_lower: entry["type"] = "drafts"
                elif "\\junk" in flags_lower or "\\spam" in flags_lower: entry["type"] = "spam"
                elif "\\archive" in flags_lower: entry["type"] = "archive"
                elif f["raw_name"].upper() == "INBOX": entry["type"] = "inbox"
                folder_info.append(entry)
            return json.dumps({"account": acct["address"], "folders": folder_info, "count": len(folder_info), "hint": "Use 'raw_name' in folder parameters."}, indent=2)
    except Exception as e:
        return f"Error listing folders: {e}"

async def _do_list_emails(account: Optional[str], folder: str, limit: int) -> str:
    try:
        acct = _resolve_account(account)
        with _imap_session(acct, folder=folder) as conn:
            status, data = conn.uid("search", None, "ALL")
            if status != "OK":
                return f"Error: Could not search folder '{folder}'."
            uids = data[0].split() if data[0] else []
            uids = uids[-limit:]
            uids.reverse()
            results = []
            for uid_bytes in uids:
                uid = uid_bytes.decode()
                status, msg_data = conn.uid("fetch", uid, "(RFC822.HEADER)")
                if status != "OK" or not msg_data or not msg_data[0]: continue
                raw = msg_data[0][1] if isinstance(msg_data[0], tuple) else msg_data[0]
                if isinstance(raw, bytes):
                    results.append(_msg_to_summary(email.message_from_bytes(raw), uid))
            return json.dumps({"account": acct["address"], "folder": folder, "count": len(results), "emails": results}, indent=2)
    except Exception as e:
        return f"Error listing emails: {e}"

async def _do_search(account: Optional[str], query: str, folder: str, limit: int) -> str:
    try:
        acct = _resolve_account(account)
        with _imap_session(acct, folder=folder) as conn:
            try:
                status, data = conn.uid("search", None, query)
            except imaplib.IMAP4.error as e:
                return f"Error: Invalid IMAP search query '{query}': {e}"
            if status != "OK":
                return f"Error: Search failed for query '{query}'."
            uids = data[0].split() if data[0] else []
            uids = uids[-limit:]
            uids.reverse()
            results = []
            for uid_bytes in uids:
                uid = uid_bytes.decode()
                status, msg_data = conn.uid("fetch", uid, "(RFC822.HEADER)")
                if status != "OK" or not msg_data or not msg_data[0]: continue
                raw = msg_data[0][1] if isinstance(msg_data[0], tuple) else msg_data[0]
                if isinstance(raw, bytes):
                    results.append(_msg_to_summary(email.message_from_bytes(raw), uid))
            return json.dumps({"account": acct["address"], "query": query, "folder": folder, "count": len(results), "emails": results}, indent=2)
    except Exception as e:
        return f"Error searching emails: {e}"

async def _do_read(account: Optional[str], uid: str, folder: str) -> str:
    try:
        acct = _resolve_account(account)
        with _imap_session(acct, folder=folder) as conn:
            status, msg_data = conn.uid("fetch", uid, "(RFC822)")
            if status != "OK" or not msg_data or not msg_data[0]:
                return f"Error: Could not fetch email UID {uid}."
            raw = msg_data[0][1] if isinstance(msg_data[0], tuple) else msg_data[0]
            if not isinstance(raw, bytes):
                return "Error: Unexpected response format."
            msg = email.message_from_bytes(raw, _Mail)
            body_info = _extract_body_info(msg)
            try:
                attachments = _list_attachments(msg)
            except Exception as e:  # the text is still worth showing
                attachments = [{"error": f"Could not list the attachments: {e}"}]
            date_str = str(msg.get("Date", ""))
            try:
                date_formatted = parsedate_to_datetime(date_str).strftime("%Y-%m-%d %H:%M:%S %Z")
            except Exception:
                date_formatted = date_str
            result = {"account": acct["address"], "uid": uid, "from": _shown_addresses(msg, "From"), **({"reply_to": _shown_addresses(msg, "Reply-To")} if "Reply-To" in msg else {}), "to": _shown_addresses(msg, "To"), "cc": _shown_addresses(msg, "Cc"), "subject": _decode_header_value(msg.get("Subject")), "date": date_formatted, "message_id": str(msg.get("Message-ID", "")), "in_reply_to": str(msg.get("In-Reply-To", "")), "body": body_info["body"][:50000], "attachments": attachments}
            if body_info["html_length"]:
                result["has_html"] = True
                result["html_length"] = body_info["html_length"]
            if body_info["from_html"]:
                result["body_from_html"] = True
                if body_info["links"]:
                    result["links"] = body_info["links"][:_MAX_LINKS]
            return json.dumps(result, indent=2, ensure_ascii=False)
    except Exception as e:
        return f"Error reading email: {e}"

async def _do_send(p: Dict[str, Any]) -> str:
    blocked = _check_confirmation_code(p.get("confirmation_code"))
    if blocked:
        return blocked
    try:
        acct = _resolve_account(p.get("account"))
        thread: Dict[str, Optional[str]] = {}
        if p.get("reply_to_uid"):
            try:
                with _imap_session(acct, folder=p.get("reply_to_folder", "INBOX")) as conn:
                    status, msg_data = conn.uid("fetch", p["reply_to_uid"], "(RFC822.HEADER)")
                    if status == "OK" and msg_data and msg_data[0]:
                        raw = msg_data[0][1] if isinstance(msg_data[0], tuple) else msg_data[0]
                        if isinstance(raw, bytes):
                            thread = _thread_headers(email.message_from_bytes(raw))
            except Exception: pass
        result = _compose_and_send(acct, p["to"], p["subject"], p["body"], body_html=p.get("body_html"), cc=p.get("cc"), bcc=p.get("bcc"), **thread, file_attachments=p.get("attachments"), inline_attachments=p.get("attachments_inline"), calendar_ics=p.get("calendar_ics"))
        if "error" in result:
            return f"Error: {result['error']}"
        return json.dumps(result, indent=2)
    except Exception as e:
        return f"Error sending email: {e}"

async def _do_reply(p: Dict[str, Any]) -> str:
    blocked = _check_confirmation_code(p.get("confirmation_code"))
    if blocked:
        return blocked
    try:
        acct = _resolve_account(p.get("account"))
        folder = p.get("folder", "INBOX")
        with _imap_session(acct, folder=folder) as conn:
            status, msg_data = conn.uid("fetch", p["uid"], "(RFC822)")
            if status != "OK" or not msg_data or not msg_data[0]:
                return f"Error: Could not fetch email UID {p['uid']}."
            raw = msg_data[0][1] if isinstance(msg_data[0], tuple) else msg_data[0]
            if not isinstance(raw, bytes):
                return "Error: Unexpected response format."
            orig = email.message_from_bytes(raw, _Mail)
        orig_subject = _decode_header_value(orig.get("Subject"))
        orig_body = _extract_body(orig)
        to_addrs = _reply_addresses(orig)
        if not to_addrs:
            return "Error: Original email has no valid Reply-To or From address."
        subject = orig_subject if re.match(r'(?i)^Re:\s', orig_subject) else f"Re: {orig_subject}"
        quote_line = _quote_line(p.get("quote_line") or acct.get("quote_line"), _original_fields(orig, acct, to_addrs[0]))
        full_body = f"{p['body']}\n\n{_quote_body(orig_body, quote_line)}"
        full_body_html = _html_with_original(acct, p["body"], p.get("body_html"), quote_line, orig_body)
        result = _compose_and_send(acct, ", ".join(to_addrs), subject, full_body, body_html=full_body_html, **_thread_headers(orig), file_attachments=p.get("attachments"), inline_attachments=p.get("attachments_inline"))
        if "error" in result:
            return f"Error: {result['error']}"
        return json.dumps(result, indent=2)
    except Exception as e:
        return f"Error replying: {e}"

async def _do_reply_all(p: Dict[str, Any]) -> str:
    blocked = _check_confirmation_code(p.get("confirmation_code"))
    if blocked:
        return blocked
    try:
        acct = _resolve_account(p.get("account"))
        folder = p.get("folder", "INBOX")
        with _imap_session(acct, folder=folder) as conn:
            status, msg_data = conn.uid("fetch", p["uid"], "(RFC822)")
            if status != "OK" or not msg_data or not msg_data[0]:
                return f"Error: Could not fetch email UID {p['uid']}."
            raw = msg_data[0][1] if isinstance(msg_data[0], tuple) else msg_data[0]
            if not isinstance(raw, bytes):
                return "Error: Unexpected response format."
            orig = email.message_from_bytes(raw, _Mail)
        orig_subject = _decode_header_value(orig.get("Subject"))
        orig_body = _extract_body(orig)
        to_addrs = _reply_addresses(orig)
        if not to_addrs:
            return "Error: Original email has no valid Reply-To or From address."
        own = {acct["address"].lower(), _sender_address(acct).lower()}
        in_to = set(map(_address_key, to_addrs))
        cc_addrs = [addr for addr in _header_addresses(orig, "To", "Cc") if addr.lower() not in own and _address_key(addr) not in in_to]
        subject = orig_subject if re.match(r'(?i)^Re:\s', orig_subject) else f"Re: {orig_subject}"
        quote_line = _quote_line(p.get("quote_line") or acct.get("quote_line"), _original_fields(orig, acct, to_addrs[0]))
        full_body = f"{p['body']}\n\n{_quote_body(orig_body, quote_line)}"
        full_body_html = _html_with_original(acct, p["body"], p.get("body_html"), quote_line, orig_body)
        result = _compose_and_send(acct, ", ".join(to_addrs), subject, full_body, body_html=full_body_html, cc=", ".join(cc_addrs) if cc_addrs else None, **_thread_headers(orig), file_attachments=p.get("attachments"), inline_attachments=p.get("attachments_inline"))
        if "error" in result:
            return f"Error: {result['error']}"
        return json.dumps(result, indent=2)
    except Exception as e:
        return f"Error replying all: {e}"

async def _do_forward(p: Dict[str, Any]) -> str:
    blocked = _check_confirmation_code(p.get("confirmation_code"))
    if blocked:
        return blocked
    try:
        acct = _resolve_account(p.get("account"))
        folder = p.get("folder", "INBOX")
        with _imap_session(acct, folder=folder) as conn:
            status, msg_data = conn.uid("fetch", p["uid"], "(RFC822)")
            if status != "OK" or not msg_data or not msg_data[0]:
                return f"Error: Could not fetch email UID {p['uid']}."
            raw = msg_data[0][1] if isinstance(msg_data[0], tuple) else msg_data[0]
            if not isinstance(raw, bytes):
                return "Error: Unexpected response format."
            orig = email.message_from_bytes(raw, _Mail)
        orig_subject = _decode_header_value(orig.get("Subject"))
        orig_body = _extract_body(orig)
        subject = orig_subject if re.match(r'(?i)^Fwd?:\s', orig_subject) else f"Fwd: {orig_subject}"
        fwd_header = _forward_header(p.get("forward_header"), _original_fields(orig, acct))
        body = p.get("body") or ""
        full_body = f"{body}\n\n{fwd_header}\n\n{orig_body}" if body else f"{fwd_header}\n\n{orig_body}"
        full_body_html = _html_with_original(acct, body, p.get("body_html"), fwd_header, orig_body)
        forwarded_parts = []
        if p.get("include_attachments", True):
            for part, attached in _walk(orig):
                if attached:
                    # A text that is not marked as an attachment would show up in the mail itself.
                    shows_up = part.get_content_maintype() == "text" and part.get_content_disposition() != "attachment"
                    forwarded_parts.append(_as_file(part) if shows_up or part.get_content_type().startswith("message/") or part is orig else part)
        result = _compose_and_send(acct, p["to"], subject, full_body, body_html=full_body_html, cc=p.get("cc"), bcc=p.get("bcc"), file_attachments=p.get("attachments"), inline_attachments=p.get("attachments_inline"), forwarded_parts=forwarded_parts)
        if "error" in result:
            return f"Error: {result['error']}"
        return json.dumps(result, indent=2)
    except Exception as e:
        return f"Error forwarding: {e}"

async def _do_move(account: Optional[str], uid: str, source_folder: str, destination_folder: str) -> str:
    try:
        acct = _resolve_account(account)
        with _imap_session(acct, folder=source_folder, readonly=False) as conn:
            status, _ = conn.uid("copy", uid, destination_folder)
            if status != "OK":
                return f"Error: Could not copy email to '{destination_folder}'."
            conn.uid("store", uid, "+FLAGS", "(\\Deleted)")
            conn.expunge()
            return json.dumps({"status": "moved", "account": acct["address"], "uid": uid, "from_folder": source_folder, "to_folder": destination_folder}, indent=2)
    except Exception as e:
        return f"Error moving email: {e}"

async def _do_mark(account: Optional[str], uid: str, folder: str, action: str) -> str:
    try:
        acct = _resolve_account(account)
        with _imap_session(acct, folder=folder, readonly=False) as conn:
            flag_map = {"read": ("+FLAGS", "(\\Seen)"), "unread": ("-FLAGS", "(\\Seen)"), "flag": ("+FLAGS", "(\\Flagged)"), "unflag": ("-FLAGS", "(\\Flagged)")}
            if action.lower() not in flag_map:
                return f"Error: action must be one of: {', '.join(flag_map)}"
            op, flag = flag_map[action.lower()]
            status, _ = conn.uid("store", uid, op, flag)
            if status != "OK":
                return f"Error: Could not mark email as '{action}'."
            return json.dumps({"status": "success", "account": acct["address"], "uid": uid, "action": action}, indent=2)
    except Exception as e:
        return f"Error marking email: {e}"

async def _do_save_attachment(account: Optional[str], uid: str, folder: str, attachment_index: int, save_path: str, overwrite: bool) -> str:
    try:
        acct = _resolve_account(account)
        with _imap_session(acct, folder=folder) as conn:
            status, msg_data = conn.uid("fetch", uid, "(RFC822)")
            if status != "OK" or not msg_data or not msg_data[0]:
                return f"Error: Could not fetch email UID {uid}."
            raw = msg_data[0][1] if isinstance(msg_data[0], tuple) else msg_data[0]
            if not isinstance(raw, bytes):
                return "Error: Unexpected response format."
            msg = email.message_from_bytes(raw, _Mail)
            for idx, (part, attached) in enumerate(_walk(msg)):
                if idx == attachment_index:
                    if not attached:
                        return f"Error: Part at index {idx} is not an attachment."
                    filename = _part_filename(part) or "(unnamed)"
                    payload = _attachment_bytes(part)
                    save_dir = os.path.dirname(save_path)
                    if save_dir and not os.path.isdir(save_dir):
                        os.makedirs(save_dir, exist_ok=True)
                    existed_before = os.path.exists(save_path)
                    if existed_before and not overwrite:
                        return f"Error: File already exists at '{save_path}'. Re-run with overwrite=true to replace."
                    with open(save_path, "wb") as f:
                        f.write(payload)
                    return json.dumps({"saved": save_path, "filename": filename, "content_type": part.get_content_type(), "size_bytes": len(payload), "overwritten": existed_before}, indent=2)
            return f"Error: No part found at index {attachment_index}."
    except Exception as e:
        return f"Error saving attachment: {e}"

async def _do_get_attachment(account: Optional[str], uid: str, folder: str, attachment_index: int) -> str:
    try:
        acct = _resolve_account(account)
        with _imap_session(acct, folder=folder) as conn:
            status, msg_data = conn.uid("fetch", uid, "(RFC822)")
            if status != "OK" or not msg_data or not msg_data[0]:
                return f"Error: Could not fetch email UID {uid}."
            raw = msg_data[0][1] if isinstance(msg_data[0], tuple) else msg_data[0]
            if not isinstance(raw, bytes):
                return "Error: Unexpected response format."
            msg = email.message_from_bytes(raw, _Mail)
            for idx, (part, attached) in enumerate(_walk(msg)):
                if idx == attachment_index:
                    if not attached:
                        return f"Error: Part at index {idx} is not an attachment."
                    filename = _part_filename(part) or "(unnamed)"
                    payload = _attachment_bytes(part)
                    return json.dumps({"filename": filename, "content_type": part.get_content_type(), "size_bytes": len(payload), "content_base64": base64.b64encode(payload).decode("ascii")}, indent=2)
            return f"Error: No part found at index {attachment_index}."
    except Exception as e:
        return f"Error getting attachment: {e}"

async def _do_prepare_attachments(attachments: str) -> str:
    try:
        attachment_info, total_size = _collect_attachment_metadata(attachments)
        missing = [item["path"] for item in attachment_info if not item["exists"]]
        return json.dumps({"attachments": attachment_info, "count": len(attachment_info), "existing_count": sum(1 for item in attachment_info if item["exists"]), "missing_count": len(missing), "missing": missing, "total_size_bytes": total_size}, indent=2)
    except Exception as e:
        return f"Error preparing attachments: {e}"

# ─── Single dispatcher tool ──────────────────────────────────────────────────

@mcp.tool(name="email")
async def email_dispatcher(action: str, params: Optional[Dict[str, Any]] = None) -> str:
    """Email client (IMAP/SMTP). Call with just action to discover its parameters. With reply and reply_all, pass quote_line in the language of the mail. Actions: validate_config, list_accounts, list_folders, list_emails, search, read, send, reply, reply_all, forward, move, mark, save_attachment, get_attachment, prepare_attachments."""
    if params is None:
        if action not in ACTION_SCHEMAS:
            return json.dumps({"error": f"Unknown action '{action}'", "available_actions": list(ACTION_SCHEMAS.keys())})
        return json.dumps({"action": action, **ACTION_SCHEMAS[action]})
    p = params
    if action == "validate_config":
        return await _do_validate_config()
    elif action == "list_accounts":
        return await _do_list_accounts()
    elif action == "list_folders":
        return await _do_list_folders(p.get("account"))
    elif action == "list_emails":
        return await _do_list_emails(p.get("account"), p.get("folder", "INBOX"), int(p.get("limit", 20)))
    elif action == "search":
        if "query" not in p: return json.dumps({"error": "Missing required param: query", **ACTION_SCHEMAS["search"]})
        return await _do_search(p.get("account"), p["query"], p.get("folder", "INBOX"), int(p.get("limit", 20)))
    elif action == "read":
        if "uid" not in p: return json.dumps({"error": "Missing required param: uid", **ACTION_SCHEMAS["read"]})
        return await _do_read(p.get("account"), p["uid"], p.get("folder", "INBOX"))
    elif action == "send":
        for req in ("to", "subject", "body"):
            if req not in p: return json.dumps({"error": f"Missing required param: {req}", **ACTION_SCHEMAS["send"]})
        return await _do_send(p)
    elif action == "reply":
        for req in ("uid", "body"):
            if req not in p: return json.dumps({"error": f"Missing required param: {req}", **ACTION_SCHEMAS["reply"]})
        return await _do_reply(p)
    elif action == "reply_all":
        for req in ("uid", "body"):
            if req not in p: return json.dumps({"error": f"Missing required param: {req}", **ACTION_SCHEMAS["reply_all"]})
        return await _do_reply_all(p)
    elif action == "forward":
        for req in ("uid", "to"):
            if req not in p: return json.dumps({"error": f"Missing required param: {req}", **ACTION_SCHEMAS["forward"]})
        return await _do_forward(p)
    elif action == "move":
        for req in ("uid", "destination_folder"):
            if req not in p: return json.dumps({"error": f"Missing required param: {req}", **ACTION_SCHEMAS["move"]})
        return await _do_move(p.get("account"), p["uid"], p.get("source_folder", "INBOX"), p["destination_folder"])
    elif action == "mark":
        for req in ("uid", "action"):
            if req not in p: return json.dumps({"error": f"Missing required param: {req}", **ACTION_SCHEMAS["mark"]})
        return await _do_mark(p.get("account"), p["uid"], p.get("folder", "INBOX"), p["action"])
    elif action == "save_attachment":
        for req in ("uid", "attachment_index", "save_path"):
            if req not in p: return json.dumps({"error": f"Missing required param: {req}", **ACTION_SCHEMAS["save_attachment"]})
        return await _do_save_attachment(p.get("account"), p["uid"], p.get("folder", "INBOX"), int(p["attachment_index"]), p["save_path"], bool(p.get("overwrite", False)))
    elif action == "get_attachment":
        for req in ("uid", "attachment_index"):
            if req not in p: return json.dumps({"error": f"Missing required param: {req}", **ACTION_SCHEMAS["get_attachment"]})
        return await _do_get_attachment(p.get("account"), p["uid"], p.get("folder", "INBOX"), int(p["attachment_index"]))
    elif action == "prepare_attachments":
        if "attachments" not in p: return json.dumps({"error": "Missing required param: attachments", **ACTION_SCHEMAS["prepare_attachments"]})
        return await _do_prepare_attachments(p["attachments"])
    else:
        return json.dumps({"error": f"Unknown action '{action}'", "available_actions": list(ACTION_SCHEMAS.keys())})

def main():
    mcp.run()

if __name__ == "__main__":
    main()
