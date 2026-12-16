/* House Rules: the Book of complaints & suggestions.
 *
 * The "Complaint book" button under the seals opens a book that only the 8th Wonder can write in. She opens it
 * with her own secret word (the one she sealed with), picks Complaint, Suggestion or Thanks, writes, and presses
 * Seal & send. The petition goes to the seal service ("book.add"); once it is stored, the delivery scene plays
 * (SCENES.petition in scenes.js: quill and wax, a dove, the dragon, the royal complaints box). Under the form she
 * sees her petitions with the King's stamps and answers.
 * Ruslan comes in through "The King's entrance" with his word: he sees every petition and gives each a status and
 * an answer ("book.update"). Words are checked by the service, which keeps the book encrypted in the repository.
 * The word stays in this page's memory only while it is open; "Lock the book" forgets it.
 * Opening the page with ?book opens the book straight away.
 */
(function () {
  "use strict";

  var cfg = window.HOUSE_RULES_CONFIG || {};
  var API = String(cfg.api || "").trim();
  var MAX_TEXT = 1000, MAX_REPLY = 500;

  var KINDS = {
    complaint: { label: "Complaint", icon: "scales", word: "COMPLAINT", sent: "Complaint delivered" },
    suggestion: { label: "Suggestion", icon: "chat", word: "SUGGESTION", sent: "Suggestion delivered" },
    thanks: { label: "Thanks", icon: "hearts", word: "THANK YOU", sent: "Thanks delivered" }
  };
  var STATUSES = [
    { id: "new", label: "Received", tone: "ink" },
    { id: "review", label: "Under review", tone: "gold" },
    { id: "accepted", label: "Granted", tone: "leaf" },
    { id: "done", label: "Fulfilled", tone: "leaf" },
    { id: "declined", label: "Declined", tone: "wax" }
  ];
  var PARTY = {
    wonder: {
      kicker: "Royal chancellery",
      lock: "Only Her Majesty the 8th Wonder may write in this book. Whisper your secret word to open it.",
      swap: "The King's entrance"
    },
    ruslan: {
      kicker: "The King's desk",
      lock: "The King opens the book with his own secret word, to read the petitions and answer them.",
      swap: "Back to the Queen's door"
    }
  };

  var dialog = null, party = "wonder", word = "", role = null, entries = [], busy = false, opener = null, fresh = 0;
  // the word typed here also opens the library (library.js), and back: one unlock per visit, kept in memory only
  var keys = window.HouseKeys || (window.HouseKeys = {
    party: "", word: "",
    set: function (p, w) { this.party = p; this.word = w; },
    forget: function () { this.party = ""; this.word = ""; }
  });

  function $(id) { return document.getElementById(id); }
  function icon(name, size) { return window.Svitok ? window.Svitok.icon(name, size) : ""; }
  function sound(name) { if (window.Scenes && window.Scenes.sound) window.Scenes.sound(name); }
  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function reducedMotion() {
    return !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  }
  function statusOf(id) {
    for (var i = 0; i < STATUSES.length; i++) if (STATUSES[i].id === id) return STATUSES[i];
    return STATUSES[0];
  }
  function when(iso) {
    var d = new Date(iso);
    if (isNaN(d.getTime())) return "";
    return d.toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" }) + ", " +
      d.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
  }

  // ------------------------------------------------------------ the padlock on the cover (pixel art as SVG)
  var LOCK_PAL = { k: "#22120a", S: "#8d969b", s: "#d5dbdd", y: "#f6d36b", Y: "#dca12c" };
  var LOCK_SHUT = [".......", ".......", "..kkk..", ".kSsSk.", "kSk.kSk", "kSk.kSk", "kkkkkkk",
    "kyyyyYk", "kyYkYYk", "kYYkYYk", "kYYYYYk", "kkkkkkk"];
  var LOCK_OPEN = ["..kkk..", ".kSsSk.", "kSk.kSk", "kSk.kk.", "kSk....", "kSk....", "kkkkkkk",
    "kyyyyYk", "kyYkYYk", "kYYkYYk", "kYYYYYk", "kkkkkkk"];
  function pix(rows, k) {
    var w = rows[0].length, h = rows.length, out = [];
    rows.forEach(function (row, y) {
      for (var x = 0; x < w; x++) {
        var c = row.charAt(x);
        if (c !== ".") out.push('<rect x="' + x + '" y="' + y + '" width="1" height="1" fill="' + LOCK_PAL[c] + '"/>');
      }
    });
    return '<svg xmlns="http://www.w3.org/2000/svg" aria-hidden="true" focusable="false" viewBox="0 0 ' + w + " " + h +
      '" width="' + w * k + '" height="' + h * k + '" shape-rendering="crispEdges">' + out.join("") + "</svg>";
  }

  // ------------------------------------------------------------ the window
  function build() {
    if (dialog) return;
    dialog = document.createElement("dialog");
    dialog.className = "hr-dialog hr-book";
    dialog.id = "book";
    dialog.setAttribute("aria-labelledby", "book-title");
    var kinds = Object.keys(KINDS).map(function (id, i) {
      var k = KINDS[id];
      return '<label class="hr-kind"><input type="radio" name="book-kind" value="' + id + '"' + (i ? "" : " checked") + ">" +
        '<span class="hr-kind__face"><span class="hr-kind__icon">' + icon(k.icon, 32) + "</span>" + k.label + "</span></label>";
    }).join("");
    dialog.innerHTML =
      '<div class="hr-dialog__frame hr-book__frame">' +
      '<p class="hr-dialog__kicker" id="book-kicker">Royal chancellery</p>' +
      '<h2 class="hr-dialog__title hr-book__title" id="book-title">Book of complaints &amp; suggestions</h2>' +

      '<form class="hr-book__lock" id="book-lock" novalidate>' +
      '<div class="hr-dialog__icon hr-book__cover" id="book-cover" aria-hidden="true">' + icon("letter", 64) +
      '<span class="hr-book__padlock" id="book-padlock">' + pix(LOCK_SHUT, 4) + "</span></div>" +
      '<p class="hr-dialog__text" id="book-lock-text"></p>' +
      '<label class="hr-book__label" for="book-word">Secret word</label>' +
      '<input class="hr-book__input" id="book-word" type="password" autocomplete="off" autocapitalize="none" ' +
      'autocorrect="off" spellcheck="false" maxlength="200">' +
      '<p class="hr-error" id="book-lock-error" role="alert"></p>' +
      '<div class="hr-book__row"><button class="sv-btn" type="submit" id="book-unlock">Open the book</button>' +
      '<button class="sv-btn sv-btn--quiet" type="button" data-close>Close</button></div>' +
      '<button class="hr-book__swap" type="button" id="book-swap"></button>' +
      "</form>" +

      '<section class="hr-book__page" id="book-her" hidden aria-label="Write a petition">' +
      '<form class="hr-book__form" id="book-form" novalidate>' +
      '<fieldset class="hr-kinds"><legend class="hr-book__label">What is it?</legend>' + kinds + "</fieldset>" +
      '<label class="hr-book__label" for="book-text">Your petition</label>' +
      '<textarea class="hr-book__input hr-book__text" id="book-text" rows="5" maxlength="' + MAX_TEXT + '" ' +
      'placeholder="Her Majesty hereby declares…"></textarea>' +
      '<p class="hr-book__count" id="book-count" aria-live="polite">0 / ' + MAX_TEXT + "</p>" +
      '<p class="hr-error" id="book-form-error" role="alert"></p>' +
      '<button class="sv-btn hr-book__send" type="submit" id="book-send">Seal &amp; send</button>' +
      "</form>" +
      '<h3 class="hr-book__h">Your petitions</h3>' +
      '<ol class="hr-entries" id="book-list-her"></ol>' +
      "</section>" +

      '<section class="hr-book__page" id="book-his" hidden aria-label="Petitions to answer">' +
      '<p class="hr-book__summary" id="book-summary" aria-live="polite"></p>' +
      '<ol class="hr-entries" id="book-list-his"></ol>' +
      "</section>" +

      '<div class="hr-book__row hr-book__foot" id="book-foot" hidden>' +
      '<button class="sv-btn sv-btn--quiet" type="button" id="book-lockup">Lock the book</button>' +
      '<button class="sv-btn sv-btn--quiet" type="button" data-close>Close</button></div>' +
      "</div>";
    document.body.appendChild(dialog);

    $("book-lock").addEventListener("submit", function (e) { e.preventDefault(); unlock(); });
    $("book-swap").addEventListener("click", function () {
      party = party === "wonder" ? "ruslan" : "wonder";
      showLock(true);
    });
    $("book-form").addEventListener("submit", function (e) { e.preventDefault(); send(); });
    $("book-text").addEventListener("input", count);
    $("book-lockup").addEventListener("click", function () { forget(); showLock(true); });
    Array.prototype.forEach.call(dialog.querySelectorAll('input[name="book-kind"]'), function (r) {
      r.addEventListener("change", function () { sound("blip"); });
    });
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
    $("book-list-his").addEventListener("click", deskClick);
  }

  function open() {
    build();
    if (!dialog.open) {
      opener = document.activeElement;
      try { dialog.showModal(); } catch (e) { dialog.setAttribute("open", ""); }
      document.body.classList.add("hr-modal");
    }
    if (word && role) {                       // still unlocked from earlier: show it and fetch what's new
      showBook();
      call({ action: "book.read" }).then(function (res) { if (res.ok) { take(res.data); showBook(); } });
    } else if (keys.word && API) {            // unlocked in the library: try the same word here
      showLock(false);
      var p0 = keys.party, w0 = keys.word;
      call({ action: "book.read" }, p0, w0).then(function (res) {
        if (!res.ok || !dialog.open || word) return;
        party = p0; word = w0;
        take(res.data);
        showBook();
      });
    } else {
      showLock(false);
    }
  }

  function forget() { word = ""; role = null; entries = []; keys.forget(); }

  // ------------------------------------------------------------ the lock
  function showLock(swapped) {
    var p = PARTY[party];
    $("book-kicker").textContent = p.kicker;
    $("book-lock-text").textContent = p.lock;
    $("book-swap").textContent = p.swap;
    $("book-lock-error").textContent = "";
    $("book-padlock").innerHTML = pix(LOCK_SHUT, 4);
    $("book-cover").classList.remove("is-open", "is-wrong");
    $("book-lock").hidden = false;
    $("book-her").hidden = true;
    $("book-his").hidden = true;
    $("book-foot").hidden = true;
    $("book-word").value = "";
    $("book-unlock").disabled = false;
    if (!API) {
      $("book-lock-error").textContent = "The royal post isn't connected yet (see README), so the book can't open.";
      $("book-unlock").disabled = true;
    }
    turn($("book-lock"));
    if (swapped) sound("blip");
    window.setTimeout(function () { try { $("book-word").focus({ preventScroll: true }); } catch (e) { /* old browser */ } }, 0);
  }

  function unlock() {
    if (busy || !API) return;
    var w = $("book-word").value;
    if (!w.trim()) { $("book-lock-error").textContent = "Type the secret word first."; return; }
    setBusy($("book-unlock"), true, "Opening…");
    $("book-lock-error").textContent = "";
    var tryParty = party;
    call({ action: "book.read" }, tryParty, w).then(function (res) {
      setBusy($("book-unlock"), false);
      if (!res.ok) {
        $("book-lock-error").textContent = problem(res);
        if (res.status === 403) wrong();
        return;
      }
      word = w;
      keys.set(tryParty, w);
      party = tryParty;
      take(res.data);
      $("book-padlock").innerHTML = pix(LOCK_OPEN, 4);
      $("book-cover").classList.add("is-open");
      sound("click");
      window.setTimeout(function () { sound("chime"); }, 120);
      window.setTimeout(function () { if (dialog.open && word) showBook(); }, reducedMotion() ? 0 : 700);
    });
  }

  function wrong() {
    var c = $("book-cover");
    c.classList.remove("is-wrong");
    void c.offsetWidth;                        // restart the shake
    c.classList.add("is-wrong");
    sound("nope");
    $("book-word").select();
  }

  // ------------------------------------------------------------ the open book
  function take(data) {
    role = data && data.role === "ruslan" ? "ruslan" : "wonder";
    entries = (data && Array.isArray(data.entries) ? data.entries : []).slice().sort(function (a, b) { return b.id - a.id; });
  }

  function showBook() {
    $("book-lock").hidden = true;
    $("book-foot").hidden = false;
    $("book-kicker").textContent = PARTY[role].kicker;
    if (role === "wonder") {
      $("book-her").hidden = false;
      $("book-his").hidden = true;
      $("book-form-error").textContent = "";
      count();
      renderHer();
      turn($("book-her"));
    } else {
      $("book-his").hidden = false;
      $("book-her").hidden = true;
      renderHis();
      turn($("book-his"));
    }
  }

  function turn(page) {                       // a page turning in: restart the little animation
    page.classList.remove("is-turning");
    void page.offsetWidth;
    page.classList.add("is-turning");
  }

  function count() {
    var n = $("book-text").value.length;
    $("book-count").textContent = n + " / " + MAX_TEXT;
    $("book-count").classList.toggle("is-full", n >= MAX_TEXT);
  }

  function stampHtml(e, animate) {
    var st = statusOf(e.status);
    return '<span class="hr-stamp hr-stamp--' + st.tone + (animate ? " is-thump" : "") + '">' + esc(st.label) + "</span>";
  }

  function entryHead(e) {
    var k = KINDS[e.kind] || KINDS.complaint;
    return '<div class="hr-entry__head"><span class="hr-entry__icon" aria-hidden="true">' + icon(k.icon, 32) + "</span>" +
      '<span class="hr-entry__kind">' + esc(k.label) + ' <span class="hr-entry__no">#' + e.id + "</span></span>" +
      '<time class="hr-entry__date" datetime="' + esc(e.at || "") + '">' + esc(when(e.at)) + "</time></div>" +
      '<p class="hr-entry__text">' + esc(e.text) + "</p>";
  }

  function replyHtml(e) {
    var out = "";
    if (e.reply) {
      out += '<div class="hr-entry__reply"><span class="hr-entry__crown" aria-hidden="true">' + icon("crown", 32) + "</span>" +
        "<p><b>The King replies</b>" + esc(e.reply) + "</p></div>";
    }
    if (e.status === "declined") out += '<p class="hr-entry__appeal">Appeals are accepted in the form of kisses (Rule #15).</p>';
    return out;
  }

  function renderHer() {
    var list = $("book-list-her");
    if (!entries.length) {
      list.innerHTML = '<li class="hr-entries__empty">No petitions yet. The King\'s conscience is clear… for now.</li>';
      return;
    }
    list.innerHTML = entries.map(function (e, i) {
      var k = e.kind in KINDS ? e.kind : "complaint";
      return '<li class="hr-entry hr-entry--' + k + (e.id === fresh ? " is-fresh" : "") + '" style="--i:' + Math.min(i, 6) + '">' +
        stampHtml(e, true) + entryHead(e) + replyHtml(e) + "</li>";
    }).join("");
    fresh = 0;
  }

  function renderHis() {
    summary();
    $("book-list-his").innerHTML = entries.map(function (e, i) { return deskEntry(e, i, true); }).join("");
  }

  function summary() {
    var counts = {};
    entries.forEach(function (e) { counts[e.status] = (counts[e.status] || 0) + 1; });
    var parts = STATUSES.filter(function (s) { return counts[s.id]; }).map(function (s) { return counts[s.id] + " " + s.label.toLowerCase(); });
    $("book-summary").textContent = entries.length
      ? entries.length + (entries.length === 1 ? " petition: " : " petitions: ") + parts.join(" · ")
      : "No petitions. Peace in the kingdom.";
  }

  function deskEntry(e, i, animate) {
    var k = e.kind in KINDS ? e.kind : "complaint";
    var chips = STATUSES.map(function (s) {
      return '<button class="hr-chip hr-chip--' + s.tone + '" type="button" data-status="' + s.id + '" aria-pressed="' +
        (s.id === e.status) + '">' + esc(s.label) + "</button>";
    }).join("");
    return '<li class="hr-entry hr-entry--' + k + '" data-id="' + e.id + '" style="--i:' + Math.min(i, 6) + '">' +
      stampHtml(e, animate) + entryHead(e) +
      '<div class="hr-entry__desk">' +
      '<div class="hr-chips" role="group" aria-label="Status of petition #' + e.id + '">' + chips + "</div>" +
      '<label class="hr-book__label" for="reply-' + e.id + '">Your answer</label>' +
      '<textarea class="hr-book__input hr-book__reply" id="reply-' + e.id + '" rows="2" maxlength="' + MAX_REPLY + '">' +
      esc(e.reply || "") + "</textarea>" +
      '<div class="hr-entry__save"><button class="sv-btn" type="button" data-save>Stamp it</button>' +
      '<span class="hr-entry__msg" role="status"></span></div>' +
      "</div></li>";
  }

  function deskClick(e) {
    var chip = e.target.closest && e.target.closest("[data-status]");
    var li = e.target.closest && e.target.closest(".hr-entry");
    if (!li) return;
    if (chip) {
      Array.prototype.forEach.call(li.querySelectorAll("[data-status]"), function (b) {
        b.setAttribute("aria-pressed", String(b === chip));
      });
      sound("blip");
      return;
    }
    if (e.target.closest("[data-save]")) save(li);
  }

  function save(li) {
    if (busy) return;
    var id = +li.getAttribute("data-id");
    var pressed = li.querySelector('[data-status][aria-pressed="true"]');
    var reply = li.querySelector("textarea").value;
    var btn = li.querySelector("[data-save]"), msg = li.querySelector(".hr-entry__msg");
    msg.textContent = "";
    setBusy(btn, true, "Stamping…");
    call({ action: "book.update", id: id, status: pressed ? pressed.getAttribute("data-status") : "new", reply: reply })
      .then(function (res) {
        setBusy(btn, false);
        if (!res.ok) { msg.textContent = problem(res); if (!word) showLock(false); return; }
        take(res.data);
        var e = entries.filter(function (x) { return x.id === id; })[0];
        if (!e) { renderHis(); return; }
        var holder = document.createElement("ol");
        holder.innerHTML = deskEntry(e, 0, true);
        var fresh2 = holder.firstChild;
        li.parentNode.replaceChild(fresh2, li);
        fresh2.querySelector(".hr-entry__msg").textContent = "Stamped.";
        sound("gavel");
        summary();
        fresh2.querySelector("[data-save]").focus({ preventScroll: true });
      });
  }

  // ------------------------------------------------------------ her petition
  function send() {
    if (busy) return;
    var kindEl = dialog.querySelector('input[name="book-kind"]:checked');
    var kind = kindEl ? kindEl.value : "complaint";
    var text = $("book-text").value;
    if (!text.trim()) {
      $("book-form-error").textContent = "The page is still empty. Write a few words first.";
      $("book-text").focus();
      return;
    }
    $("book-form-error").textContent = "";
    setBusy($("book-send"), true, "Sealing…");
    call({ action: "book.add", kind: kind, text: text }).then(function (res) {
      setBusy($("book-send"), false);
      if (!res.ok) {
        var why = problem(res);
        if (!word) { showLock(false); $("book-lock-error").textContent = why; return; }
        $("book-form-error").textContent = why;
        return;
      }
      fresh = res.data.id || 0;
      take(res.data);
      $("book-text").value = "";
      count();
      renderHer();
      if (window.Scenes && window.Scenes.play) {
        window.Scenes.play("petition", { word: KINDS[kind].word, title: KINDS[kind].sent });
        var sc = $("scene");
        if (sc) sc.addEventListener("close", function () {
          if (dialog.open) document.body.classList.add("hr-modal");
        }, { once: true });
      } else {
        sound("fanfare");
      }
    });
  }

  // ------------------------------------------------------------ talking to the service
  function call(payload, asParty, asWord) {
    var body = { party: asParty || party, word: asWord || word };
    Object.keys(payload).forEach(function (k) { body[k] = payload[k]; });
    return fetch(API, {
      method: "POST",
      headers: { "Content-Type": "text/plain;charset=UTF-8" },   // a "simple" request: no CORS preflight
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
      return party === "wonder" ? "That's not Her Majesty's secret word. The book stays shut."
        : "That's not the King's secret word. The book stays shut.";
    }
    if (err === "not_allowed") return party === "wonder" ? "Only the 8th Wonder may write here." : "Only the King may stamp petitions.";
    if (err === "book_not_configured") return "The book isn't set up on the server yet (BOOK_KEY, see README).";
    if (err === "book_unreadable") return "The book can't be read: the server's BOOK_KEY has changed.";
    if (err === "book_full") return "The book is full. Time for a new volume (ask the King).";
    if (err === "no_such_entry") return "That petition is gone.";
    if (res.status === 400) return "Something is off with this page. Check it and try again.";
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
    var b = $("book-open");
    if (!b) return;
    b.addEventListener("click", open);
    if (/[?&]book\b/.test(window.location.search || "")) window.setTimeout(open, 500);
  }
  init();

  window.Book = { open: open, close: function () { if (dialog && dialog.open) dialog.close(); } };
})();
