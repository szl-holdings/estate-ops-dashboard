"""Read-only Python WSGI estate dashboard; public HF inventory, no credentials."""
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from hashlib import sha256
from html import escape
import json
import math
import re
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler

ORG = "SZLHOLDINGS"
ORIGIN = "https://huggingface.co"
KINDS = ("models", "datasets", "spaces")
PAGE_SIZE = 100
MAX_PAGES = 20
MAX_BYTES = 8 * 1024 * 1024
TTL = 60
REQUEST_BUDGET = 35
_FETCH_SLOT = threading.Lock()
SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}\Z")
_DAY = r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)"
_LONG_DAY = r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)"
_MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
_TIME = r"[0-9]{2}:[0-9]{2}:[0-9]{2}"
HTTP_DATE = re.compile(
    rf"(?:{_DAY}, [0-9]{{2}} {_MONTH} [0-9]{{4}} {_TIME} GMT|"
    rf"{_LONG_DAY}, [0-9]{{2}}-{_MONTH}-(?P<year2>[0-9]{{2}}) {_TIME} GMT|"
    rf"(?P<asctime>{_DAY} {_MONTH} (?:[0-9]{{2}}| [0-9]) {_TIME} [0-9]{{4}}))"
)


class Unavailable(Exception):
    def __init__(self, reason, retry_after=0, stop=False):
        super().__init__(reason)
        self.reason, self.retry_after, self.stop = reason, retry_after, stop


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def decode_inventory(raw):
    """Accept a single UTF-8 JSON representation with finite numeric fields."""
    def unique(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError("duplicate JSON member")
        return data

    def finite(token):
        value = float(token)
        if not math.isfinite(value):
            raise ValueError("non-finite JSON number")
        return value

    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                      parse_float=finite, parse_constant=finite)


def retry_after_seconds(value, now=None):
    """Convert a bounded Retry-After value to a nonnegative relative hold."""
    if not isinstance(value, str) or not value.isascii() or len(value) > 128:
        return TTL
    value = value.strip(" \t")
    if value.isdecimal() and len(value) < 12:
        return int(value)
    match = HTTP_DATE.fullmatch(value)
    if not match:
        return TTL
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        if match.group("year2") is not None:
            # RFC 850 uses the latest matching year no more than 50 years ahead.
            # Parse using a leap year first; choose the century relative to now.
            start, end = match.span("year2")
            date = parsedate_to_datetime(value[:start] + "2000" + value[end:])
            year = current.year // 100 * 100 + int(match.group("year2"))
            tail = (date.month, date.day, date.hour, date.minute, date.second)
            upper = (current.year + 50, current.month, current.day,
                     current.hour, current.minute, current.second)
            if (year + 100, *tail) <= upper:
                year += 100
            elif (year, *tail) > upper:
                year -= 100
            date = date.replace(year=year)
        else:
            date = parsedate_to_datetime(value)
        if match.group("asctime") is not None:
            date = date.replace(tzinfo=timezone.utc)
        # Round up: never allow a fractional-second hold to expire early.
        return max(0, math.ceil((date - current).total_seconds()))
    except (ValueError, TypeError, OverflowError):
        return TTL


def fetch(url, timeout):
    """Fixed public GET with a bounded caller-side elapsed-time deadline.

    urllib's timeout applies to individual socket operations. A worker that
    outlives its caller keeps the single process-local slot until I/O unwinds;
    its result cannot amend the returned observation or its cache.
    """
    deadline = time.monotonic() + timeout
    if timeout <= 0:
        raise Unavailable("TIME_BUDGET", stop=True)
    if not _FETCH_SLOT.acquire(blocking=False):
        raise Unavailable("UPSTREAM_BUSY", stop=True)

    outcome = []

    def run():
        try:
            outcome.append((True, _fetch_blocking(url, deadline)))
        except Exception as error:
            outcome.append((False, error))
        finally:
            _FETCH_SLOT.release()

    try:
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
    except RuntimeError:
        _FETCH_SLOT.release()
        raise Unavailable("TRANSPORT_OR_JSON_ERROR") from None
    worker.join(max(0, deadline - time.monotonic()))
    if worker.is_alive() or time.monotonic() >= deadline:
        raise Unavailable("TIME_BUDGET", stop=True)
    if not outcome:
        raise Unavailable("TRANSPORT_OR_JSON_ERROR")
    success, value = outcome[0]
    if not success:
        raise value
    return value


