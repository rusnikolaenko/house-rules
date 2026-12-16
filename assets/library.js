/* House Rules: the Royal Library.
 *
 * The "Library" button under the seals opens a pixel bookshelf. Ruslan puts books on it (MOBI, AZW3) through
 * "The King's entrance"; the 8th Wonder takes them: a tap on a cover plays a little scene (SCENES.library in
 * scenes.js) and ends with a Download button. On her Kindle she opens kindle.html instead: a plain page made
 * for the Kindle's slow browser (see backend/index.py, "the Kindle's page").
 *
 * The books live in a private Yandex Object Storage bucket, not in this public repository. The seal service
 * checks the secret word and hands out signed links that work for an hour; files go to and from the bucket
 * directly. When Ruslan picks a file, the page reads its title, author and cover from the file itself (the
 * MOBI header and its EXTH records) and turns the cover into a 48x72 pixel picture, which is what the shelf
 * shows. The word is shared with the Complaint book (window.HouseKeys), in memory only.
 * Open the page with ?library to open the library straight away.
 */
(function () {
  "use strict";

  var cfg = window.HOUSE_RULES_CONFIG || {};
  var API = String(cfg.api || "").trim();
  var FORMATS = { mobi: "application/x-mobipocket-ebook", azw3: "application/vnd.amazon.mobi8-ebook",
    azw: "application/vnd.amazon.ebook", prc: "application/x-mobipocket-ebook" };
  var MAX_BYTES = 100 * 1024 * 1024;
  var COVER_W = 48, COVER_H = 72;
  var SPINES = ["#a3201c", "#3d6b8a", "#4c7a2c", "#95621a", "#4f4470", "#e0607a", "#24435a", "#74441f"];
  var PARTY = {
    wonder: {
      kicker: "Royal library",
      lock: "The library of Her Majesty the 8th Wonder. Whisper your secret word to open it.",
      swap: "The King's entrance"
    },
    ruslan: {
      kicker: "The King's library",
      lock: "The King opens the library with his own secret word, to put new books on the shelves.",
      swap: "Back to the Queen's door"
    }
  };

  var keys = window.HouseKeys || (window.HouseKeys = {
    party: "", word: "",
    set: function (p, w) { this.party = p; this.word = w; },
    forget: function () { this.party = ""; this.word = ""; }
  });
  var dialog = null, party = "wonder", word = "", role = null, books = [], busy = false, opener = null;
  var picked = null, fresh = 0;

  function $(id) { return document.getElementById(id); }
  function sound(name) { if (window.Scenes && window.Scenes.sound) window.Scenes.sound(name); }
  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function reducedMotion() {
    return !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  }
  function size(n) { return n >= 104858 ? (n / 1048576).toFixed(1) + " MB" : Math.max(1, Math.round(n / 1024)) + " KB"; }
  function kindlePage() { return location.origin + location.pathname.replace(/[^\/]*$/, "") + "kindle.html"; }

  // ------------------------------------------------------------ pixel pictures (rows of letters, like the scenes)
  var PAL = { k: "#22120a", R: "#a3201c", r: "#d4473b", D: "#64100f", y: "#f6d36b", Y: "#dca12c", W: "#f4e6bf",
    w: "#fff4dc", C: "#d4b67a", S: "#8d969b", s: "#d5dbdd" };
  var BOOK = [
    "................",
    "..kkkkkkkkkkkk..",
    ".kRRRRRRRRRRRRk.",
    ".kRrrrrrrrrrrRkk",
    ".kRrRRRRRRRRrRkW",
    ".kRrRYyyyyYRrRkW",
    ".kRrRyRRRRyRrRkW",
    ".kRrRYyyyyYRrRkW",
    ".kRrRRRRRRRRrRkW",
    ".kRrrrrrrrrrrRkW",
    ".kRRRRRRRRRRRRkW",
    ".kDDDDDDDDDDDDkW",
    ".kkkkkkkkkkkkkkW",
    "..kWWWWWWWWWWWWk",
    "...kkkkkkkkkkkk.",
    "................"
  ];
  var LOCK_SHUT = [".......", ".......", "..kkk..", ".kSsSk.", "kSk.kSk", "kSk.kSk", "kkkkkkk",
    "kyyyyYk", "kyYkYYk", "kYYkYYk", "kYYYYYk", "kkkkkkk"];
  var LOCK_OPEN = ["..kkk..", ".kSsSk.", "kSk.kSk", "kSk.kk.", "kSk....", "kSk....", "kkkkkkk",
    "kyyyyYk", "kyYkYYk", "kYYkYYk", "kYYYYYk", "kkkkkkk"];
  function pix(rows, k) {
    var w = rows[0].length, h = rows.length, out = [];
    rows.forEach(function (row, y) {
      for (var x = 0; x < w; x++) {
        var c = row.charAt(x);
        if (c !== ".") out.push('<rect x="' + x + '" y="' + y + '" width="1" height="1" fill="' + PAL[c] + '"/>');
      }
    });
    return '<svg xmlns="http://www.w3.org/2000/svg" aria-hidden="true" focusable="false" viewBox="0 0 ' + w + " " + h +
      '" width="' + w * k + '" height="' + h * k + '" shape-rendering="crispEdges">' + out.join("") + "</svg>";
  }

  // ------------------------------------------------------------ reading a MOBI / AZW3 file
  /** Title, author and cover bytes from a Mobipocket file (PalmDB + MOBI header + EXTH), or null. */
  function parseMobi(buf) {
    try {
      var dv = new DataView(buf), u8 = new Uint8Array(buf);
      var ascii = function (at, n) { return String.fromCharCode.apply(null, u8.subarray(at, at + n)); };
      if (buf.byteLength < 86 || ascii(60, 8) !== "BOOKMOBI") return null;
      var n = dv.getUint16(76), rec = [];
      for (var i = 0; i < n; i++) rec.push(dv.getUint32(78 + i * 8));
      var r0 = rec[0], mobi = r0 + 16;
      if (ascii(mobi, 4) !== "MOBI") return null;
      var hlen = dv.getUint32(mobi + 4), enc = dv.getUint32(mobi + 12);
      var dec = new TextDecoder(enc === 65001 ? "utf-8" : "windows-1252");
      var text = function (a, b) { return dec.decode(u8.subarray(a, b)).replace(/\s+/g, " ").trim(); };
      var nameOff = dv.getUint32(r0 + 84), nameLen = dv.getUint32(r0 + 88);
      var firstImage = dv.getUint32(r0 + 108), exth = dv.getUint32(r0 + 128);
      var out = { title: text(r0 + nameOff, r0 + nameOff + nameLen), author: "", cover: null };
      var coverOff = -1, thumbOff = -1, authors = [];
      if (exth & 0x40) {
        var e = mobi + hlen;
        if (ascii(e, 4) === "EXTH") {
          var count = dv.getUint32(e + 8), p = e + 12;
          for (var j = 0; j < count && p + 8 <= u8.length; j++) {
            var type = dv.getUint32(p), len = dv.getUint32(p + 4);
            if (len < 8) break;
            if (type === 100) authors.push(text(p + 8, p + len));
            else if (type === 503) out.title = text(p + 8, p + len) || out.title;
            else if (type === 201 && len >= 12) coverOff = dv.getUint32(p + 8);
            else if (type === 202 && len >= 12) thumbOff = dv.getUint32(p + 8);
            p += len;
          }
        }
      }
      out.author = authors.filter(Boolean).join(", ");
      var off = coverOff >= 0 ? coverOff : thumbOff;
      if (off >= 0 && firstImage !== 0xffffffff && firstImage + off < n) {
        var idx = firstImage + off, end = idx + 1 < n ? rec[idx + 1] : buf.byteLength;
        out.cover = u8.slice(rec[idx], end);
      }
      return out;
    } catch (err) {
      return null;
    }
  }

  function imageType(bytes) {
    if (bytes[0] === 0xff && bytes[1] === 0xd8) return "image/jpeg";
    if (bytes[0] === 0x89 && bytes[1] === 0x50) return "image/png";
    if (bytes[0] === 0x47 && bytes[1] === 0x49) return "image/gif";
    return "";
  }

  function loadImage(bytes) {
    return new Promise(function (resolve) {
      var type = bytes && imageType(bytes);
      if (!type) return resolve(null);
      var url = URL.createObjectURL(new Blob([bytes], { type: type }));
      var img = new Image();
      img.onload = function () { URL.revokeObjectURL(url); resolve(img); };
      img.onerror = function () { URL.revokeObjectURL(url); resolve(null); };
      img.src = url;
    });
  }

  /** The cover as a 48x72 pixel picture: shrunk in two steps, colours posterized, a dark outline. */
  function pixelCover(img) {
    var mid = document.createElement("canvas");
    mid.width = COVER_W * 4; mid.height = COVER_H * 4;
    var m = mid.getContext("2d");
    var s = Math.max(mid.width / img.width, mid.height / img.height);
    m.imageSmoothingQuality = "high";
    m.drawImage(img, (mid.width - img.width * s) / 2, (mid.height - img.height * s) / 2, img.width * s, img.height * s);
    var c = document.createElement("canvas");
    c.width = COVER_W; c.height = COVER_H;
    var g = c.getContext("2d");
    g.imageSmoothingQuality = "high";
    g.drawImage(mid, 0, 0, COVER_W, COVER_H);
    var d = g.getImageData(0, 0, COVER_W, COVER_H);
    for (var i = 0; i < d.data.length; i += 4) {
      for (var ch = 0; ch < 3; ch++) d.data[i + ch] = Math.min(255, Math.round(d.data[i + ch] / 36) * 36 + 12);
      d.data[i + 3] = 255;
    }
    g.putImageData(d, 0, 0);
    g.fillStyle = "#22120a";
    g.fillRect(0, 0, COVER_W, 1); g.fillRect(0, COVER_H - 1, COVER_W, 1);
    g.fillRect(0, 0, 1, COVER_H); g.fillRect(COVER_W - 1, 0, 1, COVER_H);
    return c;
  }

  function hash(s) {
    var h = 7;
    for (var i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0;
    return h;
  }

  /** A cover for a book without one: a leather binding in its own colour, a gold frame and its first letter. */
  function plainCover(title) {
    var c = document.createElement("canvas");
    c.width = COVER_W; c.height = COVER_H;
    var g = c.getContext("2d"), col = SPINES[hash(title || "?") % SPINES.length];
    g.fillStyle = "#22120a"; g.fillRect(0, 0, COVER_W, COVER_H);
    g.fillStyle = col; g.fillRect(1, 1, COVER_W - 2, COVER_H - 2);
    g.fillStyle = "rgba(0,0,0,.28)"; g.fillRect(1, 1, 5, COVER_H - 2);        // the spine's shadow
    g.fillStyle = "#dca12c";
    g.fillRect(9, 5, COVER_W - 14, 1); g.fillRect(9, COVER_H - 6, COVER_W - 14, 1);
    g.fillRect(9, 5, 1, COVER_H - 10); g.fillRect(COVER_W - 6, 5, 1, COVER_H - 10);
    [[11, 7], [COVER_W - 8, 7], [11, COVER_H - 8], [COVER_W - 8, COVER_H - 8]].forEach(function (p) { g.fillRect(p[0], p[1], 1, 1); });
    var letter = (String(title || "?").trim().charAt(0) || "?").toUpperCase();
    var t = document.createElement("canvas");
    t.width = COVER_W; t.height = COVER_H;
    var tg = t.getContext("2d");
    tg.fillStyle = "#f6d36b";
    tg.font = "700 28px 'Pixelify Sans', monospace";
    tg.textAlign = "center"; tg.textBaseline = "middle";
    tg.fillText(letter, COVER_W / 2 + 2, COVER_H / 2 - 4);
    var d = tg.getImageData(0, 0, COVER_W, COVER_H);
    for (var i = 3; i < d.data.length; i += 4) d.data[i] = d.data[i] > 110 ? 255 : 0;   // crisp, no smoothing
    tg.putImageData(d, 0, 0);
    g.drawImage(t, 0, 0);
    g.fillStyle = "#f6d36b";
    g.fillRect(COVER_W / 2 - 3, COVER_H - 16, 7, 1); g.fillRect(COVER_W / 2 - 1, COVER_H - 18, 3, 5);
    return c;
  }

  function toBlob(canvas) {
    return new Promise(function (resolve) { canvas.toBlob(resolve, "image/png"); });
  }

  // ------------------------------------------------------------ the window
  function build() {
    if (dialog) return;
    dialog = document.createElement("dialog");
    dialog.className = "hr-dialog hr-book hr-lib";
    dialog.id = "library";
    dialog.setAttribute("aria-labelledby", "lib-title");
    dialog.innerHTML =
      '<div class="hr-dialog__frame hr-book__frame">' +
      '<p class="hr-dialog__kicker" id="lib-kicker">Royal library</p>' +
      '<h2 class="hr-dialog__title hr-book__title" id="lib-title">The Royal Library</h2>' +

      '<form class="hr-book__lock" id="lib-lock" novalidate>' +
      '<div class="hr-dialog__icon hr-book__cover" id="lib-cover" aria-hidden="true">' + pix(BOOK, 4) +
      '<span class="hr-book__padlock" id="lib-padlock">' + pix(LOCK_SHUT, 4) + "</span></div>" +
      '<p class="hr-dialog__text" id="lib-lock-text"></p>' +
      '<label class="hr-book__label" for="lib-word">Secret word</label>' +
      '<input class="hr-book__input" id="lib-word" type="password" autocomplete="off" autocapitalize="none" ' +
      'autocorrect="off" spellcheck="false" maxlength="200">' +
      '<p class="hr-error" id="lib-lock-error" role="alert"></p>' +
      '<div class="hr-book__row"><button class="sv-btn" type="submit" id="lib-unlock">Open the library</button>' +
      '<button class="sv-btn sv-btn--quiet" type="button" data-close>Close</button></div>' +
      '<button class="hr-book__swap" type="button" id="lib-swap"></button>' +
      "</form>" +

      '<section class="hr-book__page" id="lib-open" hidden aria-label="The shelves">' +
      '<p class="hr-book__summary" id="lib-summary" aria-live="polite"></p>' +
      '<p class="hr-lib__kindle" id="lib-kindle"></p>' +
      '<section class="hr-upload" id="lib-upload" hidden aria-labelledby="lib-upload-h">' +
      '<h3 class="hr-book__h" id="lib-upload-h">Put a book on the shelf</h3>' +
      '<label class="sv-btn sv-btn--quiet hr-upload__pick">Choose a .mobi or .azw3' +
      '<input type="file" id="lib-file" accept=".mobi,.azw3,.azw,.prc"></label>' +
      '<div class="hr-upload__preview" id="lib-preview" hidden>' +
      '<canvas class="hr-tome__img" id="lib-preview-cover" width="' + COVER_W + '" height="' + COVER_H + '"></canvas>' +
      '<div class="hr-upload__fields">' +
      '<label class="hr-book__label" for="lib-t">Title</label><input class="hr-book__input" id="lib-t" maxlength="200">' +
      '<label class="hr-book__label" for="lib-a">Author</label><input class="hr-book__input" id="lib-a" maxlength="200">' +
      '<p class="hr-upload__meta" id="lib-meta"></p></div></div>' +
      '<div class="hr-progress" id="lib-progress" hidden><span id="lib-bar"></span></div>' +
      '<p class="hr-error" id="lib-upload-error" role="alert"></p>' +
      '<button class="sv-btn hr-book__send" type="button" id="lib-put" hidden>Put on the shelf</button>' +
      "</section>" +
      '<h3 class="hr-book__h" id="lib-shelf-h">The shelves</h3>' +
      '<ul class="hr-shelf" id="lib-shelf" aria-labelledby="lib-shelf-h"></ul>' +
      "</section>" +

      '<div class="hr-book__row hr-book__foot" id="lib-foot" hidden>' +
      '<button class="sv-btn sv-btn--quiet" type="button" id="lib-lockup">Lock the library</button>' +
      '<button class="sv-btn sv-btn--quiet" type="button" data-close>Close</button></div>' +
      "</div>";
    document.body.appendChild(dialog);

    $("lib-lock").addEventListener("submit", function (e) { e.preventDefault(); unlock(); });
    $("lib-swap").addEventListener("click", function () { party = party === "wonder" ? "ruslan" : "wonder"; showLock(true); });
    $("lib-lockup").addEventListener("click", function () { forget(); showLock(true); });
    $("lib-file").addEventListener("change", pick);
    $("lib-put").addEventListener("click", put);
    $("lib-shelf").addEventListener("click", shelfClick);
    Array.prototype.forEach.call(dialog.querySelectorAll("[data-close]"), function (b) {
      b.addEventListener("click", function () { dialog.close(); });
    });
    dialog.addEventListener("click", function (e) { if (e.target === dialog) dialog.close(); });
    dialog.addEventListener("close", function () {
      if (!window.Scenes || !window.Scenes.playing()) document.body.classList.remove("hr-modal");
      if (opener && document.body.contains(opener)) {
        var back = opener;
        window.setTimeout(function () { back.focus({ preventScroll: true }); }, 0);
      }
    });
  }

  function open() {
    build();
    if (!dialog.open) {
      opener = document.activeElement;
      try { dialog.showModal(); } catch (e) { dialog.setAttribute("open", ""); }
      document.body.classList.add("hr-modal");
    }
    if (word && role) {
      showShelf();
      call({ action: "library.list" }).then(function (res) { if (res.ok) { take(res.data); renderShelf(); } });
    } else if (keys.word && API) {               // unlocked in the Complaint book: try the same word here
      showLock(false);
      var p0 = keys.party, w0 = keys.word;
      $("lib-lock-text").textContent = "Opening the library…";
      call({ action: "library.list" }, p0, w0).then(function (res) {
        if (!dialog.open || word) return;
        if (!res.ok) { showLock(false); if (res.status !== 403) $("lib-lock-error").textContent = problem(res); return; }
        party = p0; word = w0;
        take(res.data);
        showShelf();
      });
    } else {
      showLock(false);
    }
  }

  function forget() { word = ""; role = null; books = []; keys.forget(); }

  // ------------------------------------------------------------ the lock
  function showLock(swapped) {
    var p = PARTY[party];
    $("lib-kicker").textContent = p.kicker;
    $("lib-lock-text").textContent = p.lock;
    $("lib-swap").textContent = p.swap;
    $("lib-lock-error").textContent = "";
    $("lib-padlock").innerHTML = pix(LOCK_SHUT, 4);
    $("lib-cover").classList.remove("is-open", "is-wrong");
    $("lib-lock").hidden = false;
    $("lib-open").hidden = true;
    $("lib-foot").hidden = true;
    $("lib-word").value = "";
    $("lib-unlock").disabled = false;
    if (!API) {
      $("lib-lock-error").textContent = "The royal post isn't connected yet (see README), so the library can't open.";
      $("lib-unlock").disabled = true;
    }
    turn($("lib-lock"));
    if (swapped) sound("blip");
    window.setTimeout(function () { try { $("lib-word").focus({ preventScroll: true }); } catch (e) { /* old browser */ } }, 0);
  }

  function unlock() {
    if (busy || !API) return;
    var w = $("lib-word").value;
    if (!w.trim()) { $("lib-lock-error").textContent = "Type the secret word first."; return; }
    setBusy($("lib-unlock"), true, "Opening…");
    $("lib-lock-error").textContent = "";
    var tryParty = party;
    call({ action: "library.list" }, tryParty, w).then(function (res) {
      setBusy($("lib-unlock"), false);
      if (!res.ok) {
        $("lib-lock-error").textContent = problem(res);
        if (res.status === 403) wrong();
        return;
      }
      word = w; party = tryParty;
      keys.set(tryParty, w);
      take(res.data);
      $("lib-padlock").innerHTML = pix(LOCK_OPEN, 4);
      $("lib-cover").classList.add("is-open");
      sound("click");
      window.setTimeout(function () { sound("chime"); }, 120);
      window.setTimeout(function () { if (dialog.open && word) showShelf(); }, reducedMotion() ? 0 : 700);
    });
  }

  function wrong() {
    var c = $("lib-cover");
    c.classList.remove("is-wrong");
    void c.offsetWidth;
    c.classList.add("is-wrong");
    sound("nope");
    $("lib-word").select();
  }

  function turn(page) {
    page.classList.remove("is-turning");
    void page.offsetWidth;
    page.classList.add("is-turning");
  }

  // ------------------------------------------------------------ the shelves
  function take(data) {
    role = data && data.role === "ruslan" ? "ruslan" : "wonder";
    books = data && Array.isArray(data.books) ? data.books : [];
  }

  function showShelf() {
    $("lib-lock").hidden = true;
    $("lib-open").hidden = false;
    $("lib-foot").hidden = false;
    $("lib-kicker").textContent = PARTY[role].kicker;
    $("lib-upload").hidden = role !== "ruslan";
    $("lib-kindle").innerHTML = "On the Kindle: open <b>" + esc(kindlePage().replace(/^https?:\/\//, "")) +
      "</b> in its browser. Tap a title there and the book goes straight to the Kindle.";
    renderShelf();
    turn($("lib-open"));
  }

  function renderShelf() {
    var newCount = books.filter(function (b) { return b.new; }).length;
    $("lib-summary").textContent = books.length
      ? books.length + (books.length === 1 ? " book" : " books") + (newCount ? " · " + newCount + " new" : "") +
        (role === "wonder" ? ". Tap a cover to take a book." : ".")
      : role === "ruslan" ? "The shelves are empty. Put the first book on them." : "The shelves are empty for now. The King is choosing books.";
    var list = $("lib-shelf");
    list.innerHTML = books.map(function (b, i) { return tome(b, i); }).join("");
    Array.prototype.forEach.call(list.querySelectorAll("canvas[data-plain]"), function (cv) {
      var g = cv.getContext("2d");
      g.drawImage(plainCover(cv.getAttribute("data-plain")), 0, 0);
    });
    fresh = 0;
  }

  function tome(b, i) {
    var cover = b.cover
      ? '<img class="hr-tome__img" src="' + esc(b.cover) + '" width="' + COVER_W + '" height="' + COVER_H + '" alt="">'
      : '<canvas class="hr-tome__img" width="' + COVER_W + '" height="' + COVER_H + '" data-plain="' + esc(b.title) + '"></canvas>';
    var desk = role === "ruslan"
      ? '<div class="hr-tome__desk"><button type="button" class="hr-chip" data-edit>Edit</button>' +
        '<button type="button" class="hr-chip hr-chip--wax" data-remove>Remove</button></div>'
      : "";
    return '<li class="hr-tome' + (b.id === fresh ? " is-fresh" : "") + '" data-id="' + b.id + '" style="--i:' + Math.min(i, 8) + '">' +
      '<button type="button" class="hr-tome__take" aria-haspopup="dialog" aria-label="' + esc(b.title + (b.author ? ", " + b.author : "")) + '">' +
      cover + (b.new ? '<span class="hr-tome__new">New</span>' : "") + "</button>" +
      '<span class="hr-tome__title">' + esc(b.title) + "</span>" +
      '<span class="hr-tome__author">' + esc(b.author) + "</span>" +
      '<span class="hr-tome__meta">' + esc(b.format.toUpperCase() + " · " + size(b.size)) + "</span>" +
      desk + "</li>";
  }

  function bookOf(li) {
    var id = +li.getAttribute("data-id");
    return books.filter(function (b) { return b.id === id; })[0];
  }

  function shelfClick(e) {
    var li = e.target.closest && e.target.closest(".hr-tome");
    if (!li) return;
    var b = bookOf(li);
    if (!b) return;
    if (e.target.closest(".hr-tome__take")) return borrow(b);
    if (e.target.closest("[data-edit]")) return editForm(li, b);
    if (e.target.closest("[data-remove]")) return removeAsk(li, b);
    if (e.target.closest("[data-cancel]")) return renderShelf();
    if (e.target.closest("[data-save]")) return saveEdit(li, b);
    if (e.target.closest("[data-sure]")) return removeNow(li, b);
  }

  /** She takes a book: the little scene, then its Download button. */
  function borrow(b) {
    if (window.Scenes && window.Scenes.play) {
      window.Scenes.play("library", { title: b.title, text: b.author || "From the Royal Library", href: b.url,
        label: "Download the book", word: "" });
      var sc = $("scene");
      if (sc) sc.addEventListener("close", function () { if (dialog.open) document.body.classList.add("hr-modal"); }, { once: true });
    } else {
      window.location.href = b.url;
    }
  }

  function editForm(li, b) {
    li.classList.add("is-editing");
    li.querySelector(".hr-tome__desk").innerHTML =
      '<label class="hr-book__label" for="e-t-' + b.id + '">Title</label>' +
      '<input class="hr-book__input" id="e-t-' + b.id + '" maxlength="200" value="' + esc(b.title) + '">' +
      '<label class="hr-book__label" for="e-a-' + b.id + '">Author</label>' +
      '<input class="hr-book__input" id="e-a-' + b.id + '" maxlength="200" value="' + esc(b.author) + '">' +
      '<span class="hr-tome__row"><button type="button" class="hr-chip hr-chip--leaf" data-save>Save</button>' +
      '<button type="button" class="hr-chip" data-cancel>Cancel</button></span><span class="hr-tome__msg" role="status"></span>';
    li.querySelector("input").focus();
  }

  function saveEdit(li, b) {
    if (busy) return;
    var t = li.querySelector("#e-t-" + b.id).value, a = li.querySelector("#e-a-" + b.id).value;
    busy = true;
    call({ action: "library.edit", id: b.id, title: t, author: a }).then(function (res) {
      busy = false;
      if (!res.ok) { li.querySelector(".hr-tome__msg").textContent = problem(res); return; }
      take(res.data);
      renderShelf();
      sound("gavel");
    });
  }

  function removeAsk(li) {
    li.querySelector(".hr-tome__desk").innerHTML =
      '<span class="hr-tome__ask">Take it off the shelf for good?</span>' +
      '<span class="hr-tome__row"><button type="button" class="hr-chip hr-chip--wax" data-sure>Remove</button>' +
      '<button type="button" class="hr-chip" data-cancel>Keep</button></span><span class="hr-tome__msg" role="status"></span>';
  }

  function removeNow(li, b) {
    if (busy) return;
    busy = true;
    li.classList.add("is-leaving");
    call({ action: "library.remove", id: b.id }).then(function (res) {
      busy = false;
      if (!res.ok) { li.classList.remove("is-leaving"); li.querySelector(".hr-tome__msg").textContent = problem(res); return; }
      take(res.data);
      window.setTimeout(renderShelf, reducedMotion() ? 0 : 250);
      sound("swish");
    });
  }

  // ------------------------------------------------------------ the King puts a book on the shelf
  function pick() {
    var f = $("lib-file").files && $("lib-file").files[0];
    $("lib-upload-error").textContent = "";
    $("lib-preview").hidden = true;
    $("lib-put").hidden = true;
    picked = null;
    if (!f) return;
    var ext = (f.name.split(".").pop() || "").toLowerCase();
    if (!FORMATS[ext]) { $("lib-upload-error").textContent = "Only .mobi, .azw3, .azw or .prc: the Kindle's browser takes nothing else."; return; }
    if (f.size > MAX_BYTES) { $("lib-upload-error").textContent = "That file is over 100 MB. Too heavy for the shelf."; return; }
    f.arrayBuffer().then(function (buf) {
      var meta = parseMobi(buf) || { title: "", author: "", cover: null };
      return loadImage(meta.cover).then(function (img) {
        var guess = f.name.replace(/\.[^.]+$/, "").replace(/[_]+/g, " ");
        var title = meta.title || guess;
        var cover = img ? pixelCover(img) : plainCover(title);
        picked = { file: f, format: ext, title: title, author: meta.author || "", cover: cover, real: !!img };
        $("lib-t").value = title;
        $("lib-a").value = picked.author;
        $("lib-meta").textContent = ext.toUpperCase() + " · " + size(f.size) + (img ? " · cover from the book" : " · no cover inside, made one");
        var pv = $("lib-preview-cover").getContext("2d");
        pv.clearRect(0, 0, COVER_W, COVER_H);
        pv.drawImage(cover, 0, 0);
        $("lib-preview").hidden = false;
        $("lib-put").hidden = false;
        sound("blip");
      });
    });
  }

  function put() {
    if (busy || !picked) return;
    var title = $("lib-t").value.trim(), author = $("lib-a").value.trim();
    if (!title) { $("lib-upload-error").textContent = "The book needs a title."; $("lib-t").focus(); return; }
    if (!picked.real) {                                       // the made-up cover follows the title as typed
      picked.cover = plainCover(title);
    }
    var p = picked;
    $("lib-upload-error").textContent = "";
    setBusy($("lib-put"), true, "Carrying it…");
    progress(0.02);
    toBlob(p.cover).then(function (coverBlob) {
      return call({ action: "library.upload", format: p.format, size: p.file.size, cover_size: coverBlob.size }).then(function (res) {
        if (!res.ok) throw new Error(problem(res));
        var up = res.data;
        return send(up.file.url, p.file, up.file.type, function (f) { progress(0.05 + f * 0.85); })
          .then(function () { return up.cover ? send(up.cover.url, coverBlob, up.cover.type, function () {}) : null; })
          .then(function () { progress(0.95); return call({ action: "library.commit", upload: up.upload, format: p.format, title: title, author: author }); })
          .then(function (res2) {
            if (!res2.ok) throw new Error(problem(res2));
            progress(1);
            fresh = res2.data.id || 0;
            take(res2.data);
            renderShelf();
            picked = null;
            $("lib-file").value = "";
            $("lib-preview").hidden = true;
            $("lib-put").hidden = true;
            sound("fanfare");
          });
      });
    }).catch(function (err) {
      $("lib-upload-error").textContent = err && err.message ? err.message : "The book didn't reach the shelf. Try again.";
    }).then(function () {
      setBusy($("lib-put"), false);
      window.setTimeout(function () { $("lib-progress").hidden = true; }, 600);
    });
  }

  /** PUT a file to a signed link, with progress (fetch can't report upload progress, XMLHttpRequest can). */
  function send(url, body, type, onProgress) {
    return new Promise(function (resolve, reject) {
      var x = new XMLHttpRequest();
      x.open("PUT", url);
      x.setRequestHeader("Content-Type", type);
      x.upload.onprogress = function (e) { if (e.lengthComputable) onProgress(e.loaded / e.total); };
      x.onload = function () {
        if (x.status >= 200 && x.status < 300) resolve();
        else reject(new Error("The bucket refused the book (HTTP " + x.status + "). Check the library's keys in Yandex Cloud."));
      };
      x.onerror = function () {
        reject(new Error("The bucket didn't let the page in. Check its CORS settings in Yandex Cloud (see README)."));
      };
      x.send(body);
    });
  }

  function progress(f) {
    $("lib-progress").hidden = false;
    $("lib-bar").style.transform = "scaleX(" + Math.max(0, Math.min(1, f)).toFixed(3) + ")";
  }

  // ------------------------------------------------------------ talking to the service
  function call(payload, asParty, asWord) {
    var body = { party: asParty || party, word: asWord || word };
    Object.keys(payload).forEach(function (k) { body[k] = payload[k]; });
    return fetch(API, {
      method: "POST",
      headers: { "Content-Type": "text/plain;charset=UTF-8" },
      body: JSON.stringify(body)
    })
      .then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (data) {
          return { ok: r.status === 200, status: r.status, data: data || {} };
        });
      })
      .catch(function () { return { ok: false, status: 0, data: {} }; });
  }

  function problem(res) {
    var err = res.data && res.data.error;
    if (res.status === 403 && err === "wrong_word") {
      if (word) forget();
      return party === "wonder" ? "That's not Her Majesty's secret word. The library stays shut."
        : "That's not the King's secret word. The library stays shut.";
    }
    if (err === "not_allowed") return "Only the King puts books on the shelves.";
    if (err === "library_not_configured") return "The library isn't set up on the server yet (the bucket, see README).";
    if (err === "library_full") return "The shelves are full.";
    if (err === "upload_missing") return "The file didn't arrive in the bucket. Try again.";
    if (err === "no_such_book") return "That book is gone already.";
    if (res.status === 400) return "Something is off with this book. Check it and try again.";
    if (res.status === 0) return "No connection to the royal post. Try again in a minute.";
    return "The royal post didn't answer. Try again in a minute.";
  }

  function setBusy(btn, on, label) {
    busy = on;
    if (on) { btn.setAttribute("data-label", btn.textContent); btn.textContent = label; }
    else if (btn.getAttribute("data-label")) btn.textContent = btn.getAttribute("data-label");
    btn.disabled = on;
    btn.classList.toggle("is-busy", on);
  }

  // ------------------------------------------------------------ the button under the seals
  function init() {
    var b = $("library-open");
    if (b) {
      var icon = b.querySelector(".hr-lib-btn__icon");
      if (icon) icon.innerHTML = pix(BOOK, 1);
      b.addEventListener("click", open);
    }
    if (/[?&]library\b/.test(window.location.search || "")) window.setTimeout(open, 500);
  }
  init();

  window.Library = {
    open: open,
    close: function () { if (dialog && dialog.open) dialog.close(); },
    parse: parseMobi
  };
})();
