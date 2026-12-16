import base64
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backend"))
import index as api  # noqa: E402

SALT = "test-salt"


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("SEAL_SALT", SALT)
    monkeypatch.setenv("LOCAL_SEALS_FILE", str(tmp_path / "seals.json"))
    monkeypatch.setenv("LOCAL_WORDS_FILE", str(tmp_path / "words.json"))
    monkeypatch.setenv("LOCAL_BOOK_FILE", str(tmp_path / "book.json"))
    monkeypatch.setenv("BOOK_KEY", "test-book-key")
    monkeypatch.setenv("WRONG_WORD_DELAY", "0")
    monkeypatch.setenv("ALLOWED_ORIGIN", "https://example.github.io")


def call(method, payload=None, b64=False):
    body = json.dumps(payload) if payload is not None else ""
    if b64:
        body = base64.b64encode(body.encode()).decode()
    res = api.handler({"httpMethod": method, "body": body, "isBase64Encoded": b64})
    return res["statusCode"], (json.loads(res["body"]) if res["body"] else None), res["headers"]


def test_starts_unsealed():
    status, body, _ = call("GET")
    assert status == 200
    assert body == {"seals": {"ruslan": None, "wonder": None}}


def test_first_word_registers_and_seals():
    status, body, _ = call("POST", {"party": "wonder", "word": "  Eighth  Wonder "})
    assert status == 200
    assert body["seals"]["wonder"]["at"].endswith("Z")
    assert body["seals"]["ruslan"] is None


def test_repeating_the_same_word_is_already_sealed():
    call("POST", {"party": "wonder", "word": "eighth wonder"})
    status, body, _ = call("POST", {"party": "wonder", "word": "eighth wonder"})
    assert status == 409 and body["error"] == "already_sealed"


def test_a_different_word_for_an_already_registered_party_is_refused():
    call("POST", {"party": "wonder", "word": "eighth wonder"})
    status, body, _ = call("POST", {"party": "wonder", "word": "something else"})
    assert status == 403 and body["error"] == "wrong_word"
    assert call("GET")[1]["seals"]["wonder"] is not None  # still sealed from the first call


def test_two_parties_register_independently():
    assert call("POST", {"party": "ruslan", "word": "rose garden"}, b64=True)[0] == 200
    assert call("POST", {"party": "wonder", "word": "eighth wonder"})[0] == 200
    seals = call("GET")[1]["seals"]
    assert seals["ruslan"] and seals["wonder"]


def test_resetting_the_word_file_allows_a_fresh_word(tmp_path):
    call("POST", {"party": "ruslan", "word": "first try"})
    (tmp_path / "words.json").write_text(json.dumps({"ruslan": None, "wonder": None}))
    (tmp_path / "seals.json").write_text(json.dumps({"ruslan": None, "wonder": None}))
    status, body, _ = call("POST", {"party": "ruslan", "word": "second try"})
    assert status == 200 and body["seals"]["ruslan"]


@pytest.mark.parametrize("payload", [
    {"party": "someone", "word": "rose garden"},
    {"party": "ruslan"},
    {"party": "ruslan", "word": "   "},
    {"party": "ruslan", "word": "x" * 500},
    ["ruslan", "rose garden"],
])
def test_bad_requests(payload):
    assert call("POST", payload)[0] == 400


def test_not_json():
    res = api.handler({"httpMethod": "POST", "body": "{nope", "isBase64Encoded": False})
    assert res["statusCode"] == 400


def test_cors_and_preflight():
    status, _, headers = call("OPTIONS")
    assert status == 204
    assert headers["Access-Control-Allow-Origin"] == "https://example.github.io"
    assert "POST" in headers["Access-Control-Allow-Methods"]


def test_missing_salt_never_matches(monkeypatch):
    monkeypatch.delenv("SEAL_SALT")
    assert call("POST", {"party": "ruslan", "word": "rose garden"})[0] == 403


class RacyStore(api.LocalStore):
    """The other party seals between our read and our write, once."""

    def __init__(self, path):
        super().__init__(path)
        self.raced = False

    def write(self, seals, version, message):
        if not self.raced:
            self.raced = True
            other = api.LocalStore(self.path)
            s = api.clean_seals(other.read_raw()[0])
            s["ruslan"] = {"at": "2026-10-01T10:00:00Z"}
            other.write(s, None, "")
            raise api.Conflict()
        super().write(seals, version, message)


def test_write_race_keeps_both_seals(tmp_path):
    store = RacyStore(str(tmp_path / "race.json"))
    status, seals = api.seal(store, "wonder")
    assert status == 200
    assert seals["ruslan"] == {"at": "2026-10-01T10:00:00Z"} and seals["wonder"]


