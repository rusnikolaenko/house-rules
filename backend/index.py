"""House Rules — seal service.

A Yandex Cloud Function (Python 3.12, no dependencies) with these routes:

    GET  <function-url>            -> {"seals": {"ruslan": {...} | null, "wonder": {...} | null}}
    POST <function-url>  {"party": "wonder", "word": "..."}
        The first word anyone sends for a party becomes that party's secret
        word (remembered as a salted hash in WORDS_PATH) and seals right
        away. Every later call for that party must repeat the same word.
                                   -> 200 {"seals": ...}   sealed now
                                   -> 403 {"error": "wrong_word"}
                                   -> 409 {"error": "already_sealed", "seals": ...}

    POST <function-url>  {"action": "book.read" | "book.add" | "book.update", "party": ..., "word": ..., ...}
        The Book of Complaints & Suggestions (see "book" below). Only 8th Wonder
        ("wonder") may write in it, only Ruslan may answer, both may read.

    POST <function-url>  {"action": "library.list" | "library.upload" | "library.commit" | "library.edit" |
                          "library.remove", "party": ..., "word": ..., ...}
        The Royal Library (see "library" below): Ruslan uploads books, both see the shelf.

    GET|POST <function-url>?kindle=1
        The library as a plain HTML page for the browser of a Kindle (see "the Kindle's page").

Seals live in SEALS_PATH, word hashes in WORDS_PATH — both in the site's
GitHub repository, so every seal and every word registration is a commit.
The secret words themselves are never stored, only salted SHA-256 hashes.

The book lives in BOOK_PATH in the same (public) repository, so it is stored
encrypted as a whole: only this function, holding BOOK_KEY, can read it.

The library's books are not in the repository at all: they live in a private
Yandex Object Storage bucket, and the page gets short-lived signed links to them.

Environment variables:
    GITHUB_TOKEN    fine-grained token, "Contents: Read and write" on the site repo
    GITHUB_REPO     "owner/house-rules"
    GITHUB_BRANCH   branch GitHub Pages serves (default "main")
    SEALS_PATH      seals file in the repo (default "seals.json")
    WORDS_PATH      word-hash file in the repo (default "words.json")
    SEAL_SALT       random salt shared by both parties — not secret itself
    BOOK_KEY        long random secret that encrypts the book (keep it only here)
    BOOK_PATH       encrypted book file in the repo (default "book.json")
    LIBRARY_BUCKET      the private Object Storage bucket with the books
    LIBRARY_KEY_ID      static access key of a service account with the storage.editor role
    LIBRARY_KEY_SECRET  its secret
    ALLOWED_ORIGIN  the site's origin, e.g. "https://owner.github.io" (default "*")

Without GITHUB_TOKEN the service keeps the files locally (LOCAL_SEALS_FILE /
LOCAL_WORDS_FILE / LOCAL_BOOK_FILE, and LOCAL_LIBRARY_DIR for the library's
bucket) — that is what dev_server.py and the tests use.

To let someone pick a new word, open WORDS_PATH in the repo, set their entry
back to null, and commit — same as resetting a seal in SEALS_PATH.
"""

import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

PARTIES = ("ruslan", "wonder")
MAX_WORD = 200


# --------------------------------------------------------------------- words

def normalize(word):
    """Phones love to capitalise the first letter and add a trailing space."""
    return " ".join(str(word).split()).casefold()


