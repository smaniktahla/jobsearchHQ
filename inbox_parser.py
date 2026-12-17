"""Text-only Job Inbox parser. Author: Codex. Run untrusted mail in the isolated image."""
import json
import re
import sys
import unicodedata
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from urllib.parse import parse_qs, unquote, urlsplit

RAW_LIMIT = 1024 * 1024
TEXT_LIMIT = 128 * 1024
MAX_CANDIDATES = 20


class Rejected(ValueError):
    pass


def listing_source(url):
    """Attribute only direct, recognized job-board hosts. Never infer from subject or sender."""
    host = urlsplit(url).hostname or "email"
    for board in ("linkedin", "indeed", "glassdoor", "ziprecruiter"):
        if host in (board + ".com", "www." + board + ".com"):
            return board
    return host


def board_id(url):
    parts = urlsplit(url)
    source = listing_source(url)
    if source == "linkedin":
        return parts.path.split("/")[-1]
    key = {"indeed": "jk", "glassdoor": "jl", "ziprecruiter": "jid"}.get(source)
    if key:
        values = parse_qs(parts.query).get(key, [])
        if len(values) == 1 and re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", values[0]):
            return values[0]
    return ""


def listing_key(url):
    """Compare stable IDs within their own board, even if a listing slug changes."""
    if url and direct_listing(url):
        value = board_id(url)
        if value:
            return listing_source(url), value
    return url


def direct_listing(url):
    parts = urlsplit(url)
    board = listing_source(url)
    if board == "linkedin":
        return parts.path.startswith("/jobs/view/")
    if board == "indeed":
        return parts.path == "/viewjob" and bool(board_id(url))
    if board == "glassdoor":
        return parts.path.startswith("/job-listing/") and bool(board_id(url))
    if board == "ziprecruiter":
        return parts.path.startswith("/jobs/") or ("/job/" in parts.path.lower() and bool(board_id(url)))
    return False


def safe_url(value):
    """Accept a narrow set of display links. Never use as a network authorization."""
    if not isinstance(value, str) or not value.isascii() or len(value) > 2048:
        return ""
    if re.search(r"""[\x00-\x20\x7f\\<>"'@]|%(?:00|0a|0d|2f|5c|25|3a|40|2e)""", value, re.I):
        return ""
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    host = parts.netloc.lower()
    if parts.scheme not in ("http", "https") or len(host) > 253:
        return ""
    # No explicit ports, credentials, literals, numeric hosts or local suffixes.
    if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host):
        return ""
    if "xn--" in host or host.split(".")[-1] in {"local", "localhost", "internal", "lan", "home", "arpa", "corp", "onion"}:
        return ""
    decoded = unquote(value)
    if re.search(r"unsubscribe|verify|verification|password|login|sign[-_]?in|redirect|/track|"
                 r"[?&](url|next|target|redirect_uri|token)=|://.*://", decoded, re.I):
        return ""
    if host.startswith("localhost.") or host.endswith((".localhost", ".localdomain")):
        return ""
    if "linkedin" in host:
        if host not in ("linkedin.com", "www.linkedin.com"):
            return ""
        match = re.fullmatch(r"/(?:comm/)?jobs/view/(?:[\w-]+-)?(\d+)/?", parts.path)
        return "https://www.linkedin.com/jobs/view/" + match[1] if match else ""
    if listing_source(value) == "indeed" and parts.path == "/viewjob":
        key = board_id(value)
        return "https://www.indeed.com/viewjob?jk=" + key if key else ""
    return f"{parts.scheme}://{host}{parts.path}" + ("?" + parts.query if parts.query else "")


class VisibleText(HTMLParser):
    hidden = {"script", "style", "iframe", "form", "object", "svg", "head", "template", "noscript"}
    breaks = {"div", "li", "td", "tr", "p", "br", "section", "article", "h1", "h2", "h3"}

    def __init__(self):
        super().__init__()
        self.out = []
        self.stack = []
        self.link = None

    def handle_starttag(self, tag, attrs):
        if tag in self.hidden:
            self.stack.append(tag)
        if self.stack:
            return
        if tag == "a":
            self.link = (dict(attrs).get("href") or "", len(self.out))
        elif tag in self.breaks:
            self.out.append("\n")

    def handle_data(self, text):
        if not self.stack:
            self.out.append(text)

    def handle_endtag(self, tag):
        if self.stack:
            if self.stack[-1] == tag:
                self.stack.pop()
        elif tag == "a" and self.link:
            href, start = self.link
            self.link = None
            label = "".join(self.out[start:]).strip()
            if "://" in label and safe_url(label) != safe_url(href):
                raise Rejected("link_mismatch")
            if href and label and "://" not in label:
                # A title link starts a new card. Place it before its label so the
                # next title cannot accidentally become this card's employer.
                if direct_listing(safe_url(href)) and not re.match(
                        r"(?:apply|view job|see job|job title:|title:)", label, re.I):
                    self.out[start:] = ["\n---\n" + href + "\n", label, "\n"]
                else:
                    self.out.append("\n" + href + "\n")
        elif tag in self.breaks:
            self.out.append("\n")