def test_storage_failure_is_a_502_without_details():
    class Broken(api.LocalStore):
        def read_raw(self):
            raise OSError("token=secret")
    res = api.handler({"httpMethod": "GET"}, seal_store=Broken("x"))
    assert res["statusCode"] == 502
    assert "secret" not in res["body"]


class FakeGitHub:
    """Stands in for api.github.com/repos/<repo>/contents/<path>, for any number of files."""

    def __init__(self, files=None):
        self.files = {}  # path -> {"content": str, "sha": str}
        for path, content in (files or {}).items():
            self.files[path] = {"content": content, "sha": "sha-" + path}
        self.puts = []  # list of (path, payload)

    def urlopen(self, req, timeout=None):
        import io
        import urllib.error
        assert req.get_header("Authorization") == "Bearer tkn"
        path = req.full_url.split("/contents/", 1)[1].split("?")[0]
        if req.get_method() == "GET":
            assert "?ref=main" in req.full_url
            f = self.files.get(path)
            if f is None:
                raise urllib.error.HTTPError(req.full_url, 404, "missing", {}, io.BytesIO(b"{}"))
            doc = {"sha": f["sha"], "content": base64.b64encode(f["content"].encode()).decode()}
            return io.BytesIO(json.dumps(doc).encode())
        payload = json.loads(req.data)
        self.puts.append((path, payload))
        current = self.files.get(path)
        current_sha = current["sha"] if current else None
        if payload.get("sha") != current_sha:
            raise urllib.error.HTTPError(req.full_url, 409, "conflict", {}, io.BytesIO(b"{}"))
        content = base64.b64decode(payload["content"]).decode()
        self.files[path] = {"content": content, "sha": "sha-%s-%d" % (path, len(self.puts))}
        return io.BytesIO(b"{}")


def test_github_store_commits_the_word_and_the_seal(monkeypatch):
    fake = FakeGitHub({"seals.json": json.dumps({"ruslan": None, "wonder": None})})
    monkeypatch.setattr(api.urllib.request, "urlopen", fake.urlopen)
    monkeypatch.setenv("GITHUB_TOKEN", "tkn")
    monkeypatch.setenv("GITHUB_REPO", "owner/house-rules")
    status, body, _ = call("POST", {"party": "ruslan", "word": "rose garden"})
    assert status == 200

    word_puts = [p for path, p in fake.puts if path == "words.json"]
    seal_puts = [path for path, p in fake.puts if path == "seals.json"]
    assert word_puts and word_puts[-1]["branch"] == "main" and word_puts[-1]["message"] == "Set secret word: ruslan"
    assert seal_puts and seal_puts[-1] == "seals.json"
    assert json.loads(fake.files["seals.json"]["content"])["ruslan"]["at"]
    assert call("GET")[1]["seals"]["ruslan"]

    # repeating the same word now checks it against the stored hash, no new write to words.json
    puts_before = len(fake.puts)
    status, body, _ = call("POST", {"party": "ruslan", "word": "rose garden"})
    assert status == 409
    assert len(fake.puts) == puts_before


# ------------------------------------------------------------------ the book

HER, HIS = "eighth wonder", "rose garden"


@pytest.fixture
def words():
    """Both parties have sealed, so both words are registered."""
    assert call("POST", {"party": "wonder", "word": HER})[0] == 200
    assert call("POST", {"party": "ruslan", "word": HIS})[0] == 200


def book(action, party, word, **extra):
    return call("POST", dict({"action": action, "party": party, "word": word}, **extra))


def test_book_starts_empty_for_both(words):
    for party, word in (("wonder", HER), ("ruslan", HIS)):
        status, body, _ = book("book.read", party, word)
        assert status == 200 and body == {"role": party, "entries": []}


def test_she_writes_he_reads(words):
    status, body, _ = book("book.add", "wonder", HER, kind="complaint", text="  The dragon  ate\r\n\n\n\nmy cake  ")
    assert status == 200 and body["id"] == 1
    entry = body["entries"][0]
    assert entry["kind"] == "complaint" and entry["text"] == "The dragon ate\n\nmy cake"
    assert entry["status"] == "new" and entry["reply"] == "" and entry["at"].endswith("Z")
    status, body, _ = book("book.read", "ruslan", HIS)
    assert status == 200 and [e["id"] for e in body["entries"]] == [1]


def test_only_she_can_write(words):
    status, body, _ = book("book.add", "ruslan", HIS, kind="suggestion", text="more pizza")
    assert status == 403 and body["error"] == "not_allowed"
    assert book("book.read", "wonder", HER)[1]["entries"] == []