def _fetch_blocking(url, deadline):
    """No caller-supplied URLs, Hub credentials or redirects; runtime egress only."""
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "SZL-Estate-Public-Inventory/1"})
    try:
        if time.monotonic() >= deadline:
            raise Unavailable("TIME_BUDGET", stop=True)
        opener = build_opener(ProxyHandler(), NoRedirect())
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Unavailable("TIME_BUDGET", stop=True)
        with opener.open(request, timeout=remaining) as response:
            if time.monotonic() >= deadline:
                raise Unavailable("TIME_BUDGET", stop=True)
            if response.status != 200 or response.headers.get_content_type() != "application/json":
                raise Unavailable("INVALID_HTTP_OR_MIME")
            raw = bytearray()
            while True:
                if time.monotonic() >= deadline:
                    raise Unavailable("TIME_BUDGET", stop=True)
                chunk = response.read1(min(65536, MAX_BYTES + 1 - len(raw)))
                if time.monotonic() >= deadline:
                    raise Unavailable("TIME_BUDGET", stop=True)
                raw.extend(chunk)
                if len(raw) > MAX_BYTES:
                    raise Unavailable("BODY_LIMIT")
                if not chunk:
                    break
            return decode_inventory(raw), response.headers.get("Link", "")
    except HTTPError as error:
        with error:
            retry = error.headers.get("Retry-After", "")
            # Never retry a throttled request within this refresh.
            wait = retry_after_seconds(retry)
            raise Unavailable(f"HTTP_{error.code}", wait, error.code in (403, 429)) from None
    except (URLError, TimeoutError, OSError, UnicodeError, ValueError, RecursionError):
        raise Unavailable("TRANSPORT_OR_JSON_ERROR") from None


def params(kind):
    result = {"author": ORG, "limit": str(PAGE_SIZE)}
    if kind == "models":
        result["full"] = "true"
    return result


def checked_url(kind, url, require_cursor=False):
    try:
        parsed = urlsplit(url)
        actual = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        raise Unavailable("INVALID_PAGINATION") from None
    if (parsed.scheme != "https" or parsed.netloc != "huggingface.co"
            or parsed.path != f"/api/{kind}" or parsed.fragment
            or len(actual) != len(dict(actual))):
        raise Unavailable("INVALID_PAGINATION")
    values = dict(actual)
    expected = params(kind)
    if any(values.get(k) != v for k, v in expected.items()):
        raise Unavailable("INVALID_PAGINATION_SCOPE")
    if set(values) - set(expected) - {"cursor"}:
        raise Unavailable("INVALID_PAGINATION_SCOPE")
    if require_cursor and not values.get("cursor"):
        raise Unavailable("MISSING_CURSOR")
    if len(url) > 8192:
        raise Unavailable("PAGINATION_LIMIT")
    return url


def next_link(kind, header):
    if not header:
        return None
    # Accept exactly the provider's documented/observed next-link form.
    if not isinstance(header, str) or len(header) > 16384:
        raise Unavailable("INVALID_LINK")
    matches = re.findall(r'<([^<>]+)>\s*;\s*rel\s*=\s*"next"', header)
    # Unrecognized/ambiguous Link metadata is not evidence of completion.
    if len(matches) != 1 or not re.fullmatch(r'\s*<[^<>]+>\s*;\s*rel\s*=\s*"next"\s*', header):
        raise Unavailable("INVALID_LINK")
    return checked_url(kind, matches[0], require_cursor=True)


def parse_time(value):
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.astimezone(timezone.utc) if result.tzinfo else None
    except (ValueError, OverflowError):
        return None


