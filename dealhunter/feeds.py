"""مصادر RSS/Atom خاصة بالمستخدم: أي موقع ألعاب بيطلّع Feed (مدونات المتاجر، مجتمعات العروض...) نقدر نتابعه.

- بيستعمل نفس طبقة الشبكة (ETag + gzip) وبحد أقصى لحجم الرد، فالاستهلاك قليل.
- الفلتر بكلمات مفتاحية (أي كلمة منهم تكفي) عشان ميبعتلكش إلا اللي يهمك.
"""
import html
import ipaddress
import re
import time
import urllib.parse
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree as ET

from . import api

MAX_BYTES = 1_500_000
PRESETS = (
    {"name": "Reddit: صفقات الألعاب", "url": "https://www.reddit.com/r/GameDeals/.rss", "keywords": "free, 100%, giveaway"},
    {"name": "Reddit: ألعاب مجانية", "url": "https://www.reddit.com/r/FreeGameFindings/.rss", "keywords": ""},
)


def valid_url(url):
    """http/https بس، ومن غير بيانات دخول، ومش عنوان محلي."""
    try:
        u = urllib.parse.urlparse((url or "").strip())
    except ValueError:
        return False
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or len(url) > 400:
        return False
    host = u.hostname.lower()
    if host == "localhost" or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved)
    except ValueError:
        return True


def _local(tag):
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _text(el, *names):
    for ch in el:
        if _local(ch.tag) in names and (ch.text or "").strip():
            return ch.text.strip()
    return ""


def _ts(s):
    if not s:
        return None
    try:
        return parsedate_to_datetime(s).timestamp()
    except (TypeError, ValueError):
        pass
    try:
        dt = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        return None


def _clean(t, n=220):
    t = re.sub(r"<[^>]+>", " ", html.unescape(t or ""))
    return " ".join(t.split())[:n]


def parse(body):
    """RSS 2.0 أو Atom ← [{id, title, url, ts, summary}]. بيرفع ApiError لو مش Feed."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError as e:
        raise api.ApiError("ده مش Feed صالح (RSS/Atom)") from e
    out = []
    for el in root.iter():
        kind = _local(el.tag)
        if kind not in ("item", "entry"):
            continue
        title = _clean(_text(el, "title"), 160)
        link = _text(el, "link")
        if not link:  # Atom: <link href="...">
            for ch in el:
                if _local(ch.tag) == "link" and ch.get("href") and ch.get("rel", "alternate") == "alternate":
                    link = ch.get("href")
                    break
        link = link if re.match(r"^https?://\S+$", link or "") else ""
        uid = _text(el, "guid", "id") or link or title
        if not title or not uid:
            continue
        out.append({"id": uid[:300], "title": title, "url": link, "ts": _ts(_text(el, "pubDate", "updated", "published", "date")),
                    "summary": _clean(_text(el, "description", "summary", "content"))})
    if not out and _local(root.tag) not in ("rss", "feed", "RDF"):
        raise api.ApiError("ده مش Feed صالح (RSS/Atom)")
    return out


def fetch(url):
    body, same = api.fetch_ex(url, conditional=True, max_bytes=MAX_BYTES, timeout=15)
    return parse(body), same


def keywords(text):
    return [k.strip().lower() for k in re.split(r"[,\u060c\n]", text or "") if k.strip()]


def matches(item, kws):
    if not kws:
        return True
    hay = (item["title"] + " " + item.get("summary", "")).lower()
    return any(k in hay for k in kws)