def test_only_he_can_answer(words):
    book("book.add", "wonder", HER, kind="suggestion", text="more pizza")
    status, body, _ = book("book.update", "wonder", HER, id=1, status="done")
    assert status == 403 and body["error"] == "not_allowed"
    status, body, _ = book("book.update", "ruslan", HIS, id=1, status="accepted", reply="Pizza Fridays!")
    assert status == 200
    entry = body["entries"][0]
    assert entry["status"] == "accepted" and entry["reply"] == "Pizza Fridays!" and entry["updated"].endswith("Z")
    assert book("book.read", "wonder", HER)[1]["entries"][0]["reply"] == "Pizza Fridays!"


def test_wrong_or_unregistered_word_never_opens_the_book(words):
    assert book("book.read", "wonder", HIS)[0] == 403          # his word under her name
    assert book("book.add", "wonder", "guess", kind="thanks", text="x")[0] == 403
    assert book("book.read", "ruslan", HER)[0] == 403


def test_the_book_never_registers_a_word():
    status, body, _ = book("book.add", "wonder", "first try", kind="thanks", text="hi")
    assert status == 403 and body["error"] == "wrong_word"
    # the word was not remembered: sealing with another word still works as the first word
    assert call("POST", {"party": "wonder", "word": HER})[0] == 200


def test_bad_book_requests(words):
    assert book("book.add", "wonder", HER, kind="poem", text="x")[0] == 400
    assert book("book.add", "wonder", HER, kind="thanks", text="   ")[0] == 400
    assert book("book.add", "wonder", HER, kind="thanks", text=5)[0] == 400
    assert book("book.update", "ruslan", HIS, id=1, status="lost")[0] == 400
    assert book("book.update", "ruslan", HIS, id="1", status="done")[0] == 400
    assert book("book.update", "ruslan", HIS, id=1)[0] == 400
    assert book("book.update", "ruslan", HIS, id=99, status="done")[0] == 404
    assert book("book.burn", "ruslan", HIS)[0] == 400


def test_long_text_is_trimmed(words):
    body = book("book.add", "wonder", HER, kind="suggestion", text="a" * 5000)[1]
    assert len(body["entries"][0]["text"]) == api.MAX_TEXT


def test_the_book_on_disk_is_encrypted(words, tmp_path):
    book("book.add", "wonder", HER, kind="complaint", text="secret pizza grievance")
    raw = (tmp_path / "book.json").read_text(encoding="utf-8")
    assert "pizza" not in raw and "complaint" not in raw
    doc = json.loads(raw)
    assert set(doc) == {"v", "nonce", "data", "tag"}
    assert api.decrypt_book("test-book-key", doc)["entries"][0]["text"] == "secret pizza grievance"


def test_every_write_uses_a_fresh_nonce(words, tmp_path):
    book("book.add", "wonder", HER, kind="thanks", text="one")
    first = json.loads((tmp_path / "book.json").read_text())["nonce"]
    book("book.add", "wonder", HER, kind="thanks", text="two")
    assert json.loads((tmp_path / "book.json").read_text())["nonce"] != first


def test_a_tampered_or_rekeyed_book_is_refused(words, tmp_path, monkeypatch):
    book("book.add", "wonder", HER, kind="thanks", text="one")
    path = tmp_path / "book.json"
    doc = json.loads(path.read_text())
    data = bytearray(base64.b64decode(doc["data"]))
    data[0] ^= 1
    doc["data"] = base64.b64encode(bytes(data)).decode()
    path.write_text(json.dumps(doc))
    status, body, _ = book("book.read", "wonder", HER)
    assert status == 500 and body["error"] == "book_unreadable"
    with pytest.raises(api.BookUnreadable):
        api.decrypt_book("another-key", api.encrypt_book("test-book-key", {"next": 1, "entries": []}))


def test_book_without_a_key_is_not_configured(words, monkeypatch):
    monkeypatch.delenv("BOOK_KEY")
    status, body, _ = book("book.read", "wonder", HER)
    assert status == 503 and body["error"] == "book_not_configured"


def test_ids_keep_growing(words):
    for text in ("one", "two", "three"):
        book("book.add", "wonder", HER, kind="thanks", text=text)
    entries = book("book.read", "ruslan", HIS)[1]["entries"]
    assert [e["id"] for e in entries] == [1, 2, 3]


def test_seal_route_is_unchanged_by_the_book(words):
    status, body, _ = call("POST", {"party": "wonder", "word": HER})
    assert status == 409 and body["error"] == "already_sealed"


# ------------------------------------------------------------------ the library

