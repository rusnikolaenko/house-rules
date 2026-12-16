"""House Rules — seal service.

A Yandex Cloud Function (Python 3.12, no dependencies) with three routes:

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

Seals live in SEALS_PATH, word hashes in WORDS_PATH — both in the site's
GitHub repository, so every seal and every word registration is a commit.
The secret words themselves are never stored, only salted SHA-256 hashes.

The book lives in BOOK_PATH in the same (public) repository, so it is stored
encrypted as a whole: only this function, holding BOOK_KEY, can read it.

Environment variables:
    GITHUB_TOKEN    fine-grained token, "Contents: Read and write" on the site repo
    GITHUB_REPO     "owner/house-rules"
    GITHUB_BRANCH   branch GitHub Pages serves (default "main")
    SEALS_PATH      seals file in the repo (default "seals.json")
    WORDS_PATH      word-hash file in the repo (default "words.json")
    SEAL_SALT       random salt shared by both parties — not secret itself
    BOOK_KEY        long random secret that encrypts the book (keep it only here)
    BOOK_PATH       encrypted book file in the repo (default "book.json")
    ALLOWED_ORIGIN  the site's origin, e.g. "https://owner.github.io" (default "*")

Without GITHUB_TOKEN the service keeps the files locally (LOCAL_SEALS_FILE /
LOCAL_WORDS_FILE / LOCAL_BOOK_FILE) — that is what dev_server.py and the tests use.

To let someone pick a new word, open WORDS_PATH in the repo, set their entry
back to null, and commit — same as resetting a seal in SEALS_PATH.
"""

import base64
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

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


def handler(event, context=None, seal_store=None, word_store=None, book_store=None):
    method = (event.get("httpMethod") or "GET").upper()
    seal_store = seal_store or make_seal_store()
    word_store = word_store or make_word_store()
    try:
        if method == "OPTIONS":
            return respond(204)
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
