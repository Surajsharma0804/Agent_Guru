/* The everyday window. It draws what the server reports: the orb's state comes
   from pipeline events, the turns from the turn record, questions from the
   orchestrator, components from the journal. */
(function () {
  "use strict";
  var token = (location.hash.match(/t=([A-Za-z0-9_\-]+)/) || [])[1] || "";
  var startTab = (location.hash.match(/tab=([a-z]+)/) || [])[1] || "talk";
  history.replaceState(null, "", location.pathname);
  var S = {}, tab = "talk", last = null, studioDrawn = false, keysDrawn = false, seenLog = 0;
  var TABS = ["talk", "tasks", "studio", "control", "doctor"];
  var selected = "guru", meterTimer, meterRequest;
  var lowMotion = matchMedia("(prefers-reduced-motion: reduce)");
  var QUICK = ["reminder", "weather", "app", "search"];
  var COMMANDS = QUICK.concat(["time", "recall", "remember", "calendar", "mail", "message",
    "screen", "sound", "media", "documents", "feedback"]);

  function $(id) { return document.getElementById(id); }
  function t(key) { return S[key] !== undefined ? S[key] : key; }
  function el(tag, attrs, text) {
    var e = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) { if (k === "class") e.className = attrs[k]; else e.setAttribute(k, attrs[k]); });
    if (text !== undefined) e.textContent = text;
    return e;
  }
  var icons = {
    talk: "M7 18l-4 3V6a3 3 0 0 1 3-3h12a3 3 0 0 1 3 3v9a3 3 0 0 1-3 3H7ZM8 9h8m-8 4h5",
    tasks: "M9 5H5v16h14V5h-4M9 3h6v4H9ZM8 14l3 3 5-6",
    studio: "M4 7h5m4 0h7M4 17h9m4 0h3M9 5h4v4H9ZM13 15h4v4h-4Z",
    control: "M3 3h7v7H3ZM14 3h7v7h-7ZM3 14h7v7H3ZM14 14h7v7h-7Z",
    doctor: "M2 12h5l3-9 4 18 3-9h5",
    reminder: "M5 10a7 7 0 0 1 14 0v4l2 3H3l2-3ZM10 20q2 3 4 0",
    weather: "M7 12a6 6 0 1 1 11 4h1a3 3 0 1 1 0 6H6a5 5 0 1 1 4-8M4 5 3 4m10-2V1m8 5 1-1",
    app: "M3 4h18v16H3ZM3 9h18M7 6.5h.1m3 0h.1",
    search: "M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0Zm-2 5 6 6"
  };
  function icon(name) {
    var ns = document.querySelector(".wordmark svg").namespaceURI;
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("class", "icon");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("aria-hidden", "true");
    var path = document.createElementNS(ns, "path");
    path.setAttribute("d", icons[name]);
    svg.appendChild(path);
    return svg;
  }

  function describe(button, text) {
    button.setAttribute("aria-label", text);
    button.title = text;
  }

  function updateClock() {
    var now = new Date();
    $("clock").textContent = now.toLocaleTimeString([], { hour12: false });
    $("date").textContent = now.toLocaleDateString([], { weekday: "short", day: "numeric", month: "short" });
  }

  function updateDraft() {
    var hasDraft = !!$("text").value;
    document.querySelectorAll("#shortcuts button, #add-task").forEach(function (b) { b.disabled = hasDraft; });
  }
  function draft(name) {
    if ($("text").value) return;
    if (tab !== "talk") show("talk");
    $("text").value = t("ws.prompt." + name);
    updateDraft();
    $("text").focus();
  }
  function shortcuts() {
    QUICK.forEach(function (name) {
      var button = el("button", { type: "button" }, t("ws.quick." + name));
      button.prepend(icon(name));
      button.addEventListener("click", function () { draft(name); });
      $("shortcuts").appendChild(button);
    });
    $("add-task").addEventListener("click", function () { draft("reminder"); });
    $("text").addEventListener("input", updateDraft);
    updateDraft();
  }

  function commandMenu() {
    var dialog = $("commands"), filter = $("filter");
    function matches() {
      var list = rows("examples"), query = filter.value.trim().toLowerCase();
      COMMANDS.forEach(function (name) {
        var title = t("ws.quick." + name), prompt = t("ws.prompt." + name);
        if (!(title + " " + prompt).toLowerCase().includes(query)) return;
        var item = el("button", { type: "button" }, title);
        item.appendChild(el("span", { class: "dim" }, prompt.trimEnd()));
        item.disabled = !!$("text").value;
        item.addEventListener("click", function () {
          dialog.close();
          draft(name);
        });
        list.appendChild(item);
      });
      $("no-results").hidden = !!list.childElementCount;
    }
    function open() {
      filter.value = "";
      $("draft-hint").textContent = t($("text").value ? "ws.occupied" : "ws.draft");
      matches();
      dialog.showModal();
      filter.focus();
    }
    describe($("close-commands"), t("ws.close"));
    describe($("browse"), t("ws.commands") + " (Ctrl+K)");
    $("browse").addEventListener("click", open);
    filter.addEventListener("input", matches);
    document.addEventListener("keydown", function (e) {
      if (tab !== "talk" || dialog.open || !e.ctrlKey || e.key.toLowerCase() !== "k") return;
      e.preventDefault();
      open();
    });
  }

  function api(method, path, body, deadline) {
    var opts = { method: method, headers: { "X-Genesis-Token": token } };
    if (body !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
    var timer;
    if (deadline) {
      var controller = new AbortController();
      opts.signal = controller.signal;
      timer = setTimeout(function () { controller.abort(); }, deadline);
    }
    return fetch(path, opts).then(function (r) {
      return r.json().then(function (j) { j._status = r.status; return j; });
    }).finally(function () { clearTimeout(timer); });
  }
  var notice;
  function say(text) {
    clearTimeout(notice);
    $("live").textContent = text;
    notice = setTimeout(function () { $("live").textContent = ""; }, 6000);
  }
  function failed() { say(t("ws.failed")); }
  function rows(id) { var n = $(id); n.textContent = ""; return n; }
  /* The page asks the server every 400 ms. Rebuilding a list each time took
     keyboard focus off its buttons before anyone could press them, so Yes,
     No and Repair could not be used without a mouse, and the live list read
     the whole conversation out again on every refresh. */
  var drawn = {};
  function changed(key, value) {
    var text = JSON.stringify(value);
    if (drawn[key] === text) return false;
    drawn[key] = text;
    return true;
  }

  function show(name) {
    tab = name;
    if (tab !== "talk") stopMeter();
    TABS.forEach(function (n) {
      $("p-" + n).classList.toggle("active", n === name);
      var b = $("t-" + n); b.setAttribute("aria-selected", String(n === name)); b.tabIndex = n === name ? 0 : -1;
    });
    if (name === "tasks") loadTasks();
    if (name === "studio") loadStudio();
    refresh();
  }

  function drawTabs() {
    var box = $("tabs");
    TABS.forEach(function (n, i) {
      var b = el("button", { role: "tab", id: "t-" + n, type: "button", class: "tab", "aria-controls": "p-" + n }, t("ws.tab." + n));
      b.prepend(icon(n));
      b.appendChild(el("span", { class: "compact", "aria-hidden": "true" }, t("ws.compact." + n)));
      describe(b, t("ws.tab." + n));
      b.addEventListener("click", function () { show(n); });
      b.addEventListener("keydown", function (e) {
        var d = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
        if (!d) return;
        var next = TABS[(i + d + TABS.length) % TABS.length];
        show(next); $("t-" + next).focus();
      });
      box.appendChild(b);
    });
  }

  function choosePersona(name) {
    selected = name;
    ["guru", "maya"].forEach(function (id) {
      $(id).setAttribute("aria-pressed", String(id === name));
    });
    var prompt = t(name === "maya" ? "ws.say.maya" : "ws.say");
    $("text").placeholder = prompt;
    document.querySelector("label[for=text]").textContent = prompt;
    if (last) drawExpression(last);
  }

  function drawExpression(w) {
    var active = ["speaking", "thinking", "listening"].includes(w.orb);
    var persona = active && w.personality ? w.personality : selected;
    var expression = w.expression || "neutral";
    if (w.personality !== persona || w.orb === "muted" || w.orb === "listening") expression = "neutral";
    if (changed("expression", [persona, expression])) {
      $("p-talk").dataset.persona = persona;
      $("orb").dataset.expression = expression;
      $("identity").textContent = t("ws." + persona);
    }
  }

  function stopMeter() {
    clearTimeout(meterTimer);
    meterTimer = null;
    if (meterRequest) meterRequest.abort();
    meterRequest = null;
    $("p-talk").removeAttribute("data-level");
  }

  function updateMeter() {
    if (tab !== "talk" || away || document.hidden || lowMotion.matches || !last ||
        !(last.orb === "speaking" || (last.orb === "listening" && last.microphone === "on"))) {
      stopMeter();
      return;
    }
    if (meterRequest || meterTimer) return;
    var req = new AbortController();
    meterRequest = req;
    var timeout = setTimeout(function () { req.abort(); }, 350);
    fetch("/api/level", { headers: { "X-Genesis-Token": token }, signal: req.signal })
      .then(function (r) { return r.ok ? r.json() : {}; })
      .then(function (data) {
        if (req !== meterRequest) return;
        var level = Number.isInteger(data.level) ? Math.min(8, Math.max(0, data.level)) : 0;
        $("p-talk").dataset.level = String(level);
      }).catch(function () {
        if (req === meterRequest) $("p-talk").dataset.level = "0";
      }).finally(function () {
        clearTimeout(timeout);
        if (req !== meterRequest) return;
        meterRequest = null;
        meterTimer = setTimeout(function () { meterTimer = null; updateMeter(); }, 100);
      });
  }

  function drawTalk(w) {
    var orb = $("orb");
    if (orb.dataset.state !== w.orb || !orb.hasAttribute("aria-label")) { orb.dataset.state = w.orb; orb.setAttribute("aria-label", t("ws.orb." + w.orb)); $("orb-label").textContent = t("ws.orb." + w.orb); }
    var mute = $("mute"), muted = w.microphone === "muted";
    mute.disabled = w.microphone === "none";
    mute.setAttribute("aria-pressed", String(muted));
    describe(mute, t(w.microphone === "none" ? "ws.nomic" : muted ? "ws.unmute" : "ws.mute"));
    $("voice").textContent = t(w.microphone === "none" ? "ws.nomic" : muted ? "ws.orb.muted" : "ws.wake");
    if (tab !== "talk") return;
    drawExpression(w);
    var conversation = document.querySelector(".conversation");
    var atEnd = conversation.scrollHeight - conversation.scrollTop - conversation.clientHeight < 40;
    var newQuestion = changed("questions", w.questions);
    var newTurns = rendered !== w.turns;
    $("p-talk").classList.toggle("active-chat", !!(w.turns.length || w.questions.length || w.waiting));
    $("queue").hidden = !w.waiting;
    $("queue").textContent = w.waiting ? t("ws.waiting").replace("{n}", w.waiting) : "";
    var latest = w.turns[w.turns.length - 1];
    // Submission can be accepted by the server but turned away by the queue.
    // In that case the same question still needs an answer.
    if (newQuestion || (newTurns && latest && ["busy", "starting", "stale"].includes(latest.status))) {
      drawQuestions(w);
    }
    if (newTurns) drawTurns(w);
    if ((newQuestion && w.questions.length) || (newTurns && atEnd)) conversation.scrollTop = conversation.scrollHeight;
  }

  function afterAction(result) {
    if (result.error || result._status >= 400) say(result.error || t("ws.failed"));
    refresh();
  }

  function drawQuestions(w) {
    var box = rows("questions");
    w.questions.forEach(function (q) {
      var card = el("div", { class: "panel question" });
      card.appendChild(el("p", { class: "dim" }, t(q.source === w.source ? "ws.q.typed" : "ws.q.spoken").replace("{turn}", q.turn)));
      card.appendChild(el("p", {}, q.question));
      if (q.source === w.source && q.requires_text) {
        card.appendChild(el("p", { class: "dim" }, t("ws.q.text")));
      } else if (q.source === w.source) {
        [["ws.yes", true, "btn small"], ["ws.no", false, "btn secondary small"]].forEach(function (b) {
          var btn = el("button", { class: b[2], type: "button" }, t(b[0]));
          btn.addEventListener("click", function () {
            var buttons = card.querySelectorAll("button");
            buttons.forEach(function (button) { button.disabled = true; });
            api("POST", "/api/answer", { source: q.source, turn: q.turn, yes: b[1] }, 10000).then(function (result) {
              if (result._status !== 202) buttons.forEach(function (button) { button.disabled = false; });
              afterAction(result);
            }).catch(function () {
              say(t("ws.rejected"));
              buttons.forEach(function (button) { button.disabled = false; });
            });
          });
          card.appendChild(btn);
        });
      } else {
        card.appendChild(el("p", { class: "dim" }, t("ws.q.byvoice")));
      }
      box.appendChild(card);
    });
  }

  var rendered = [];
  function drawTurns(w) {
    var list = $("turns");
    // Keep earlier replies in the live region, including any selected text.
    // When the bounded history rolls over, remove only the evicted prefix.
    if (w.turns.length && w.turns[0].turn != null) {
      var offset = rendered.findIndex(function (r) { return r.turn === w.turns[0].turn; });
      if (offset > 0) {
        rendered = rendered.slice(offset);
        while (offset-- > 0) list.firstChild.remove();
      }
    }
    w.turns.forEach(function (r, i) {
      var existing = list.children[i];
      if (existing && JSON.stringify(rendered[i]) === JSON.stringify(r)) return;
      var li = el("li", { class: "turn" });
      li.appendChild(el("span", { class: "who" }, t(r.source === w.source ? "ws.typed" : r.source === "voice" ? "ws.spoken" : "ws.other")));
      if (r.heard) li.appendChild(el("p", { class: "heard" }, r.heard));
      if (r.personality) li.appendChild(el("span", { class: "speaker " + r.personality }, t("ws." + r.personality)));
      li.appendChild(el("p", { class: r.said ? "said" : "dim" }, r.said || t(r.status === "working" ? "ws.working" : "ws.noreply")));
      if (r.sources && r.sources.length) {
        var src = el("ol", { class: "sources" });
        r.sources.forEach(function (s) {
          src.appendChild(el("li", {}, typeof s === "string" ? s : (s.title || s.url || JSON.stringify(s))));
        });
        li.appendChild(src);
      }
      if (existing) existing.replaceWith(li);
      else list.appendChild(li);
    });
    while (list.children.length > w.turns.length) list.lastChild.remove();
    rendered = w.turns;
  }

  function loadTasks() {
    var ul = rows("tasks");
    api("GET", "/api/tasks").then(function (j) {
      if (!Array.isArray(j.tasks) || j._status !== 200) {
        ul.appendChild(el("li", { class: "err" }, j.error || t("ws.failed")));
        return;
      }
      if (!j.tasks.length) ul.appendChild(el("li", { class: "dim" }, t("ws.notasks")));
      j.tasks.forEach(function (r) {
        var li = el("li");
        li.appendChild(el("span", { class: "mark " + (r.enabled ? "ok" : "unsupported") }));
        var details = el("div", {}, r.message);
        var schedule = [r.kind === "say" ? t("ws.reminder") : r.kind];
        if (r.fire_at) schedule.push(new Date(r.fire_at * 1000).toLocaleString());
        if (r.every_s) {
          var unit = r.every_s % 3600 === 0 ? 3600 : r.every_s % 60 === 0 ? 60 : 1;
          var duration = r.every_s / unit + (unit === 3600 ? " h" : unit === 60 ? " min" : " s");
          schedule.push(t("ws.repeat").replace("{duration}", duration));
        }
        if (!r.enabled) schedule.push(t("ws.paused"));
        details.appendChild(el("div", { class: "dim" }, schedule.join(" · ")));
        li.appendChild(details);
        ul.appendChild(li);
      });
    }).catch(function () { ul.appendChild(el("li", { class: "err" }, t("ws.failed"))); });
  }

  function loadStudio() {
    api("GET", "/api/owner").then(function (j) { if (document.activeElement !== $("owner")) $("owner").value = j.name || ""; }).catch(failed);
    api("GET", "/api/settings").then(function (j) {
      if (studioDrawn) return;
      if (!j.controls || !j.credentials) { failed(); return; }
      studioDrawn = true;
      var box = rows("studio"), groups = {};
      j.controls.forEach(function (c) {
        if (!groups[c.group]) { groups[c.group] = el("div", { class: "panel" }); groups[c.group].appendChild(el("h3", {}, c.group)); box.appendChild(groups[c.group]); }
        var row = el("label", { class: "tier" });
        var label = el("span", {}, c.label);
        row.appendChild(label);
        function showActive() {
          if (c.saved_value === undefined) return;
          var details = [t(c.value ? "ws.active.on" : "ws.active.off")];
          if (c.from_environment) details.push(t("ws.environment"));
          if (typeof c.saved_value === "boolean" && c.saved_value !== c.value) {
            details.push(t(c.saved_value ? "ws.saved.on" : "ws.saved.off"));
          }
          label.textContent = c.label + " (" + details.join(", ") + ")";
        }
        showActive();
        var input;
        if (c.control === "flag") { input = el("input", { type: "checkbox" }); input.checked = !!c.value; }
        else if (c.control === "choice") {
          input = el("select");
          c.choices.forEach(function (o) { input.appendChild(el("option", { value: o }, o)); });
          if (c.value) input.value = c.value;
        } else { input = el("input", { type: c.control === "number" ? "number" : "text", value: c.value === null || c.value === undefined ? "" : c.value }); }
        input.dataset.key = c.key;
        input.addEventListener("change", function () {
          var value = c.control === "flag" ? input.checked : input.value;
          if (c.saved_value !== undefined) input.disabled = true;
          api("POST", "/api/setting", { key: c.key, value: value }).then(function (r) {
            if (r.error || r._status !== 200) {
              if (c.saved_value !== undefined) input.checked = !value;
              say(r.error || t("ws.save.failed"));
              return;
            }
            if (c.saved_value !== undefined) c.saved_value = value;
            say(t("ws.saved"));
          }).catch(function () {
            if (c.saved_value !== undefined) input.checked = !value;
            say(t("ws.save.failed"));
          }).finally(function () {
            if (c.saved_value !== undefined) {
              input.disabled = false;
              showActive();
            }
          });
        });
        row.appendChild(input);
        groups[c.group].appendChild(row);
      });
      if (keysDrawn) return;
      keysDrawn = true;
      var keys = rows("keys");
      Object.keys(j.credentials).forEach(function (name) {
        var row = el("label", { class: "tier" });
        var state = el("span", {}, name + ": " + t(j.credentials[name] === "set" ? "ws.key.set" : "ws.key.notset"));
        row.appendChild(state);
        var input = el("input", { type: "password", autocomplete: "off", "aria-label": name });
        input.addEventListener("change", function () {
          api("POST", "/api/credential", { name: name, value: input.value }).then(function (r) {
            input.value = "";
            if (r.state === "set") state.textContent = name + ": " + t("ws.key.set");
            say(r.error || t("ws.saved"));
          }).catch(function () { input.value = ""; failed(); });
        });
        row.appendChild(input); keys.appendChild(row);
      });
    }).catch(failed);
  }

  function drawControl(g) {
    if (changed("control", [g.titles, g.installed, !!g.running])) drawComponents(g);
    api("GET", "/api/events?after=" + seenLog).then(function (j) {
      (j.events || []).forEach(function (e) {
        seenLog = e.seq;
        if (e.kind === "progress" || e.kind === "log") return;
        $("history").textContent += new Date(e.ts * 1000).toLocaleString() + "  " + e.component_id + "  " + e.kind + "\n";
      });
    }).catch(failed);
  }

  function drawComponents(g) {
    var body = rows("control");
    Object.keys(g.titles).forEach(function (id) {
      var info = g.titles[id], on = g.installed.indexOf(id) >= 0, tr = el("tr");
      tr.appendChild(el("td", {}, info.title));
      tr.appendChild(el("td", { class: "state-label state-" + (on ? "verified" : "skipped") }, t(on ? "state.verified" : "ws.notinstalled")));
      var cell = el("td");
      [[on ? "repair" : "install", on ? "ws.repair" : "ws.install"]].concat(on && info.tier !== "core" ? [["remove", "ws.remove"]] : []).forEach(function (a) {
        var b = el("button", { class: "btn secondary small", type: "button" }, t(a[1]));
        b.disabled = !!g.running;
        b.addEventListener("click", function () { api("POST", "/api/component", { id: id, action: a[0] }).then(function (r) { say(r.error || t("ws.started")); refresh(); }).catch(failed); });
        cell.appendChild(b);
      });
      tr.appendChild(cell); body.appendChild(tr);
    });
  }

  function drawDoctor(g) {
    if (!changed("doctor", [g.components, g.titles])) return;
    var ul = rows("doctor");
    Object.keys(g.components).forEach(function (id) {
      var c = g.components[id], d = c.detail || {}, label = d.result || c.state;
      if (c.state === "started") label = "started";
      var li = el("li");
      li.appendChild(el("span", { class: "state-label state-" + label.replace(/ /g, "_") }, label));
      li.appendChild(el("span", {}, g.titles[id] ? g.titles[id].title : id));
      var info = el("span", { class: "value" }, d.explanation || d.detail || c.error || "");
      if (["FAILED", "NOT INSTALLED", "failed"].indexOf(label) >= 0) {
        var fix = el("button", { class: "btn small", type: "button" }, t("ws.repair"));
        fix.addEventListener("click", function () { api("POST", "/api/component", { id: id, action: "repair" }).then(function (r) { say(r.error || t("ws.started")); }).catch(failed); });
        info.appendChild(fix);
      }
      li.appendChild(info); ul.appendChild(li);
    });
  }

  /* The window can outlive the assistant: Quit from the tray, or a restart. Left
     unhandled, this was an error in the page and a screen that looked alive. */
  var away = null;
  function lost(now) {
    if (now === away) return;
    document.body.dataset.link = now ? "offline" : "online";
    $("link").textContent = t(now ? "ws.offline" : "ws.online");
    if (now) {
      stopMeter();
      $("mute").disabled = true;
      $("voice").textContent = "";
    }
    if (away !== null) say(t(now ? "ws.lost" : "ws.back"));
    away = now;
    $("orb-label").textContent = t(now ? "ws.lost" : "ws.orb." + $("orb").dataset.state);
    $("orb").setAttribute("aria-label", $("orb-label").textContent);
  }

  var polling = false, followUp;
  function refresh() {
    if (polling) return;
    polling = true;
    var since = !away && last && last.turns.length ? "?since=" + last.seq : "";
    api("GET", "/api/workspace" + since, undefined, 3000).then(function (w) {
      if (w._status !== 200 || !w.orb) { lost(true); return; }
      if (!w.turns && last && last.seq === w.seq) w.turns = last.turns;
      if (!Array.isArray(w.turns)) { lost(true); return; }
      if (last && last.orb !== w.orb) stopMeter();
      last = w;
      drawTalk(w);
      lost(false);
      updateMeter();
      if (tab === "control" || tab === "doctor") {
        return api("GET", "/api/state", undefined, 3000).then(function (g) {
          var available = !!g.titles;
          $("control-lede").textContent = t(available ? "ws.control.lede" : "ws.control.none");
          $("run-doctor").disabled = $("export").disabled = !available;
          if (!available) {
            if (changed("missing", true)) rows("doctor").appendChild(el("li", { class: "dim" }, t("ws.control.none")));
            return;
          }
          if (tab === "control") drawControl(g);
          if (tab === "doctor") drawDoctor(g);
        }).catch(failed);
      }
    }).catch(function () { lost(true); }).finally(function () { polling = false; });
  }

  fetch("ui/strings.en.json").then(function (r) { return r.json(); }).then(function (strings) {
    S = strings;
    document.querySelectorAll("[data-s]").forEach(function (n) { n.textContent = t(n.getAttribute("data-s")); });
    document.querySelectorAll("[data-p]").forEach(function (n) { n.setAttribute("placeholder", t(n.getAttribute("data-p"))); });
    describe($("contrast"), t("contrast"));
    describe($("mute"), t("ws.mute"));
    updateClock();
    setInterval(updateClock, 1000);
    drawTabs();
    $("personas").setAttribute("aria-label", t("ws.personas"));
    ["guru", "maya"].forEach(function (name) {
      $(name).addEventListener("click", function () { choosePersona(name); });
    });
    document.addEventListener("visibilitychange", updateMeter);
    lowMotion.addEventListener("change", updateMeter);
    shortcuts();
    commandMenu();
    $("say").addEventListener("submit", function (e) {
      e.preventDefault();
      var box = $("text"), text = box.value.trim();
      var send = $("say").querySelector("button"), draftText = box.value;
      if (!text || send.disabled) return;
      send.disabled = true;
      var turn = { text: text };
      if (selected === "maya") turn.personality = selected;
      var pending = last && last.questions.find(function (q) { return q.source === last.source; });
      if (pending) turn.question = pending.turn;
      api("POST", "/api/turn", turn, 10000).then(function (r) {
        if (r._status !== 202 || !r.accepted) { say(r.error || t("ws.rejected")); return; }
        if (box.value === draftText) box.value = "";
        updateDraft();
        refresh();
        // The first read can race the queued turn. Give short local replies
        // one early refresh instead of waiting for the next 400 ms poll.
        clearTimeout(followUp);
        followUp = setTimeout(refresh, 70);
      }).catch(function () { say(t("ws.rejected")); }).finally(function () { send.disabled = false; });
    });
    $("text").addEventListener("keydown", function (e) {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("say").requestSubmit(); }
    });
    $("mute").addEventListener("click", function () {
      api("POST", "/api/mic", { muted: !(last && last.microphone === "muted") }).then(afterAction).catch(failed);
    });
    $("owner").addEventListener("change", function () {
      api("POST", "/api/owner", { name: $("owner").value }).then(function (r) { say(r.error || t("ws.saved")); }).catch(failed);
    });
    $("run-doctor").addEventListener("click", function () { api("POST", "/api/verify", {}).then(afterAction).catch(failed); });
    $("export").addEventListener("click", function () {
      api("GET", "/api/report").then(function (r) {
        if (r._status !== 200) { say(r.error || t("ws.failed")); return; }
        delete r._status;
        var a = el("a", { download: "agent-guru-report.json" });
        a.href = URL.createObjectURL(new Blob([JSON.stringify(r, null, 1)], { type: "application/json" }));
        document.body.appendChild(a); a.click(); a.remove();
        setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
      }).catch(failed);
    });
    $("contrast").addEventListener("click", function () {
      var on = document.documentElement.dataset.contrast !== "high";
      document.documentElement.dataset.contrast = on ? "high" : "";
      $("contrast").setAttribute("aria-pressed", String(on));
    });
    show(TABS.indexOf(startTab) >= 0 ? startTab : "talk");
    setInterval(refresh, 400);
    setInterval(function () { api("POST", "/api/heartbeat", {}).catch(function () { lost(true); }); }, 10000);
  });
})();