from datetime import datetime, timezone  # noqa: E402
from urllib.parse import parse_qs, urlparse  # noqa: E402


def test_presigned_url_matches_the_aws_example():
    url = api.presign_url("GET", "examplebucket.s3.amazonaws.com", "/test.txt", "AKIAIOSFODNN7EXAMPLE",
                          "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "us-east-1",
                          datetime(2013, 5, 24, tzinfo=timezone.utc), 86400)
    assert url.endswith("X-Amz-Signature=aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404")


def test_object_store_links_are_path_style_and_carry_the_download_name():
    store = api.ObjectStore("https://storage.yandexcloud.net", "ru-central1", "hr-books", "KEY", "SECRET")
    u = urlparse(store.download_url("books/abc.mobi", "master.mobi", "Мастер.mobi", "application/x-mobipocket-ebook"))
    q = parse_qs(u.query)
    assert u.netloc == "storage.yandexcloud.net" and u.path == "/hr-books/books/abc.mobi"
    assert q["X-Amz-Expires"] == ["3600"] and q["response-content-type"] == ["application/x-mobipocket-ebook"]
    assert 'filename="master.mobi"' in q["response-content-disposition"][0]
    assert "%D0%9C" in q["response-content-disposition"][0]          # the Russian name, RFC 5987 style


def test_slug_transliterates():
    assert api.slug("Мастер и Маргарита!") == "master-i-margarita"
    assert api.slug("   ") == "book"


@pytest.fixture
def lib(tmp_path):
    return api.LocalObjectStore(str(tmp_path / "bucket"), "test-lib")


def lcall(lib, payload):
    res = api.handler({"httpMethod": "POST", "body": json.dumps(payload), "isBase64Encoded": False}, library=lib)
    return res["statusCode"], json.loads(res["body"])


def lib_do(lib, action, party, word, **extra):
    return lcall(lib, dict({"action": action, "party": party, "word": word}, **extra))


def upload_book(lib, title="Мастер и Маргарита", author="Булгаков", cover=True):
    status, up = lib_do(lib, "library.upload", "ruslan", HIS, format="mobi", size=1234, cover_size=200 if cover else None)
    assert status == 200 and up["file"]["type"] == "application/x-mobipocket-ebook"
    lib.put_bytes("books/%s.mobi" % up["upload"], b"BOOKMOBI" * 100)
    if cover:
        lib.put_bytes("covers/%s.png" % up["upload"], b"\x89PNG....")
    return lib_do(lib, "library.commit", "ruslan", HIS, upload=up["upload"], format="mobi", title=title, author=author)


def test_library_without_a_bucket_is_not_configured(words, monkeypatch):
    monkeypatch.delenv("LOCAL_LIBRARY_DIR", raising=False)
    status, body = lcall(None, {"action": "library.list", "party": "wonder", "word": HER})
    assert status == 503 and body["error"] == "library_not_configured"


def test_he_uploads_she_sees_it(words, lib):
    status, body = upload_book(lib)
    assert status == 200 and body["id"] == 1
    status, body = lib_do(lib, "library.list", "wonder", HER)
    assert status == 200 and body["role"] == "wonder"
    b = body["books"][0]
    assert b["title"] == "Мастер и Маргарита" and b["author"] == "Булгаков" and b["format"] == "mobi"
    assert b["size"] == 800 and b["new"] is True and b["cover"] and b["url"].startswith("/_lib/books/")
    assert body["kindle"].startswith("w")
    # looked at once: no longer new for her
    assert lib_do(lib, "library.list", "wonder", HER)[1]["books"][0]["new"] is False


def test_only_he_uploads_edits_removes(words, lib):
    assert lib_do(lib, "library.upload", "wonder", HER, format="mobi", size=10)[0] == 403
    upload_book(lib)
    assert lib_do(lib, "library.remove", "wonder", HER, id=1)[0] == 403
    assert lib_do(lib, "library.edit", "wonder", HER, id=1, title="x")[0] == 403


def test_wrong_word_never_opens_the_library(words, lib):
    assert lib_do(lib, "library.list", "wonder", HIS)[0] == 403
    assert lib_do(lib, "library.upload", "ruslan", HER, format="mobi", size=10)[0] == 403


def test_commit_needs_the_uploaded_file(words, lib):
    status, up = lib_do(lib, "library.upload", "ruslan", HIS, format="azw3", size=10)
    assert up["cover"] is None
    status, body = lib_do(lib, "library.commit", "ruslan", HIS, upload=up["upload"], format="azw3", title="T")
    assert status == 409 and body["error"] == "upload_missing"