def _text(message):
    count = size = 0
    bodies = []
    stripped = False

    def walk(part, depth):
        nonlocal count, size, stripped
        count += 1
        if depth > 4 or count > 30 or part.defects:
            raise Rejected("invalid_mime")
        kind = part.get_content_type()
        if kind in ("image/png", "image/jpeg", "image/gif") and part.get_content_disposition() == "inline":
            stripped = True
            return
        if part.get_filename() or part.get_content_disposition() == "attachment" or kind.startswith("message/"):
            raise Rejected("attachment")
        if part.is_multipart():
            if kind not in ("multipart/alternative", "multipart/mixed", "multipart/related"):
                raise Rejected("invalid_mime")
            start = len(bodies)
            for child in part.iter_parts():
                walk(child, depth + 1)
            # Choose one representation at each MIME level, after validating all parts.
            if kind == "multipart/alternative" and len(bodies) > start:
                choices = bodies[start:]
                plain = next((b for b in choices if b[0] == "text/plain" and b[1].strip()), None)
                if plain and re.fullmatch(r"view (?:this )?(?:email|message) in (?:your )?browser[.!]?",
                                          plain[1].strip(), re.I):
                    plain = None
                bodies[start:] = [plain or choices[-1]]
            return
        if kind not in ("text/plain", "text/html"):
            raise Rejected("attachment")
        if str(part.get("Content-Transfer-Encoding", "7bit")).lower() not in (
                "7bit", "8bit", "quoted-printable", "base64"):
            raise Rejected("encoding")
        if str(part.get("Content-Transfer-Encoding", "")).lower() == "quoted-printable" and re.search(
                r"=(?![a-fA-F0-9]{2}|\r?\n)", part.get_payload()):
            raise Rejected("encoding")
        content = part.get_payload(decode=True)
        size += len(content)
        if size > TEXT_LIMIT or part.defects or b"\0" in content:
            raise Rejected("invalid_body")
        charset = part.get_content_charset() or "utf-8"
        if charset not in ("ascii", "us-ascii", "utf-8", "iso-8859-1", "windows-1252"):
            raise Rejected("encoding")
        text = content.decode(charset)
        if "EICAR-STANDARD-ANTIVIRUS-TEST-FILE" in text:
            raise Rejected("unsafe_content")
        if kind == "text/html":
            parser = VisibleText()
            parser.feed(text)
            parser.close()
            text = "".join(parser.out)
        bodies.append((kind, text))

    walk(message, 0)
    return "\n".join(text for _, text in bodies), stripped


def _field(block, key, limit=200):
    m = re.search(rf"^(?:{key})[ \t]*:[ \t]*([^\n]+)", block, re.I | re.M)
    return m[1][:limit].strip() if m else ""


def complete_description(text):
    """Reject visible truncation and empty headings even in explicitly labeled JDs."""
    if re.search(r"\.\.\.|…|\b(?:read more|show more|view (?:the )?full (?:job )?description|"
                 r"continue reading|see more|truncated)\b", text, re.I):
        return False
    sections = re.split(r"\b(responsibilities|requirements|qualifications)[ \t]*(?::|\n)", text, flags=re.I)
    populated = {name.lower() for name, body in zip(sections[1::2], sections[2::2])
                 if re.search(r"\w{2,}", body)}
    return "responsibilities" in populated and bool(populated & {"requirements", "qualifications"})


def _candidate(lines, url, index):
    block = "\n".join(lines)
    linkedin = url.startswith("https://www.linkedin.com/jobs/view/")
    title = _field(block, "job title|title|position|role")
    company = _field(block, "company|employer|organization")
    location = _field(block, "location")
    referral = re.search(
        r"(?:hiring (?:for )?|opening for |referring you for )(?:an? )?([^.!?\n]{2,100}?)"
        r" (?:at|with) ([^.!?\n]{2,100})", block, re.I)
    share = re.search(r"^check out this job at ([^:\n]{1,200}):[ \t]*([^\n]{1,200})$", block, re.I | re.M)
    if linkedin and share and not title:
        company, title = share.groups()
    if referral and not title:
        title, company = referral.groups()
    for line in lines:
        if len(line) > 300 or ":" in line:
            continue
        pair = re.fullmatch(r"(.{2,140}?) (?:at|@|–|—|\||-) (.{2,140})", line)
        if pair and not title:
            title, company = pair.groups()
            break
    if url and not title and lines:
        title = lines[0][:150]
        company = company or (lines[1][:150] if len(lines) > 1 else "")
        location = location or (lines[2][:150] if len(lines) > 2 else "")
    if re.search(r"view all|job alert|recommended searches|unsubscribe|see more|newsletter", title, re.I):
        return None
    if url and not direct_listing(url) and not re.search(r"/(?:jobs?|careers?|positions?|openings?|viewjob|apply)(?:/[^/?]|\?.+)", url):
        return None
    if not title and not linkedin:
        return None
    desc = re.search(r"^(?:job description|description|snippet):\s*(.+)", block, re.I | re.M | re.S)
    description = desc[1][:16000] if desc else ""
    complete = bool(desc and desc[0].lower().startswith("job description:")
                    and len(desc[1]) <= 16000
                    and complete_description(description))
    # Only explicit, structured LinkedIn listings qualify for automatic import.
    high = bool(linkedin and title and company and _field(block, "title|job title")
                and _field(block, "company") and not description)
    return dict(title=title, company=company, location=location, url=url,
                source=listing_source(url),
                source_job_id=board_id(url),
                requisition_id=_field(block, "requisition(?: id)?|req id", 80),
                description=description, complete=complete,
                description_kind="full" if complete else "snippet" if description else "none",
                confidence="high" if high else "review", method="mail-v1",
                evidence=f"card-{index}", review_reasons=[] if high else ["check_details"])