def word_hash(salt, word):
    return hashlib.sha256((salt + normalize(word)).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------- stores

def empty_seals():
    return {p: None for p in PARTIES}


def clean_seals(seals):
    out = empty_seals()
    if isinstance(seals, dict):
        for p in PARTIES:
            v = seals.get(p)
            if isinstance(v, dict) and isinstance(v.get("at"), str):
                out[p] = {"at": v["at"]}
    return out


def empty_words():
    return {p: None for p in PARTIES}


def clean_words(words):
    out = empty_words()
    if isinstance(words, dict):
        for p in PARTIES:
            v = words.get(p)
            if isinstance(v, str) and v:
                out[p] = v
    return out


class Conflict(Exception):
    """The stored file changed between our read and our write."""


class LocalStore:
    def __init__(self, path):
        self.path = path

    def read_raw(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                return json.load(f), None
        except (FileNotFoundError, ValueError):
            return {}, None

    def write(self, data, version, message):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")


class GitHubStore:
    API = "https://api.github.com"

    def __init__(self, token, repo, branch, path):
        self.token, self.repo, self.branch, self.path = token, repo, branch, path

    def _request(self, method, url, payload=None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": "Bearer " + self.token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "house-rules-seals",
            "Content-Type": "application/json",
        })
        with urllib.request.urlopen(req, timeout=8) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _url(self):
        return "%s/repos/%s/contents/%s" % (self.API, self.repo, self.path)

    def read_raw(self):
        try:
            doc = self._request("GET", self._url() + "?ref=" + self.branch)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return {}, None
            raise
        raw = base64.b64decode(doc.get("content", "")).decode("utf-8") or "{}"
        return json.loads(raw), doc.get("sha")

    def write(self, data, version, message):
        body = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        payload = {
            "message": message,
            "content": base64.b64encode(body.encode("utf-8")).decode("ascii"),
            "branch": self.branch,
        }
        if version:
            payload["sha"] = version
        try:
            self._request("PUT", self._url(), payload)
        except urllib.error.HTTPError as e:
            if e.code in (409, 422):
                raise Conflict() from e
            raise


def _make_store(path, local_path):
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        return GitHubStore(
            token,
            os.environ["GITHUB_REPO"].strip(),
            os.environ.get("GITHUB_BRANCH", "main").strip() or "main",
            path,
        )
    return LocalStore(local_path)


def make_seal_store():
    return _make_store(
        os.environ.get("SEALS_PATH", "seals.json").strip() or "seals.json",
        os.environ.get("LOCAL_SEALS_FILE", "seals.local.json"),
    )


def make_word_store():
    return _make_store(
        os.environ.get("WORDS_PATH", "words.json").strip() or "words.json",
        os.environ.get("LOCAL_WORDS_FILE", "words.local.json"),
    )


def make_book_store():
    return _make_store(
        os.environ.get("BOOK_PATH", "book.json").strip() or "book.json",
        os.environ.get("LOCAL_BOOK_FILE", "book.local.json"),
    )


# --------------------------------------------------------------------- book
#
# The Book of Complaints & Suggestions. 8th Wonder writes petitions (complaints,
# suggestions, thanks); Ruslan gives each one a status and, if he likes, a reply.
# The repository is public, so the whole book is encrypted before it is written:
# a keystream from HMAC-SHA256 in counter mode, XORed with the JSON, then an
# HMAC-SHA256 tag over the result (encrypt-then-MAC). Standard library only,
# like the rest of this function. A new random nonce is used for every write.

WRITER, KEEPER = "wonder", "ruslan"
BOOK_KINDS = ("complaint", "suggestion", "thanks")
BOOK_STATUSES = ("new", "review", "accepted", "done", "declined")
MAX_TEXT = 1000
MAX_REPLY = 500
MAX_ENTRIES = 500


class BookUnreadable(Exception):
    """Wrong BOOK_KEY, or the file was changed by hand."""


def _b64(raw):
    return base64.b64encode(raw).decode("ascii")


def _book_keys(secret):
    master = hashlib.sha256(("house-rules-book/v1:" + secret).encode("utf-8")).digest()
    return (hmac.new(master, b"encrypt", hashlib.sha256).digest(),
            hmac.new(master, b"authenticate", hashlib.sha256).digest())


def _keystream(key, nonce, length):
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        counter += 1
    return bytes(out[:length])


def encrypt_book(secret, book):
    plain = json.dumps(book, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    enc_key, mac_key = _book_keys(secret)
    nonce = os.urandom(16)
    data = bytes(a ^ b for a, b in zip(plain, _keystream(enc_key, nonce, len(plain))))
    tag = hmac.new(mac_key, b"v1" + nonce + data, hashlib.sha256).digest()
    return {"v": 1, "nonce": _b64(nonce), "data": _b64(data), "tag": _b64(tag)}


def empty_book():
    return {"next": 1, "entries": []}


def decrypt_book(secret, doc):
    if not doc:
        return empty_book()
    try:
        nonce = base64.b64decode(doc["nonce"])
        data = base64.b64decode(doc["data"])
        tag = base64.b64decode(doc["tag"])
    except (KeyError, TypeError, ValueError) as e:
        raise BookUnreadable() from e
    enc_key, mac_key = _book_keys(secret)
    expected = hmac.new(mac_key, b"v1" + nonce + data, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, tag):
        raise BookUnreadable()
    plain = bytes(a ^ b for a, b in zip(data, _keystream(enc_key, nonce, len(data))))
    book = json.loads(plain.decode("utf-8"))
    if not isinstance(book, dict) or not isinstance(book.get("entries"), list):
        raise BookUnreadable()
    book.setdefault("next", len(book["entries"]) + 1)
    return book


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clean_text(text, limit):
    lines = [" ".join(line.split()) for line in str(text).replace("\r\n", "\n").split("\n")]
    out, blank = [], 0
    for line in lines:                       # at most one empty line in a row
        blank = blank + 1 if not line else 0
        if blank <= 1:
            out.append(line)
    return "\n".join(out).strip()[:limit]


def verify_word(word_store, party, word):
    """True only if `word` is this party's already registered secret word. Never registers one."""
    salt = os.environ.get("SEAL_SALT", "")
    if not salt:
        return False
    existing = clean_words(word_store.read_raw()[0])[party]
    return bool(existing) and hmac.compare_digest(word_hash(salt, word), existing)


def book_action(book_store, action, party, data):
    """Runs one book action for a party whose word is already checked. Returns (status, payload)."""
    secret = os.environ.get("BOOK_KEY", "")
    if not secret:
        return 503, {"error": "book_not_configured"}
    if action == "book.add" and party != WRITER:
        return 403, {"error": "not_allowed"}
    if action == "book.update" and party != KEEPER:
        return 403, {"error": "not_allowed"}

    if action == "book.add":
        kind = data.get("kind")
        text = _clean_text(data.get("text") or "", MAX_TEXT) if isinstance(data.get("text"), str) else ""
        if kind not in BOOK_KINDS or not text:
            return 400, {"error": "bad_request"}
    if action == "book.update":
        entry_id, status, reply = data.get("id"), data.get("status"), data.get("reply")
        if not isinstance(entry_id, int) or (status is not None and status not in BOOK_STATUSES) \
                or (reply is not None and not isinstance(reply, str)) or (status is None and reply is None):
            return 400, {"error": "bad_request"}

    for attempt in range(2):
        raw, version = book_store.read_raw()
        book = decrypt_book(secret, raw)
        if action == "book.read":
            return 200, {"role": party, "entries": book["entries"]}
        if action == "book.add":
            if len(book["entries"]) >= MAX_ENTRIES:
                return 507, {"error": "book_full"}
            new_id = int(book.get("next") or 1)
            book["entries"].append({"id": new_id, "kind": kind, "text": text, "at": _now(),
                                    "status": "new", "reply": "", "updated": None})
            book["next"] = new_id + 1
        else:
            entry = next((e for e in book["entries"] if e.get("id") == entry_id), None)
            if entry is None:
                return 404, {"error": "no_such_entry"}
            if status is not None:
                entry["status"] = status
            if reply is not None:
                entry["reply"] = _clean_text(reply, MAX_REPLY)
            entry["updated"] = _now()
        try:
            book_store.write(encrypt_book(secret, book), version, "Update the book")
            payload = {"role": party, "entries": book["entries"]}
            if action == "book.add":
                payload["id"] = new_id
            return 200, payload
        except Conflict:
            if attempt:
                raise
    raise RuntimeError("unreachable")


# --------------------------------------------------------------------- http


# ------------------------------------------------------------------ library
#
# The Royal Library: books (MOBI, AZW3) that Ruslan uploads and 8th Wonder downloads, also straight from the
# browser of her Kindle. The files live in a private Yandex Object Storage bucket, never in the public
# repository. A function can't send back more than 3.5 MB, so it hands out short-lived signed links (AWS
# Signature V4, which Object Storage speaks) and the browser talks to the bucket itself: the page uploads
# there, the Kindle downloads from there. The catalogue is a JSON file in the same bucket.

LIBRARY_FORMATS = {                               # what a Kindle's browser is willing to download
    "mobi": "application/x-mobipocket-ebook",
    "azw3": "application/vnd.amazon.mobi8-ebook",
    "azw": "application/vnd.amazon.ebook",
    "prc": "application/x-mobipocket-ebook",
}
MAX_BOOK_BYTES = 100 * 1024 * 1024
MAX_COVER_BYTES = 512 * 1024
MAX_BOOKS = 1000
MAX_FIELD = 200
LINK_SECONDS = 3600                               # a download link works for an hour
UPLOAD_SECONDS = 1800
CATALOG_KEY = "catalog.json"
SEEN_KEY = "seen-wonder.json"


def _q(s):
    return urllib.parse.quote(s, safe="-_.~")


def presign_url(method, host, path, key_id, secret, region, when, expires, extra=None, scheme="https"):
    """A URL signed with AWS Signature V4 in its query string (only the host header signed, UNSIGNED-PAYLOAD)."""
    amz_date = when.strftime("%Y%m%dT%H%M%SZ")
    day = when.strftime("%Y%m%d")
    scope = "%s/%s/s3/aws4_request" % (day, region)
    query = {
        "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
        "X-Amz-Credential": "%s/%s" % (key_id, scope),
        "X-Amz-Date": amz_date,
        "X-Amz-Expires": str(int(expires)),
        "X-Amz-SignedHeaders": "host",
    }
    query.update(extra or {})
    canonical_query = "&".join("%s=%s" % (_q(k), _q(v)) for k, v in sorted(query.items()))
    canonical_uri = urllib.parse.quote(path, safe="/~")
    canonical = "\n".join([method, canonical_uri, canonical_query, "host:%s\n" % host, "host", "UNSIGNED-PAYLOAD"])
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode("utf-8")).hexdigest()])
    k = ("AWS4" + secret).encode("utf-8")
    for part in (day, region, "s3", "aws4_request"):
        k = hmac.new(k, part.encode("utf-8"), hashlib.sha256).digest()
    sig = hmac.new(k, to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    return "%s://%s%s?%s&X-Amz-Signature=%s" % (scheme, host, canonical_uri, canonical_query, sig)


def content_disposition(ascii_name, full_name):
    return "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (ascii_name, urllib.parse.quote(full_name, safe=""))


class ObjectStore:
    """Yandex Object Storage through signed URLs: the same signing serves the page's links and our own calls."""

    def __init__(self, endpoint, region, bucket, key_id, secret):
        u = urllib.parse.urlparse(endpoint)
        self.scheme, self.host = u.scheme or "https", u.netloc or u.path
        self.region, self.bucket, self.key_id, self.secret = region, bucket, key_id, secret

    def url(self, method, key, expires, extra=None):
        return presign_url(method, self.host, "/%s/%s" % (self.bucket, key), self.key_id, self.secret,
                           self.region, datetime.now(timezone.utc), expires, extra, self.scheme)

    def _call(self, method, key, data=None, ctype=None):
        req = urllib.request.Request(self.url(method, key, 300), data=data, method=method)
        if ctype:
            req.add_header("Content-Type", ctype)
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.read(), resp.headers

    def get_json(self, key):
        try:
            raw, _ = self._call("GET", key)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise
        return json.loads(raw.decode("utf-8"))

    def put_json(self, key, data):
        self._call("PUT", key, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json")

    def size(self, key):
        try:
            _, headers = self._call("HEAD", key)
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                return None
            raise
        return int(headers.get("Content-Length") or 0)

    def delete(self, key):
        try:
            self._call("DELETE", key)
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise

    def download_url(self, key, ascii_name, full_name, ctype):
        return self.url("GET", key, LINK_SECONDS, {
            "response-content-disposition": content_disposition(ascii_name, full_name),
            "response-content-type": ctype,
        })

    def view_url(self, key):
        return self.url("GET", key, LINK_SECONDS)

    def upload_url(self, key):
        return self.url("PUT", key, UPLOAD_SECONDS)


class LocalObjectStore:
    """The same, in a folder, for dev_server.py and the tests. Its links point at dev_server's /_lib/."""

    def __init__(self, folder, secret="local-library"):
        self.folder, self.secret = folder, secret

    def _path(self, key):
        if ".." in key or key.startswith("/"):
            raise ValueError("bad key")
        return os.path.join(self.folder, *key.split("/"))

    def get_json(self, key):
        try:
            with open(self._path(key), encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, ValueError):
            return None

    def put_json(self, key, data):
        self.put_bytes(key, json.dumps(data, ensure_ascii=False).encode("utf-8"))

    def put_bytes(self, key, data):
        path = self._path(key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)

    def read_bytes(self, key):
        with open(self._path(key), "rb") as f:
            return f.read()

    def size(self, key):
        try:
            return os.path.getsize(self._path(key))
        except OSError:
            return None

    def delete(self, key):
        try:
            os.remove(self._path(key))
        except OSError:
            pass

    def sign(self, method, key, exp, name=""):
        return hmac.new(self.secret.encode(), ("%s|%s|%s|%s" % (method, key, exp, name)).encode("utf-8"),
                        hashlib.sha256).hexdigest()[:32]

    def _link(self, method, key, seconds, name=""):
        exp = str(int(time.time()) + seconds)
        q = {"m": method, "exp": exp, "sig": self.sign(method, key, exp, name)}
        if name:
            q["name"] = name
        return "/_lib/%s?%s" % (urllib.parse.quote(key), urllib.parse.urlencode(q))

    def check(self, method, key, query):
        """For dev_server: is this /_lib/ link genuine and still valid? Returns the download name ("" if none)."""
        exp, name = query.get("exp", ""), query.get("name", "")
        if query.get("m") != method or not exp.isdigit() or int(exp) < time.time():
            return None
        if not hmac.compare_digest(self.sign(method, key, exp, name), query.get("sig", "")):
            return None
        return name

    def download_url(self, key, ascii_name, full_name, ctype):
        return self._link("GET", key, LINK_SECONDS, ascii_name)

    def view_url(self, key):
        return self._link("GET", key, LINK_SECONDS)

    def upload_url(self, key):
        return self._link("PUT", key, UPLOAD_SECONDS)


def make_library():
    bucket = os.environ.get("LIBRARY_BUCKET", "").strip()
    key_id = os.environ.get("LIBRARY_KEY_ID", "").strip()
    secret = os.environ.get("LIBRARY_KEY_SECRET", "").strip()
    if bucket and key_id and secret:
        return ObjectStore(os.environ.get("LIBRARY_ENDPOINT", "https://storage.yandexcloud.net").strip(),
                           os.environ.get("LIBRARY_REGION", "ru-central1").strip(), bucket, key_id, secret)
    folder = os.environ.get("LOCAL_LIBRARY_DIR", "").strip()
    if folder:
        return LocalObjectStore(folder, os.environ.get("BOOK_KEY", "local-library"))
    return None


_RU = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
               ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s",
                "t", "u", "f", "h", "ts", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya"]))


def slug(text):
    out = []
    for ch in str(text).lower():
        if ch in _RU:
            out.append(_RU[ch])
        elif ch.isascii() and ch.isalnum():
            out.append(ch)
        else:
            out.append("-")
    return re.sub("-+", "-", "".join(out)).strip("-")[:60] or "book"


def _field(value):
    return " ".join(value.split())[:MAX_FIELD] if isinstance(value, str) else ""


def read_catalog(store):
    raw = store.get_json(CATALOG_KEY) or {}
    books = [b for b in raw.get("books") or [] if isinstance(b, dict) and isinstance(b.get("id"), int)]
    nxt = raw.get("next") if isinstance(raw.get("next"), int) else max([b["id"] for b in books] + [0]) + 1
    return {"next": nxt, "books": books}


def book_view(store, b, since=None):
    fmt = b.get("format") if b.get("format") in LIBRARY_FORMATS else "mobi"
    title = b.get("title") or "Untitled"
    return {
        "id": b["id"], "title": title, "author": b.get("author") or "", "format": fmt, "size": b.get("size") or 0,
        "added": b.get("added"), "new": bool(since is not None and (b.get("added") or "") > since),
        "url": store.download_url(b["file"], "%s.%s" % (slug(title), fmt), "%s.%s" % (title, fmt), LIBRARY_FORMATS[fmt]),
        "cover": store.view_url(b["cover"]) if b.get("cover") else None,
    }


def shelf(store, since=None):
    books = sorted(read_catalog(store)["books"], key=lambda b: b["id"], reverse=True)
    return [book_view(store, b, since) for b in books]


def _token_key():
    secret = os.environ.get("LIBRARY_KEY_SECRET") or os.environ.get("BOOK_KEY") or ""
    return hmac.new(secret.encode("utf-8"), b"house-rules/kindle-token/v1", hashlib.sha256).digest() if secret else b""


def kindle_token(word_store, party):
    """A link token for the Kindle: who it is, tied to the current secret word (a new word revokes it)."""
    key = _token_key()
    existing = clean_words(word_store.read_raw()[0])[party]
    if not key or not existing:
        return ""
    mac = hmac.new(key, ("%s|%s" % (party, existing)).encode("utf-8"), hashlib.sha256).digest()
    return party[0] + base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")[:32]


def party_of_token(word_store, token):
    if not isinstance(token, str) or len(token) < 10:
        return None
    for party in PARTIES:
        good = kindle_token(word_store, party)
        if good and hmac.compare_digest(good, token):
            return party
    return None


def _seen(store, party, touch):
    """When 8th Wonder last looked at the shelf (what is "new" for her); her look moves it forward."""
    if party != WRITER:
        return None
    prev = (store.get_json(SEEN_KEY) or {}).get("at") or ""
    if touch:
        store.put_json(SEEN_KEY, {"at": _now()})
    return prev


def library_action(store, word_store, action, party, data):
    if store is None:
        return 503, {"error": "library_not_configured"}
    if action == "library.list":
        since = _seen(store, party, touch=True)
        return 200, {"role": party, "books": shelf(store, since), "kindle": kindle_token(word_store, party)}
    if party != KEEPER:
        return 403, {"error": "not_allowed"}

    if action == "library.upload":
        fmt = str(data.get("format") or "").lower()
        size, cover = data.get("size"), data.get("cover_size")
        if fmt not in LIBRARY_FORMATS or not isinstance(size, int) or not 0 < size <= MAX_BOOK_BYTES:
            return 400, {"error": "bad_request"}
        if cover is not None and (not isinstance(cover, int) or not 0 < cover <= MAX_COVER_BYTES):
            return 400, {"error": "bad_request"}
        if len(read_catalog(store)["books"]) >= MAX_BOOKS:
            return 507, {"error": "library_full"}
        upload = secrets.token_hex(6)
        file_key = "books/%s.%s" % (upload, fmt)
        out = {"upload": upload, "file": {"url": store.upload_url(file_key), "type": LIBRARY_FORMATS[fmt]}, "cover": None}
        if cover is not None:
            out["cover"] = {"url": store.upload_url("covers/%s.png" % upload), "type": "image/png"}
        return 200, out

    if action == "library.commit":
        upload, fmt = data.get("upload"), str(data.get("format") or "").lower()
        title, author = _field(data.get("title")), _field(data.get("author"))
        if not isinstance(upload, str) or not re.fullmatch(r"[0-9a-f]{12}", upload) or fmt not in LIBRARY_FORMATS or not title:
            return 400, {"error": "bad_request"}
        file_key, cover_key = "books/%s.%s" % (upload, fmt), "covers/%s.png" % upload
        size = store.size(file_key)
        if not size:
            return 409, {"error": "upload_missing"}
        cat = read_catalog(store)
        if any(b.get("file") == file_key for b in cat["books"]):
            return 200, {"role": party, "books": shelf(store)}
        book_id = cat["next"]
        cat["books"].append({"id": book_id, "title": title, "author": author, "format": fmt, "size": size,
                             "file": file_key, "cover": cover_key if store.size(cover_key) else None, "added": _now()})
        cat["next"] = book_id + 1
        store.put_json(CATALOG_KEY, cat)
        return 200, {"role": party, "books": shelf(store), "id": book_id}

    if action in ("library.edit", "library.remove"):
        book_id = data.get("id")
        cat = read_catalog(store)
        b = next((x for x in cat["books"] if x["id"] == book_id), None) if isinstance(book_id, int) else None
        if b is None:
            return 404, {"error": "no_such_book"}
        if action == "library.edit":
            title, author = _field(data.get("title")), _field(data.get("author"))
            if not title:
                return 400, {"error": "bad_request"}
            b["title"], b["author"] = title, author
        else:
            store.delete(b["file"])
            if b.get("cover"):
                store.delete(b["cover"])
            cat["books"].remove(b)
        store.put_json(CATALOG_KEY, cat)
        return 200, {"role": party, "books": shelf(store)}
    return 400, {"error": "bad_request"}


# ------------------------------------------------------------------ the Kindle's page
#
# The browser on a Kindle is slow and, on older models, an old WebKit: so this page is plain HTML made
# here, black on white, big tap targets, no scripts. kindle.html on the site posts the secret word to
# "?kindle=1"; the answer is the shelf with download links. Its link "?kindle=1&t=..." opens the shelf
# without the word (bookmark it, or let kindle.html remember it).

KINDLE_CSS = """
body{margin:16px;font-family:Georgia,serif;font-size:22px;line-height:1.35;color:#000;background:#fff}
h1{margin:0 0 4px;font-size:32px}
.sub{margin:0 0 20px;font-size:18px}
form p{margin:0 0 12px}
input,select{font-size:22px;padding:8px;border:2px solid #000;background:#fff;color:#000}
input[type=password]{width:90%}
.btn{display:inline-block;padding:10px 18px;border:3px solid #000;background:#000;color:#fff;font-size:22px;text-decoration:none;font-weight:bold}
.err{margin:0 0 16px;padding:10px;border:3px solid #000;font-weight:bold}
ul{list-style:none;margin:0;padding:0}
li{margin:0 0 14px}
a.book{display:block;overflow:hidden;padding:12px;border:3px solid #000;color:#000;text-decoration:none}
a.book img{float:left;width:96px;height:144px;margin:0 14px 0 0;border:2px solid #000;image-rendering:pixelated}
.t{display:block;font-weight:bold;font-size:24px}
.a{display:block;margin-top:2px}
.m{display:block;margin-top:6px;font-size:16px}
.new{padding:0 6px;border:2px solid #000;font-weight:bold}
.foot{margin-top:24px;font-size:18px}
.foot a{color:#000}
"""


def _page(title, body, status=200):
    doc = ("<!DOCTYPE html><html><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width, "
           "initial-scale=1\"><meta name=\"robots\" content=\"noindex\"><title>%s</title><style>%s</style></head><body>%s"
           "</body></html>") % (html.escape(title), KINDLE_CSS, body)
    return {"statusCode": status, "headers": {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer"}, "body": doc}


def _mb(size):
    return "%.1f MB" % (size / 1048576.0) if size >= 104858 else "%d KB" % max(1, round(size / 1024.0))


def kindle_login(error="", back=""):
    err = '<p class="err">%s</p>' % html.escape(error) if error else ""
    body = ('<h1>Royal Library</h1><p class="sub">Books for the 8th Wonder, for this Kindle.</p>%s'
            '<form method="post" action="?kindle=1"><input type="hidden" name="back" value="%s">'
            '<p><label for="w">Secret word</label><br><input id="w" type="password" name="word" autocomplete="off"></p>'
            '<p><select name="party"><option value="wonder">8th Wonder</option><option value="ruslan">Ruslan</option></select></p>'
            '<p><input class="btn" type="submit" value="Open the library"></p></form>') % (err, html.escape(back, quote=True))
    return _page("Royal Library", body, 403 if error else 200)


def kindle_shelf(store, word_store, party, back=""):
    since = _seen(store, party, touch=True)
    books = shelf(store, since)
    token = kindle_token(word_store, party)
    items = []
    for b in books:
        cover = '<img src="%s" alt="">' % html.escape(b["cover"], quote=True) if b["cover"] else ""
        meta = "%s &middot; %s" % (b["format"].upper(), _mb(b["size"]))
        if b["new"]:
            meta += ' &middot; <span class="new">NEW</span>'
        items.append('<li><a class="book" href="%s">%s<span class="t">%s</span><span class="a">%s</span>'
                     '<span class="m">%s</span></a></li>' % (html.escape(b["url"], quote=True), cover,
                     html.escape(b["title"]), html.escape(b["author"]), meta))
    shelf_html = "<ul>%s</ul>" % "".join(items) if items else '<p class="err">The shelves are empty for now.</p>'
    count = len(books)
    remember = ""
    if token:
        link = "?kindle=1&t=" + token
        if back:
            remember = ('<p><a href="%s">Remember this Kindle</a>: next time kindle.html opens the shelf by itself.</p>'
                        % html.escape(back + "#t=" + token, quote=True))
        remember += '<p>Or bookmark <a href="%s">this shelf\'s own link</a>.</p>' % html.escape(link, quote=True)
    body = ('<h1>Royal Library</h1><p class="sub">%d %s. Tap a title and the book downloads to this Kindle; '
            'it then waits in the Library on the Home screen. The links work for an hour.</p>%s'
            '<div class="foot">%s<p><a href="?kindle=1">Lock</a></p></div>') % (
        count, "book" if count == 1 else "books", shelf_html, remember)
    return _page("Royal Library", body)


def _safe_back(back):
    """Only a link back to our own site, for the "Remember this Kindle" link."""
    origin = os.environ.get("ALLOWED_ORIGIN", "*").strip()
    if not isinstance(back, str) or not back.startswith("https://") and not back.startswith("http://localhost"):
        return ""
    if origin not in ("", "*") and not back.startswith(origin.rstrip("/") + "/"):
        return ""
    return back.split("#")[0][:300]


def kindle(event, word_store, store):
    method = (event.get("httpMethod") or "GET").upper()
    params = event.get("queryStringParameters") or {}
    if store is None:
        return _page("Royal Library", "<h1>Royal Library</h1><p class=\"err\">The library isn't set up yet.</p>", 503)
    if method == "POST":
        body = event.get("body") or ""
        if event.get("isBase64Encoded"):
            body = base64.b64decode(body).decode("utf-8", "replace")
        form = {k: v[0] for k, v in urllib.parse.parse_qs(body, keep_blank_values=True).items()}
        back = _safe_back(form.get("back", ""))
        party = form.get("party") if form.get("party") in PARTIES else WRITER
        word = form.get("word", "")
        if not word.strip() or len(word) > MAX_WORD or not verify_word(word_store, party, word):
            time.sleep(float(os.environ.get("WRONG_WORD_DELAY", "1")))
            return kindle_login("That's not the secret word.", back)
        return kindle_shelf(store, word_store, party, back)
    back = _safe_back(params.get("back", ""))
    party = party_of_token(word_store, params.get("t"))
    if params.get("t") and not party:
        return kindle_login("This shelf link is no longer valid. Type the secret word again.", back)
    if party:
        return kindle_shelf(store, word_store, party, back)
    return kindle_login("", back)


def cors_headers():
    return {
        "Access-Control-Allow-Origin": os.environ.get("ALLOWED_ORIGIN", "*").strip() or "*",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
        "Access-Control-Max-Age": "86400",
        "Vary": "Origin",
    }


def respond(status, payload=None):
    headers = cors_headers()
    headers["Cache-Control"] = "no-store"
    if payload is None:
        return {"statusCode": status, "headers": headers, "body": ""}
    headers["Content-Type"] = "application/json; charset=utf-8"
    return {"statusCode": status, "headers": headers, "body": json.dumps(payload, ensure_ascii=False)}


def read_body(event):
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8")
    return json.loads(body) if body else {}


def check_word(word_store, party, word):
    """True if `word` is (now, or already was) this party's secret word.

    The first call for a party registers its word; every later call must
    repeat it. Retries once on a write race, same pattern as seal().
    """
    salt = os.environ.get("SEAL_SALT", "")
    if not salt:
        return False
    h = word_hash(salt, word)
    for attempt in range(2):
        raw, version = word_store.read_raw()
        words = clean_words(raw)
        existing = words[party]
        if existing:
            return hmac.compare_digest(h, existing)
        words[party] = h
        try:
            word_store.write(words, version, "Set secret word: %s" % party)
            return True
        except Conflict:
            if attempt:
                raise
    raise RuntimeError("unreachable")


def seal(seal_store, party, now=None):
    """Write the seal; returns (status, seals). Retries once on a write race."""
    for attempt in range(2):
        raw, version = seal_store.read_raw()
        seals = clean_seals(raw)
        if seals[party]:
            return 409, seals
        at = (now or datetime.now(timezone.utc)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        seals[party] = {"at": at}
        try:
            seal_store.write(seals, version, "Seal: %s" % party)
            return 200, seals
        except Conflict:
            if attempt:
                raise
    raise RuntimeError("unreachable")


def handler(event, context=None, seal_store=None, word_store=None, book_store=None, library=None):
    method = (event.get("httpMethod") or "GET").upper()
    seal_store = seal_store or make_seal_store()
    word_store = word_store or make_word_store()
    try:
        if method == "OPTIONS":
            return respond(204)
        if "kindle" in (event.get("queryStringParameters") or {}):
            return kindle(event, word_store, library or make_library())
        if method == "GET":
            seals = clean_seals(seal_store.read_raw()[0])
            return respond(200, {"seals": seals})
        if method != "POST":
            return respond(405, {"error": "method_not_allowed"})

        try:
            data = read_body(event)
        except (ValueError, UnicodeDecodeError):
            return respond(400, {"error": "bad_json"})
        party = data.get("party") if isinstance(data, dict) else None
        word = data.get("word") if isinstance(data, dict) else None
        if party not in PARTIES or not isinstance(word, str) or not word.strip() or len(word) > MAX_WORD:
            return respond(400, {"error": "bad_request"})

        action = data.get("action")
        if isinstance(action, str) and action.startswith("library."):
            if action not in ("library.list", "library.upload", "library.commit", "library.edit", "library.remove"):
                return respond(400, {"error": "bad_request"})
            if not verify_word(word_store, party, word):
                time.sleep(float(os.environ.get("WRONG_WORD_DELAY", "1")))
                return respond(403, {"error": "wrong_word"})
            status, payload = library_action(library or make_library(), word_store, action, party, data)
            return respond(status, payload)
        if action is not None:
            if action not in ("book.read", "book.add", "book.update"):
                return respond(400, {"error": "bad_request"})
            if not verify_word(word_store, party, word):
                time.sleep(float(os.environ.get("WRONG_WORD_DELAY", "1")))
                return respond(403, {"error": "wrong_word"})
            try:
                status, payload = book_action(book_store or make_book_store(), action, party, data)
            except BookUnreadable:
                print("book error: the book can't be decrypted (BOOK_KEY changed or file edited)")
                return respond(500, {"error": "book_unreadable"})
            return respond(status, payload)

        if not check_word(word_store, party, word):
            time.sleep(float(os.environ.get("WRONG_WORD_DELAY", "1")))
            return respond(403, {"error": "wrong_word"})

        status, seals = seal(seal_store, party)
        if status == 409:
            return respond(409, {"error": "already_sealed", "seals": seals})
        return respond(200, {"seals": seals})
    except Exception as e:  # never leak the token or a traceback to the page
        print("seal service error:", type(e).__name__, e)
        return respond(502, {"error": "storage_unavailable"})