def test_bad_uploads_are_refused(words, lib):
    assert lib_do(lib, "library.upload", "ruslan", HIS, format="epub", size=10)[0] == 400
    assert lib_do(lib, "library.upload", "ruslan", HIS, format="mobi", size=0)[0] == 400
    assert lib_do(lib, "library.upload", "ruslan", HIS, format="mobi", size=api.MAX_BOOK_BYTES + 1)[0] == 400
    assert lib_do(lib, "library.upload", "ruslan", HIS, format="mobi", size=10, cover_size=10 ** 7)[0] == 400
    assert lib_do(lib, "library.commit", "ruslan", HIS, upload="../../etc", format="mobi", title="T")[0] == 400
    assert lib_do(lib, "library.commit", "ruslan", HIS, upload="abcdefabcdef", format="mobi", title=" ")[0] == 400
    assert lib_do(lib, "library.nuke", "ruslan", HIS)[0] == 400


def test_edit_and_remove(words, lib, tmp_path):
    upload_book(lib)
    status, body = lib_do(lib, "library.edit", "ruslan", HIS, id=1, title="  The   Master ", author="M. Bulgakov")
    assert status == 200 and body["books"][0]["title"] == "The Master"
    files = list((tmp_path / "bucket" / "books").iterdir())
    assert len(files) == 1
    status, body = lib_do(lib, "library.remove", "ruslan", HIS, id=1)
    assert status == 200 and body["books"] == []
    assert list((tmp_path / "bucket" / "books").iterdir()) == []
    assert lib_do(lib, "library.remove", "ruslan", HIS, id=1)[0] == 404


def test_local_links_are_signed_and_expire(lib):
    link = urlparse(lib.upload_url("books/abc.mobi"))
    q = {k: v[0] for k, v in parse_qs(link.query).items()}
    assert lib.check("PUT", "books/abc.mobi", q) == ""
    assert lib.check("GET", "books/abc.mobi", q) is None
    assert lib.check("PUT", "books/other.mobi", q) is None
    q["exp"] = "1"
    assert lib.check("PUT", "books/abc.mobi", q) is None


# ------------------------------------------------------------------ the Kindle's page

def kindle(lib, method="GET", query=None, form=None):
    from urllib.parse import urlencode
    ev = {"httpMethod": method, "queryStringParameters": dict({"kindle": "1"}, **(query or {})),
          "body": urlencode(form or {}), "isBase64Encoded": False}
    res = api.handler(ev, library=lib)
    assert res["headers"]["Content-Type"].startswith("text/html")
    return res["statusCode"], res["body"]


def test_kindle_page_asks_for_the_word(words, lib):
    status, page = kindle(lib)
    assert status == 200 and 'type="password"' in page and "<script" not in page


def test_kindle_wrong_word(words, lib):
    status, page = kindle(lib, "POST", form={"word": HIS, "party": "wonder"})
    assert status == 403 and "not the secret word" in page


def test_kindle_shelf_and_remembered_link(words, lib):
    upload_book(lib, title="Book <one>", author="A & B")
    status, page = kindle(lib, "POST", form={"word": HER, "party": "wonder",
                                             "back": "https://example.github.io/house-rules/kindle.html"})
    assert status == 200 and "Book &lt;one&gt;" in page and "A &amp; B" in page and "NEW" in page
    assert 'href="/_lib/books/' in page and "<script" not in page
    assert "https://example.github.io/house-rules/kindle.html#t=w" in page
    token = page.split("?kindle=1&amp;t=")[1].split('"')[0]
    status, page = kindle(lib, query={"t": token})
    assert status == 200 and "Book &lt;one&gt;" in page and "NEW" not in page


def test_kindle_back_link_only_to_our_site(words, lib):
    status, page = kindle(lib, "POST", form={"word": HER, "back": "https://evil.example/kindle.html"})
    assert status == 200 and "evil" not in page


def test_kindle_link_dies_with_a_new_word(words, lib, tmp_path):
    token = lib_do(lib, "library.list", "wonder", HER)[1]["kindle"]
    assert kindle(lib, query={"t": token})[0] == 200
    (tmp_path / "words.json").write_text(json.dumps({"ruslan": None, "wonder": None}))
    call("POST", {"party": "wonder", "word": "a brand new word"})
    status, page = kindle(lib, query={"t": token})
    assert status == 403 and "no longer valid" in page


def test_kindle_dead_link_keeps_the_way_back(words, lib):
    back = "https://example.github.io/house-rules/kindle.html"
    status, page = kindle(lib, query={"t": "wDEADBEEFdeadbeef00", "back": back})
    assert status == 403 and 'name="back" value="%s"' % back in page