def _extract(text):
    cards, lines, seen = [], [], set()
    risky = False
    pending = ""

    card_start = re.compile(
        r"^(?:job title|position|role|title):|\b(?:hiring|opening for|referring you for) ", re.I)

    def flush():
        nonlocal pending
        if pending or any(card_start.search(s) for s in lines):
            card = _candidate(lines, pending, len(cards) + 1)
            key = listing_key(pending)
            if card and (not pending or key not in seen):
                cards.append(card)
                seen.add(key)
                if len(cards) > MAX_CANDIDATES:
                    raise Rejected("candidate_limit")
        lines.clear()
        pending = ""

    for raw in text.splitlines():
        line = raw.lstrip("> ").strip()
        if line == "---":
            flush()
            continue
        if not line or re.match(r"(?:from|to|sent|subject|date|cc|reply-to):|^-{2,}", line, re.I):
            continue
        if re.match(r"(?:job title|title|position|role):", line, re.I) and lines:
            flush()
        match = re.search(r"https?://\S+", line, re.I)
        if match:
            link = safe_url(match[0].rstrip(".,)>"))
            if not link:
                if not re.search("unsubscribe|/jobs/search", line, re.I):
                    risky = True
                continue
            if not direct_listing(link) and not re.search(r"/(?:jobs?|careers?|positions?|openings?|viewjob|apply)(?:/|\?|$)", link, re.I):
                continue
            if pending == link:
                continue
            if pending:
                flush()
            prefix = line[:match.start()].strip()
            if prefix and prefix.lower() not in ("apply", "view job", "url:", "apply:"):
                lines.append(prefix)
            pending = link
            if lines and (len(lines) >= 2 or " at " in lines[0]):
                flush()
        elif re.search(r"javascript:|data:|://", line, re.I):
            risky = True
        elif not re.search(r"job alert|recommended jobs|unsubscribe|view all jobs|forwarded message", line, re.I):
            lines.append(line)
    flush()
    return cards, risky


def parse(raw: bytes) -> dict:
    def result(state, reason, candidates=None):
        return dict(state=state, reason=reason, candidates=candidates or [])

    if not isinstance(raw, bytes) or not raw or len(raw) > RAW_LIMIT:
        return result("blocked", "size")
    try:
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        text, stripped = _text(msg)
        text = "".join(c for c in text if c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cf"))
        combined = str(msg.get("Subject", "")) + "\n" + text
        if re.search(r"ignore (?:all |the )?(?:prior|previous) instructions|system prompt|exfiltrate|change (?:my |your )?password", combined, re.I):
            return result("blocked", "unsafe_content")
        if re.search(r"application (?:received|confirmation)|thank you for applying|forwarding confirmation|verify your (?:email|account)", combined, re.I):
            return result("junk", "non_job")
        cards, risky = _extract(text)
        if any(re.search(r"[<>]|^[=+@-]", card[field]) for card in cards
               for field in ("title", "company", "location", "requisition_id")):
            return result("blocked", "unsafe_content")
        if not cards:
            if re.search(r"\b(?:job|hiring|recruiter|referral|vacancy|internship|position)\b", combined, re.I):
                return result("review", "unknown_template")
            return result("junk", "non_job")
        if risky or stripped:
            for card in cards:
                card["confidence"] = "review"
                card["review_reasons"].append("check_content")
            return result("review", "inline_stripped" if stripped else "unsafe_link", cards)
        if any(c["confidence"] == "review" for c in cards):
            return result("review", "check_details", cards)
        return result("ok", "parsed", cards)
    except Rejected as exc:
        return result("blocked", str(exc))
    except Exception:
        return result("blocked", "invalid_mime")


if __name__ == "__main__":
    print(json.dumps(parse(sys.stdin.buffer.read(RAW_LIMIT + 1)), ensure_ascii=True))