def number(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def collect_kind(kind, transport, deadline):
    url = checked_url(kind, ORIGIN + f"/api/{kind}?" + urlencode(params(kind)))
    visited, rows = set(), {}
    for page in range(MAX_PAGES):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Unavailable("TIME_BUDGET", stop=True)
        if url in visited:
            raise Unavailable("PAGINATION_LOOP")
        visited.add(url)
        payload, header = transport(url, min(8, remaining))
        if time.monotonic() >= deadline:
            raise Unavailable("TIME_BUDGET", stop=True)
        if not isinstance(payload, list) or len(payload) > PAGE_SIZE:
            raise Unavailable("INVALID_PAGE")
        for row in payload:
            if not isinstance(row, dict):
                raise Unavailable("INVALID_ROW")
            rid = row.get("id")
            if (not isinstance(rid, str) or not rid.startswith(ORG + "/")
                    or not SLUG.fullmatch(rid[len(ORG) + 1:]) or row.get("private") is not False):
                raise Unavailable("INVALID_PUBLIC_SCOPE")
            if rid in rows:
                raise Unavailable("DUPLICATE_ID")
            rows[rid] = {"id": rid, "likes": number(row.get("likes")),
                         "downloads": number(row.get("downloads")),
                         "modified": parse_time(row.get("lastModified"))}
        url = next_link(kind, header)
        if url is None:
            if time.monotonic() >= deadline:
                raise Unavailable("TIME_BUDGET", stop=True)
            return list(rows.values()), page + 1
        if not payload:
            raise Unavailable("EMPTY_PAGE_WITH_CURSOR")
    raise Unavailable("PAGE_CAP")


def snapshot(transport=fetch, now=None):
    start = now or datetime.now(timezone.utc)
    deadline = time.monotonic() + REQUEST_BUDGET
    result = {"schema": "szl.public-inventory/v1", "scope": "public HF organization listings only",
              "org": ORG, "observed_from": start.isoformat(), "counts": {}, "latest_models": [],
              "models_updated_24h": None, "latest_models_complete": False, "state": "COMPLETE"}
    retry = 0
    stopped = False
    for kind in KINDS:
        if stopped:
            result["counts"][kind] = {"state": "UNKNOWN", "count": None, "reason": "UPSTREAM_STOP"}
            result["state"] = "PARTIAL"
            continue
        try:
            items, pages = collect_kind(kind, transport, deadline)
            result["counts"][kind] = {"state": "OBSERVED", "count": len(items), "pages": pages}
            if kind == "models":
                dated = [row for row in items if row["modified"] is not None and row["modified"] <= start]
                complete = len(dated) == len(items)
                result["latest_models_complete"] = complete
                if complete:
                    result["models_updated_24h"] = sum(row["modified"] >= start - timedelta(hours=24) for row in dated)
                else:
                    result["state"] = "PARTIAL"
                for row in sorted(dated, key=lambda x: (x["modified"], x["id"]), reverse=True)[:15]:
                    result["latest_models"].append({**row, "modified": row["modified"].isoformat()})
        except Unavailable as error:
            result["state"] = "PARTIAL"
            retry = max(retry, error.retry_after)
            stopped = error.stop
            result["counts"][kind] = {"state": "UNKNOWN", "count": None, "reason": error.reason}
    result["observed_until"] = (now or datetime.now(timezone.utc)).isoformat()
    result["snapshot_sha256"] = sha256(json.dumps(result, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return result, retry


class Cache:
    """Per-process refresh lock; one upstream refresh per TTL, no stale success."""
    def __init__(self, collector=snapshot, clock=time.monotonic):
        self.collector, self.clock = collector, clock
        self.lock, self.value, self.until = threading.Lock(), None, 0
        self.retry_at = 0

    def get(self, refresh=True):
        now = self.clock()
        if self.value is not None and now < self.until:
            return self.value
        if not refresh or now < self.retry_at or not self.lock.acquire(blocking=False):
            return None
        try:
            now = self.clock()
            if self.value is not None and now < self.until:
                return self.value
            if now < self.retry_at:
                return None
            value, retry = self.collector()
            finished = self.clock()
            self.value = value
            self.until = finished + TTL
            self.retry_at = finished + max(TTL, retry)
            return value
        finally:
            self.lock.release()


STYLE = """body{font-family:system-ui,sans-serif;max-width:1100px;margin:auto;padding:1.25rem;background:#0b1220;color:#f1f5f9}a{color:#99d9ff}h1{font-size:clamp(1.5rem,4vw,2.25rem)}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:1rem}.card{border:1px solid #64748b;border-radius:12px;padding:1rem;background:#182338}.number{font-size:2rem;font-weight:bold}.muted{color:#cbd5e1}.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%}th,td{padding:.75rem;text-align:left;border-bottom:1px solid #64748b}caption{text-align:left;font-weight:bold;margin:1rem 0}a:focus-visible{outline:3px solid #facc15}"""


def display(value):
    return "UNKNOWN" if value is None else escape(str(value))


def render(value):
    data = value or {"state": "UNKNOWN", "counts": {}, "latest_models": []}
    cards = "".join(f'<article class="card"><h2>{kind.title()}</h2><p class="number">{display(data["counts"].get(kind, {}).get("count"))}</p><p>{display(data["counts"].get(kind, {}).get("reason",data["counts"].get(kind, {}).get("state")))}</p></article>' for kind in KINDS)
    cards += f'<article class="card"><h2>Updated in 24h</h2><p class="number">{display(data.get("models_updated_24h"))}</p></article>'
    ordering = "" if data.get("latest_models_complete") is True else (
        '<p role="status">Model ordering incomplete. Only valid dated observations are shown.</p>')
    rows = "".join(f'<tr><th scope="row">{escape(x["id"])}</th><td>{display(x["likes"])}</td><td>{display(x["downloads"])}</td><td>{display(x["modified"])}</td></tr>' for x in data["latest_models"])
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>SZL public estate observatory</title><link rel="stylesheet" href="/style.css"></head><body><main><h1>SZL public estate observatory</h1><p class="muted">Public Hugging Face listings · not the authenticated estate inventory</p><p role="status">Evidence state: {display(data["state"])} · observed {display(data.get("observed_until"))}</p><div class="cards">{cards}</div><p>Source: <a href="https://huggingface.co/SZLHOLDINGS">SZLHOLDINGS</a>. Counts are observed listing membership, not training, unique users or revenue. Snapshot listing is not atomic.</p>{ordering}<div class="scroll"><table><caption>Latest observed models (up to 15; 24h metric uses all complete dated listings)</caption><thead><tr><th scope="col">Model</th><th scope="col">Likes</th><th scope="col">Downloads</th><th scope="col">Modified UTC</th></tr></thead><tbody>{rows}</tbody></table></div><p><a href="/api/snapshot">JSON evidence</a> · Digest: {display(data.get("snapshot_sha256"))}</p></main></body></html>""".encode()


def make_app(cache=None):
    source = cache or Cache()
    def app(environ, start_response):
        path, method = environ.get("PATH_INFO", ""), environ.get("REQUEST_METHOD", "")
        status = "200 OK"
        mime = "application/json; charset=utf-8"
        if method != "GET":
            status, body = "405 Method Not Allowed", b'{"status":"METHOD_NOT_ALLOWED"}'
        elif path == "/healthz":
            body = b'{"status":"ALIVE"}'
        elif path == "/style.css":
            mime, body = "text/css; charset=utf-8", STYLE.encode()
        elif path in ("/", "/api/snapshot", "/readyz"):
            value = source.get(refresh=path != "/readyz")
            if not value or value["state"] != "COMPLETE":
                status = "503 Service Unavailable"
            if path == "/":
                mime, body = "text/html; charset=utf-8", render(value)
            elif path == "/readyz":
                body = json.dumps({"status":"READY" if status.startswith("200") else "NOT_READY"}).encode()
            else:
                body = json.dumps(value or {"state":"UNKNOWN","reason":"NO_FRESH_SNAPSHOT"}, allow_nan=False).encode()
        else:
            status, body = "404 Not Found", b'{"status":"NOT_FOUND"}'
        headers = [("Content-Type", mime), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
                   ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy","no-referrer"),
                   ("Content-Security-Policy", "default-src 'none'; style-src 'self'; base-uri 'none'; frame-ancestors 'none'")]
        if status.startswith("405"):
            headers.append(("Allow", "GET"))
        start_response(status, headers)
        return [body]
    return app


application = make_app()

if __name__ == "__main__":
    from wsgiref.simple_server import make_server
    # Local verification only. A production WSGI runner/reverse proxy is separate.
    with make_server("127.0.0.1", 8000, application) as server:
        server.serve_forever()
