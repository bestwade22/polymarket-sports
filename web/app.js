/* NBA Polymarket Bot dashboard.
 *
 * The API base URL is read from a query parameter so the same static files
 * work against a local server or a deployed API Gateway:
 *
 *   index.html?api=http://127.0.0.1:8000/dashboard
 *
 * With no parameter the page tries, in order:
 *   1. ?api=
 *   2. window.API_BASE (set by an inline script or a config.js)
 *   3. "/dashboard"  (the API Gateway path)
 *
 * All times shown are Hong Kong time (HKT). The date picker works in HKT
 * dates, because that is the calendar the reader is looking at. The data
 * itself is stored under ET dates - the DynamoDB ``DATE#<day>``
 * partitions, the ``et_date`` field and the Polymarket event slugs are all
 * ET - so the picker converts the HKT date to the ET slate played out
 * during it before it calls the API. A game played on the evening of
 * 27 Nov ET tips off in the early hours of 28 Nov HKT, so picking
 * "28 Nov" loads the ET 27 Nov slate.
 */

(function () {
  "use strict";

  var REFRESH_MS = 20000;

  /* --- view state -------------------------------------------------------
   *
   * The table can show several slates at once: the selected day plus the
   * older days appended while scrolling. Everything the render functions
   * need is kept here, so a filter change can re-render without a fetch.
   */

  var DAYS_PER_BATCH = 7;      // ET days requested per scroll batch
  var INITIAL_DAYS = 7;        // ET days requested on a fresh load
  var MAX_LOADED_DAYS = 365;   // how far back the table will walk

  var state = {
    days: [],        // newest first: [{ date, games: [], trades: [] }]
    filters: {       // one dropdown per field; "all" means no constraint
      dateFrom: "all",
      dateTo: "all",
      status: "all",
      threshold: "all",
      lowest: "all",
      result: "all"
    },
    loading: false,
    exhausted: false,
    emptyBatches: 0,
    loadedRange: null,  // { top, bottom } of the days loaded so far
    lastPayload: null
  };

  /* --- diagnostics ------------------------------------------------------
   *
   * Every step of the fetch/render lifecycle is recorded here. The entries
   * are shown on the page (Diagnostics panel) and mirrored to the browser
   * console, so a failure can be diagnosed from either place without
   * having to reproduce it in dev tools.
   */

  var diagEntries = [];

  function diagStamp() {
    var d = new Date();
    return d.toTimeString().slice(0, 8) + "." +
      String(d.getMilliseconds()).padStart(3, "0");
  }

  function diag(level, message, detail) {
    var entry = {
      ts: diagStamp(),
      level: level,
      message: String(message),
      detail: detail === undefined ? null : detail
    };
    diagEntries.push(entry);
    if (diagEntries.length > 200) diagEntries.shift();

    if (level === "error") {
      console.error("[dashboard]", entry.message, entry.detail || "");
    } else if (level === "warn") {
      console.warn("[dashboard]", entry.message, entry.detail || "");
    } else {
      console.log("[dashboard]", entry.message, entry.detail || "");
    }

    renderDiag();
  }

  function renderDiag() {
    var grid = el("diag-grid");
    var box = el("diag-log");
    if (!grid || !box) return;

    var last = diagEntries[diagEntries.length - 1];
    var url = el("diag-url");
    if (url) url.textContent = last && last.detail && last.detail.url
      ? last.detail.url : "-";

    var status = el("diag-status");
    if (status) {
      var st = last && last.detail && last.detail.status;
      status.textContent = st ? st : "-";
      status.className = "stat-value" + (st === 200 ? " ok" : (st ? " neg" : ""));
    }

    var when = el("diag-time");
    if (when) {
      var t = last && last.detail && last.detail.at;
      when.textContent = t ? t : "-";
    }

    box.innerHTML = "";
    diagEntries.slice().reverse().forEach(function (e) {
      var row = document.createElement("div");
      row.className = "log-row diag-" + e.level;
      var detail = "";
      if (e.detail) {
        try {
          detail = " " + (typeof e.detail === "string" ? e.detail : JSON.stringify(e.detail));
        } catch (err) {
          detail = " " + String(e.detail);
        }
      }
      row.innerHTML =
        '<span class="log-time">' + escapeHtml(e.ts) + "</span>" +
        "<span>" + escapeHtml(e.level.toUpperCase()) + "</span>" +
        "<span>" + escapeHtml(e.message) + escapeHtml(detail) + "</span>";
      box.appendChild(row);
    });
  }

  function apiBase() {
    var params = new URLSearchParams(window.location.search);
    var fromQuery = params.get("api");
    if (fromQuery) return fromQuery;
    if (window.API_BASE) return window.API_BASE;
    return "/dashboard";
  }

  function hktToday() {
    // The HKT calendar date, which is what the reader thinks of as "today".
    return inZone("Asia/Hong_Kong", new Date(), "date");
  }

  // How many hours HKT is ahead of ET on the given day. Computed from the
  // two time zones rather than hard-coded, because the offset changes when
  // the US moves in and out of daylight saving time.
  function hktMinusEtHours(year, month, day) {
    // A fixed instant, midday UTC, so the comparison is not affected by
    // the time of day.
    var noon = new Date(Date.UTC(year, month, day, 12));
    var etHour = Number(inZone("America/New_York", noon, "hour"));
    var hktHour = Number(inZone("Asia/Hong_Kong", noon, "hour"));
    var diff = hktHour - etHour;
    // The HKT date can be a day ahead of the ET date, which is not a plain
    // hour difference. Normalise both to "days since the ET midnight".
    var etDay = inZone("America/New_York", noon, "date");
    var hktDay = inZone("Asia/Hong_Kong", noon, "date");
    var dayShift = Math.round(
      (Date.parse(hktDay + "T00:00:00Z") - Date.parse(etDay + "T00:00:00Z")) / 86400000
    );
    return diff + dayShift * 24;
  }

  // The year, month (0-based) and day of a YYYY-MM-DD string.
  function isoParts(isoText) {
    var m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(isoText || ""));
    if (!m) return null;
    return { year: Number(m[1]), month: Number(m[2]) - 1, day: Number(m[3]) };
  }

  /* --- ET <-> HKT date mapping -------------------------------------------
   *
   * The dashboard is read in Hong Kong but the data is stored under ET
   * dates: DynamoDB's ``DATE#<day>`` partitions, the ``et_date`` field and
   * the Polymarket slugs (``nba-det-orl-2026-11-27``) are all ET.
   *
   * A game tips off in the evening ET, which is the small hours of the
   * next day HKT. The ET 27 Nov slate therefore plays out on 28 Nov HKT.
   * Selecting "28 Nov" on a calendar that only understands ET dates would
   * land on the ET 28 Nov partition and show a different (or empty) slate.
   *
   * So the calendar is driven by HKT dates and each HKT date is mapped to
   * the ET date whose slate is being played out during it.
   *
   * The mapping needs no offset arithmetic. An HKT day begins at 16:00
   * UTC the previous calendar day, and the ET date at that instant is
   * exactly the ET slate played out during that HKT day. Deriving it that
   * way keeps it correct across the US daylight-saving switch (ET is
   * UTC-5 in winter and UTC-4 in summer) with no special cases.
   */

  // The ET date whose games are played out during the given HKT date.
  function etDateForHkt(hktIso) {
    var p = isoParts(hktIso);
    if (!p) return hktIso;
    // Midnight HKT is 16:00 UTC the previous day.
    var hktMidnightUtc = Date.UTC(p.year, p.month, p.day, 0) - 8 * 3600000;
    return inZone("America/New_York", new Date(hktMidnightUtc), "date");
  }

  // The HKT date during which the given ET slate is played out.
  //
  // This is the inverse of etDateForHkt, but it cannot be a strict
  // inverse: an ET slate that starts in the evening ET ends in the early
  // hours of the *next* HKT day, so it belongs to the HKT day of its
  // tip-off, not to the HKT day of the ET date. Mapping the ET date's
  // start-of-evening gives the HKT day the games actually run on.
  function hktDateForEt(etIso) {
    var p = isoParts(etIso);
    if (!p) return etIso;
    // 18:00 ET is around the earliest NBA tip-off, and it sits in the
    // evening of the ET date. Take the HKT date at that moment.
    var offsetHours = hktMinusEtHours(p.year, p.month, p.day);
    var etEveningUtc =
      Date.UTC(p.year, p.month, p.day, 12) + (18 - 12 + offsetHours) * 3600000;
    return inZone("Asia/Hong_Kong", new Date(etEveningUtc), "date");
  }

  function inZone(timeZone, date, kind) {
    var parts = new Intl.DateTimeFormat("en-CA", {
      timeZone: timeZone,
      year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", hour12: false
    }).formatToParts(date);
    var map = {};
    parts.forEach(function (p) { map[p.type] = p.value; });
    if (kind === "date") {
      return map.year + "-" + map.month + "-" + map.day;
    }
    if (kind === "month") {
      return map.year + "-" + map.month;
    }
    if (kind === "hour") {
      // "24" means midnight in some locales; normalise it to "00".
      return map.hour === "24" ? "00" : map.hour;
    }
    return map.minute;
  }

  /* --- date helpers ----------------------------------------------------- */

  function pad(n) { return (n < 10 ? "0" : "") + n; }

  function parseIsoDate(text) {
    var m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(text || ""));
    if (!m) return null;
    return new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  }

  function isoDate(date) {
    return date.getFullYear() + "-" + pad(date.getMonth() + 1) + "-" + pad(date.getDate());
  }

  function shiftDays(isoText, delta) {
    var d = parseIsoDate(isoText);
    if (!d) return isoText;
    d.setDate(d.getDate() + delta);
    return isoDate(d);
  }

  /* --- formatting ------------------------------------------------------- */

  function fmtHkt(iso) {
    if (!iso) return "-";
    var d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso);
    var day = inZone("Asia/Hong_Kong", d, "date");
    var hour = inZone("Asia/Hong_Kong", d, "hour");
    var minute = inZone("Asia/Hong_Kong", d, "minute");
    return day + " " + hour + ":" + minute;
  }

  function fmtHktFromEpoch(seconds) {
    if (seconds === null || seconds === undefined || seconds === "") return "-";
    var n = Number(seconds);
    if (isNaN(n) || n === 0) return "-";
    return fmtHkt(new Date(n * 1000));
  }

  function fmtPrice(v) {
    if (v === null || v === undefined || v === "") return "-";
    var n = Number(v);
    if (isNaN(n)) return String(v);
    return n.toFixed(3);
  }

  // The live game state, e.g. "Q2 6:10". The API sends the label it
  // already built; the period and clock are used as a fallback so the
  // dashboard keeps working if only the raw values are present.
  function fmtGameClock(label, period, clock) {
    if (label) return String(label);
    var quarter = periodLabel(period);
    var parsed = parseClock(clock);
    if (quarter && parsed) return quarter + " " + parsed;
    if (quarter) return quarter;
    if (parsed) return parsed;
    return "-";
  }

  var QUARTER_LABELS = { 1: "Q1", 2: "Q2", 3: "Q3", 4: "Q4", 5: "OT", 6: "OT2" };

  function periodLabel(period) {
    if (period === null || period === undefined || period === "") return null;
    var n = Number(period);
    if (isNaN(n)) return null;
    return QUARTER_LABELS[n] || null;
  }

  function parseClock(clock) {
    if (clock === null || clock === undefined || clock === "") return null;
    var raw = String(clock).trim();
    if (!raw) return null;
    raw = raw.split(" ")[0].replace(/\./g, ":");
    var parts = raw.split(":");
    if (parts.length > 3) return null;
    var minutes = parseInt(parts[0], 10);
    var seconds = parts.length >= 2 ? parseInt(parts[1], 10) : 0;
    if (isNaN(minutes) || isNaN(seconds) || minutes < 0 || seconds < 0) return null;
    return minutes + ":" + (seconds < 10 ? "0" + seconds : seconds);
  }

  function fmtPnl(v) {
    if (v === null || v === undefined) return "-";
    var n = Number(v);
    if (isNaN(n)) return "-";
    return (n >= 0 ? "+" : "") + n.toFixed(3);
  }

  function signClass(v) {
    var n = Number(v);
    if (isNaN(n) || n === 0) return "";
    return n > 0 ? "pos" : "neg";
  }

  function pill(status) {
    var cls = String(status || "unknown").toLowerCase();
    if (["scheduled", "armed", "triggered", "traded", "simulated", "skipped", "filled"].indexOf(cls) === -1) {
      cls = "scheduled";
    }
    return '<span class="pill ' + cls + '">' + cls + "</span>";
  }

  function escapeHtml(value) {
    return String(value === null || value === undefined ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function el(id) { return document.getElementById(id); }

  /* --- rendering -------------------------------------------------------- */

  function renderSummary(summary) {
    summary = summary || {};
    el("s-games").textContent = summary.game_count != null ? summary.game_count : "-";
    el("s-armed").textContent = summary.armed_count != null ? summary.armed_count : "-";
    el("s-triggered").textContent = summary.triggered_count != null ? summary.triggered_count : "-";
    el("s-traded").textContent = summary.traded_count != null ? summary.traded_count : "-";
    el("s-trades").textContent = summary.trade_count != null ? summary.trade_count : "-";

    var wl = el("s-wl");
    if (wl) {
      var wins = summary.wins != null ? summary.wins : 0;
      var losses = summary.losses != null ? summary.losses : 0;
      wl.textContent = wins + " / " + losses;
    }

    var settled = el("s-settled");
    if (settled) {
      settled.textContent = fmtPnl(summary.settled_pnl);
      settled.className = "stat-value " + signClass(summary.settled_pnl);
    }

    var realised = el("s-realised");
    realised.textContent = fmtPnl(summary.realised_pnl);
    realised.className = "stat-value " + signClass(summary.realised_pnl);

    var mtm = el("s-mtm");
    mtm.textContent = fmtPnl(summary.mark_to_market);
    mtm.className = "stat-value " + signClass(summary.mark_to_market);

    var total = el("s-total");
    total.textContent = fmtPnl(summary.total_pnl);
    total.className = "stat-value " + signClass(summary.total_pnl);
  }

  /* --- listener health --------------------------------------------------- */

  var LISTENER_STATES = {
    running: { cls: "ok", label: "Running" },
    stale: { cls: "warn", label: "Stale" },
    stopped: { cls: "off", label: "Stopped" },
    unknown: { cls: "off", label: "Unknown" }
  };

  function setStat(id, value, note, cls) {
    var node = el(id);
    node.textContent = value;
    node.className = "stat-value" + (cls ? " " + cls : "");
    if (note !== undefined) {
      var noteNode = el(id + "-note");
      if (noteNode) noteNode.textContent = note;
    }
  }

  function fmtDuration(seconds) {
    if (seconds === null || seconds === undefined) return "";
    var n = Number(seconds);
    if (isNaN(n)) return "";
    if (n < 60) return n + "s ago";
    if (n < 3600) return Math.floor(n / 60) + "m ago";
    return Math.floor(n / 3600) + "h " + Math.floor((n % 3600) / 60) + "m ago";
  }

  function renderListener(listener) {
    listener = listener || {};
    var state = String(listener.state || "unknown").toLowerCase();
    var meta = LISTENER_STATES[state] || LISTENER_STATES.unknown;

    var note = "";
    if (listener.last_message) note = listener.last_message;
    setStat("l-state", meta.label, note, meta.cls);

    // Scale up / down. The recorded time is the actual transition; when
    // the listener never ran, the planned window time is shown instead.
    var up = listener.scale_up_at || listener.started_ts;
    setStat(
      "l-scale-up",
      up ? fmtHktFromEpoch(up) : "-",
      up
        ? (listener.scale_up_at ? "actual scale-up" : "listener started")
        : (listener.window_start_ts ? "planned window start" : "")
    );

    var down = listener.scale_down_at;
    setStat(
      "l-scale-down",
      down ? fmtHktFromEpoch(down) : "-",
      down ? "actual scale-down" : (listener.window_end_ts ? "planned window end" : "")
    );

    var hb = listener.last_heartbeat_ts;
    setStat(
      "l-heartbeat",
      hb ? fmtHktFromEpoch(hb) : "-",
      hb ? fmtDuration(listener.heartbeat_age_seconds) : "no heartbeat yet"
    );

    var windowText = "-";
    var windowNote = "";
    if (listener.window_start_ts && listener.window_end_ts) {
      windowText = fmtHktFromEpoch(listener.window_start_ts);
      windowNote = "to " + fmtHktFromEpoch(listener.window_end_ts);
    }
    setStat("l-window", windowText, windowNote);

    var armed = listener.armed_count;
    var tokens = listener.token_count;
    setStat(
      "l-armed",
      (armed === null || armed === undefined ? "-" : armed) + " / " +
        (tokens === null || tokens === undefined ? "-" : tokens),
      listener.pid ? "pid " + listener.pid : ""
    );

    // The listener's own log lines, newest last.
    var box = el("listener-log");
    box.innerHTML = "";
    var messages = listener.messages || [];
    if (!messages.length) {
      box.innerHTML = '<div class="empty">No listener messages recorded</div>';
      return;
    }
    messages.forEach(function (m) {
      var row = document.createElement("div");
      row.className = "log-row";
      row.innerHTML =
        '<span class="log-time">' + escapeHtml(fmtHktFromEpoch(m.ts)) + "</span>" +
        "<span>" + escapeHtml(m.message || "") + "</span>";
      box.appendChild(row);
    });
  }

  function matchupCell(g) {    var text = escapeHtml(g.matchup || "");
    var url = g.polymarket_url;
    if (!url) return text;
    return '<a href="' + escapeHtml(url) + '" target="_blank" rel="noopener noreferrer"' +
      ' title="Open on Polymarket">' + text + " &#8599;</a>";
  }

  function renderGames(games, appendGroupLabel) {
    var tbody = document.querySelector("#games-table tbody");
    if (!appendGroupLabel) tbody.innerHTML = "";
    if (!games || !games.length) {
      if (!appendGroupLabel) {
        tbody.innerHTML = '<tr><td colspan="14" class="empty">No games for this date</td></tr>';
      }
      return;
    }
    games.forEach(function (g) {
      var prices = g.pre_game_prices || {};
      var pre = Object.keys(prices).map(function (team) {
        var p = prices[team];
        return escapeHtml(team) + " " + fmtPrice(p.mid);
      }).join(" &middot; ");

      // Two lowest-price columns, because they answer different questions:
      //
      //   "Lowest (1H)"   - the lowest bid seen while the halftime cutoff
      //                    still permitted a trade. This is the dip that
      //                    was actually tradeable.
      //   "Lowest (game)" - the lowest bid at any point in the game. A
      //                    price that only bottoms out in the second half
      //                    shows up here and not in the column above.
      var lowest1h = g.lowest_bid_first_half;
      var lowestGame = g.lowest_bid;

      var tr = document.createElement("tr");
      tr.innerHTML =
        "<td>" + fmtHkt(g.start_time) + "</td>" +
        "<td>" + matchupCell(g) + "</td>" +
        '<td class="muted">' + escapeHtml(g.away_record || "") + " / " + escapeHtml(g.home_record || "") + "</td>" +
        "<td>" + (pre || "-") + "</td>" +
        "<td>" + fmtHktFromEpoch(g.pre_game_snapshot_ts) + "</td>" +
        "<td>" + escapeHtml(g.monitored_team || "-") + "</td>" +
        '<td class="num">' + fmtPrice(lowest1h) + fmtDrop(lowest1h, g.pre_game_mid) + "</td>" +
        "<td>" + escapeHtml(fmtGameClock(g.lowest_bid_first_half_game_clock, g.lowest_bid_first_half_period, g.lowest_bid_first_half_clock)) +
          ' <span class="muted">' + escapeHtml(fmtHktFromEpoch(g.lowest_bid_first_half_ts)) + "</span></td>" +
        '<td class="num">' + fmtPrice(lowestGame) + fmtDrop(lowestGame, g.pre_game_mid) + "</td>" +
        "<td>" + escapeHtml(fmtGameClock(g.lowest_bid_game_clock, g.lowest_bid_period, g.lowest_bid_clock)) +
          ' <span class="muted">' + escapeHtml(fmtHktFromEpoch(g.lowest_bid_ts)) + "</span></td>" +
        '<td class="num">' + fmtPrice(g.trigger_threshold) + "</td>" +
        '<td class="num">' + fmtPrice(g.trigger_price) + "</td>" +
        "<td>" + fmtGameResult(g.result) + "</td>" +
        "<td>" + pill(g.status) + "</td>";
      tbody.appendChild(tr);
    });
  }

  // The game's final result: the score, the winner, and whether the team
  // the bot was watching won. It is shown for every game, not just traded
  // ones, so the whole slate reads as a set of finished games.
  function fmtGameResult(result) {
    if (!result) return '<span class="muted">-</span>';
    var html = '<span class="muted">' + escapeHtml(result.final_score || "") + "</span>";
    if (result.winner_abbr) {
      html += " " + escapeHtml(String(result.winner_abbr).toUpperCase()) + " won";
    }
    if (result.monitored_won === true) {
      html += ' <span class="pos">monitored won</span>';
    } else if (result.monitored_won === false) {
      html += ' <span class="neg">monitored lost</span>';
    }
    return html;
  }

  // The analysis figures below are computed over the games that survived
  // the filters, so every number updates when a filter changes.
  function pct(part, total) {
    if (!total) return "-";
    return (part / total * 100).toFixed(1) + "%";
  }

  function isTriggeredGame(g) {
    var status = String(g.status || "");
    return status === "triggered" || status === "traded" ||
      g.triggered_at !== null && g.triggered_at !== undefined ||
      g.trigger_price !== null && g.trigger_price !== undefined;
  }

  // Which side ("away" / "home") the bot monitored for a game.
  function monitoredRole(g) {
    var team = String(g.monitored_team || "").trim().toLowerCase();
    if (!team) return null;
    var prices = g.pre_game_prices || {};
    var snapshot = prices[g.monitored_team];
    if (snapshot && (snapshot.role === "away" || snapshot.role === "home")) {
      return snapshot.role;
    }
    var pairs = [
      ["away", g.away_team, g.away_abbr],
      ["home", g.home_team, g.home_abbr]
    ];
    for (var i = 0; i < pairs.length; i++) {
      var role = pairs[i][0];
      var name = String(pairs[i][1] || "").trim().toLowerCase();
      var abbr = String(pairs[i][2] || "").trim().toLowerCase();
      if (team === name || (abbr && team === abbr)) return role;
    }
    return null;
  }

  // Opponent's pre-game mid, from the snapshot or by deriving 1 - mid.
  function opponentPreGameMid(g) {
    var prices = g.pre_game_prices || {};
    var mon = String(g.monitored_team || "").toLowerCase();
    for (var team in prices) {
      if (!Object.prototype.hasOwnProperty.call(prices, team)) continue;
      if (mon && team.toLowerCase() === mon) continue;
      var raw = prices[team] && prices[team].mid;
      if (hasNumber(raw)) return Number(raw);
    }
    if (hasNumber(g.pre_game_mid)) return 1 - Number(g.pre_game_mid);
    return null;
  }

  // Hypothetical P&L if the monitored team had been bought at its
  // pre-game mid and held to resolution: $1 per winning share, $0 for a
  // loss. Sized by the bot's SHARE_COUNT from the API config.
  function preGamePnlPerShare(g) {
    if (!g.result || typeof g.result.monitored_won !== "boolean") return null;
    if (!hasNumber(g.pre_game_mid)) return null;
    var mid = Number(g.pre_game_mid);
    return g.result.monitored_won ? (1 - mid) : -mid;
  }

  // Summarise a subset of games: count, win rate and hypothetical P&L on
  // finished games with a pre-game mid.
  function analyseGroup(subset, shareCount) {
    var wins = 0, pnlPerShare = 0, priced = 0;
    subset.forEach(function (g) {
      var pnl = preGamePnlPerShare(g);
      if (pnl === null) return;
      priced += 1;
      pnlPerShare += pnl;
      if (g.result.monitored_won) wins += 1;
    });
    return {
      games: subset.length,
      priced: priced,
      wins: wins,
      winPct: pct(wins, priced),
      pnl: priced ? pnlPerShare * shareCount : null,
      pnlPerShare: priced ? pnlPerShare / priced : null
    };
  }

  function pnlCell(value) {
    return value === null
      ? '<td class="num">-</td>'
      : '<td class="num ' + signClass(value) + '">' + fmtPnl(value) + "</td>";
  }

  function renderAnalysisTable(selector, rows) {
    var tbody = document.querySelector(selector + " tbody");
    tbody.innerHTML = "";
    rows.forEach(function (row) {
      var tr = document.createElement("tr");
      tr.innerHTML = row;
      tbody.appendChild(tr);
    });
  }

  function fmtBand(low, high) {
    return low.toFixed(2) + "-" + high.toFixed(2);
  }

  function renderAnalysis(games) {
    var finished = games.filter(function (g) {
      return g.result && typeof g.result.monitored_won === "boolean";
    });
    var monWins = finished.filter(function (g) { return g.result.monitored_won === true; });
    var triggered = games.filter(isTriggeredGame);
    var triggeredFinished = triggered.filter(function (g) {
      return g.result && typeof g.result.monitored_won === "boolean";
    });
    var triggeredWins = triggeredFinished.filter(function (g) {
      return g.result.monitored_won === true;
    });

    // "Lowest game Q": the monitored team's lowest bid during the game fell
    // to a quarter (<= 25%) of its pre-game mid, i.e. a >= 75% drop.
    var quarterGames = finished.filter(function (g) {
      var low = Number(g.lowest_bid);
      var mid = Number(g.pre_game_mid);
      return hasNumber(g.lowest_bid) && hasNumber(g.pre_game_mid) && mid > 0 && low <= mid * 0.25;
    });

    var shareCount = Number(state.lastPayload && state.lastPayload.config &&
      state.lastPayload.config.share_count) || 1;
    var overall = analyseGroup(finished, shareCount);
    var prePnl = overall.pnl;
    var preBuyCount = overall.priced;

    setStat("a-mon-win-pct", pct(monWins.length, finished.length),
      monWins.length + " / " + finished.length + " finished games",
      monWins.length && monWins.length === finished.length ? "ok" : "");
    setStat("a-trig-pct", pct(triggered.length, games.length),
      triggered.length + " / " + games.length + " games");
    setStat("a-trig-win-pct", pct(triggeredWins.length, triggered.length),
      triggeredWins.length + " / " + triggered.length + " triggered games" +
      " (" + pct(triggeredWins.length, games.length) + " of all games)");
    setStat("a-low-q-pct", pct(quarterGames.length, finished.length),
      quarterGames.length + " / " + finished.length +
      " finished games (lowest <= 25% of pre-game mid)");
    var prePnlNode = el("a-mon-pre-pnl");
    prePnlNode.textContent = prePnl !== null ? fmtPnl(prePnl) : "-";
    prePnlNode.className = "stat-value" + (prePnl !== null ? " " + signClass(prePnl) : "");
    var preNote = el("a-mon-pre-pnl-note");
    if (preNote) {
      preNote.textContent = preBuyCount
        ? shareCount + " shares @ pre-game mid, " + overall.wins + " W / " +
          (preBuyCount - overall.wins) + " L, " +
          (overall.pnlPerShare !== null ? fmtPnl(overall.pnlPerShare) + "/share" : "-")
        : "no finished games with a pre-game price";
    }

    // Monitored side: games, monitor rate, win % and win P&L.
    var roles = { home: [], away: [] };
    var roleKnown = 0;
    games.forEach(function (g) {
      var role = monitoredRole(g);
      if (!role) return;
      roleKnown += 1;
      roles[role].push(g);
    });
    var sideRows = ["Home", "Away"].map(function (label) {
      var subset = roles[label.toLowerCase()];
      var stats = analyseGroup(subset, shareCount);
      return "<td>" + label + "</td>" +
        '<td class="num">' + subset.length + "</td>" +
        '<td class="num">' + pct(subset.length, roleKnown) + "</td>" +
        '<td class="num">' + stats.winPct + "</td>" +
        pnlCell(stats.pnl);
    });
    renderAnalysisTable("#analysis-table", sideRows);

    // Pre-game size diff in 0.05 bands, e.g. 0.345 vs 0.655 -> 0.310 -> 0.30-0.35.
    var diffBands = [];
    for (var d = 0; d < 20; d++) {
      diffBands.push({ low: d * 0.05, high: (d + 1) * 0.05, games: [] });
    }
    var diffUnknown = [];
    finished.forEach(function (g) {
      var mid = Number(g.pre_game_mid);
      var opp = opponentPreGameMid(g);
      if (!hasNumber(g.pre_game_mid) || opp === null) {
        diffUnknown.push(g);
        return;
      }
      var diff = Math.abs(mid - opp);
      var idx = Math.floor(diff / 0.05 + 1e-9);
      if (idx >= diffBands.length) idx = diffBands.length - 1;
      diffBands[idx].games.push(g);
    });
    var diffRows = diffBands.map(function (band) {
      var stats = analyseGroup(band.games, shareCount);
      return "<td>" + fmtBand(band.low, band.high) + "</td>" +
        '<td class="num">' + band.games.length + "</td>" +
        '<td class="num">' + stats.winPct + "</td>" +
        pnlCell(stats.pnl);
    });
    if (diffUnknown.length) {
      var u = analyseGroup(diffUnknown, shareCount);
      diffRows.push("<td>unknown</td>" +
        '<td class="num">' + diffUnknown.length + "</td>" +
        '<td class="num">' + u.winPct + "</td>" +
        pnlCell(u.pnl));
    }
    renderAnalysisTable("#analysis-diff-table", diffRows);

    // Lowest (1H) % drop in 10% bands: 0 to -10%, -10% to -20%, ...
    var dropBands = [];
    for (var b = 0; b < 10; b++) {
      dropBands.push({ low: b * 10, high: (b + 1) * 10, games: [] });
    }
    var dropUnknown = [];
    var dropRose = [];
    finished.forEach(function (g) {
      var low = Number(g.lowest_bid_first_half);
      var mid = Number(g.pre_game_mid);
      if (!hasNumber(g.lowest_bid_first_half) || !hasNumber(g.pre_game_mid) || mid <= 0) {
        dropUnknown.push(g);
        return;
      }
      var dropPct = (1 - low / mid) * 100;
      if (dropPct < 0) {
        dropRose.push(g);
        return;
      }
      var idx = Math.floor(dropPct / 10 + 1e-9);
      if (idx >= dropBands.length) idx = dropBands.length - 1;
      dropBands[idx].games.push(g);
    });
    var dropRows = dropBands.map(function (band) {
      var stats = analyseGroup(band.games, shareCount);
      var label = band.low === 0
        ? "0% to -" + band.high + "%"
        : "-" + band.low + "% to -" + band.high + "%";
      return "<td>" + label + "</td>" +
        '<td class="num">' + band.games.length + "</td>" +
        '<td class="num">' + stats.winPct + "</td>" +
        pnlCell(stats.pnl);
    });
    if (dropRose.length) {
      var dr = analyseGroup(dropRose, shareCount);
      dropRows.push("<td>rose (&gt; 0%)</td>" +
        '<td class="num">' + dropRose.length + "</td>" +
        '<td class="num">' + dr.winPct + "</td>" +
        pnlCell(dr.pnl));
    }
    if (dropUnknown.length) {
      var du = analyseGroup(dropUnknown, shareCount);
      dropRows.push("<td>unknown</td>" +
        '<td class="num">' + dropUnknown.length + "</td>" +
        '<td class="num">' + du.winPct + "</td>" +
        pnlCell(du.pnl));
    }
    renderAnalysisTable("#analysis-drop-table", dropRows);
  }

  /* --- game filters -----------------------------------------------------
   *
   * One dropdown per field, each with a fixed set of options, so a filter is
   * a single choice rather than a free-text query:
   *
   *   Date       - the slate (ET date) the game belongs to
   *   Status     - the game's status string (armed, triggered, traded, ...)
   *   Threshold  - the trigger threshold, bucketed into price ranges
   *   Lowest     - the lowest bid seen, bucketed into price ranges
   *   Result     - the game result, once the game is over
   *
   * "all" is the no-constraint value. The options are rebuilt from the
   * loaded data on every render, so a dropdown only ever offers values that
   * exist.
   */
  var ALL = "all";

  function hasNumber(v) { return v !== null && v !== undefined && v !== "" && !isNaN(Number(v)); }

  // Price buckets, 0.1 wide, as [low, high) with the top bucket closed.
  // A value is named by its bucket's lower bound: "0.4-0.5".
  function priceBucket(value) {
    if (!hasNumber(value)) return null;
    var v = Number(value);
    if (v < 0 || v > 1) return null;
    var low = Math.floor(v * 10) / 10;
    if (low >= 1) low = 0.9;
    return bucketKey(low);
  }

  function bucketKey(low) {
    return Number(low).toFixed(1) + "-" + Number(low + 0.1).toFixed(1);
  }

  function bucketRange(key) {
    var m = /^([\d.]+)-([\d.]+)$/.exec(String(key));
    if (!m) return null;
    return { low: Number(m[1]), high: Number(m[2]) };
  }

  // The bucket a value falls in, for matching against a selected range.
  function inBucket(value, key) {
    var range = bucketRange(key);
    if (!range || !hasNumber(value)) return false;
    var v = Number(value);
    return v >= range.low && (v < range.high || (range.high >= 1 && v <= 1));
  }

  function resultKey(g) {
    if (!g.result) return null;
    if (g.result.monitored_won === true) return "monitored win";
    if (g.result.monitored_won === false) return "monitored loss";
    return "final";
  }

  function matchesFilters(g, day) {
    var f = state.filters;
    // A date range: each end is optional, and ISO dates compare as text.
    var key = String(day || "");
    if (f.dateFrom !== ALL && key < f.dateFrom) return false;
    if (f.dateTo !== ALL && key > f.dateTo) return false;
    if (f.status !== ALL && String(g.status || "") !== f.status) return false;
    if (f.threshold !== ALL && !inBucket(g.trigger_threshold, f.threshold)) return false;
    if (f.lowest !== ALL && !inBucket(g.lowest_bid, f.lowest)) return false;
    if (f.result !== ALL && resultKey(g) !== f.result) return false;
    return true;
  }

  // The drop from the pre-game mid, as a percentage. It is what makes the
  // absolute price meaningful: the trigger fires at a 50% drop, so
  // "0.270 (-65.6%)" says far more than "0.270" on its own.
  function fmtDrop(lowest, preGameMid) {
    if (lowest === null || lowest === undefined) return "";
    if (!preGameMid) return "";
    var pct = (1 - Number(lowest) / Number(preGameMid)) * 100;
    return ' <span class="muted">(' + (pct >= 0 ? "-" : "+") + Math.abs(pct).toFixed(1) + "%)</span>";
  }

  function renderTrades(trades, appendGroupLabel) {
    var tbody = document.querySelector("#trades-table tbody");
    if (!appendGroupLabel) tbody.innerHTML = "";
    if (!trades || !trades.length) {
      if (!appendGroupLabel) {
        tbody.innerHTML = '<tr><td colspan="11" class="empty">No trades yet</td></tr>';
      }
      return;
    }
    trades.forEach(function (t) {
      var tr = document.createElement("tr");
      tr.innerHTML =
        "<td>" + fmtHktFromEpoch(t.ts) + "</td>" +
        "<td>" + escapeHtml(fmtGameClock(t.trigger_game_clock, t.trigger_period, t.trigger_clock)) + "</td>" +
        "<td>" + escapeHtml(t.matchup || t.slug) + "</td>" +
        "<td>" + escapeHtml(t.team || "-") + "</td>" +
        '<td class="num">' + fmtPrice(t.buy_price) + "</td>" +
        '<td class="num">' + fmtPrice(t.sell_price) + "</td>" +
        '<td class="num">' + escapeHtml(t.filled_size || t.size || "-") + "</td>" +
        '<td class="num">' + fmtPrice(t.implied_edge) + "</td>" +
        '<td class="num ' + signClass(t.pnl) + '">' + fmtPnl(t.pnl) + "</td>" +
        "<td>" + fmtResult(t) + "</td>" +
        "<td>" + pill(t.status) + "</td>";
      tbody.appendChild(tr);
    });
  }

  // The outcome of a trade once its game is over: whether it won or lost
  // and what it made.
  //
  // "P&L" above is the *implied* profit of the recovery sell - what the
  // trade would have made if that order had filled at its resting price.
  // The result column is the real thing: the game result decides the
  // payout, so it is the number that says whether the trade worked.
  //
  // A trade whose game has not finished yet shows "pending" rather than a
  // number, because there is nothing to settle.
  function fmtResult(t) {
    if (!t || !t.settled) {
      return '<span class="muted">pending</span>';
    }

    var outcome = String(t.outcome || "").toLowerCase();
    var pnl = t.settled_pnl;
    var label = outcome === "win" ? "WIN" : (outcome === "loss" ? "LOSS" : outcome);

    var html = '<span class="pill ' + (outcome === "win" ? "traded" : "skipped") + '">' +
      escapeHtml(label) + "</span>";

    if (pnl !== null && pnl !== undefined) {
      html += ' <span class="' + signClass(pnl) + '">' + fmtPnl(pnl) + "</span>";
    }
    if (t.final_score) {
      html += ' <span class="muted">' + escapeHtml(t.final_score) + "</span>";
    }
    return html;
  }

  /* --- the multi-day table ----------------------------------------------
   *
   * The games table can hold several slates at once. Each loaded day is
   * rendered as its own group (a label row, then its games), and the
   * filter is applied per group so an empty day disappears entirely
   * instead of leaving a label with nothing under it.
   */

  function flatten(gamesByDay) {
    var out = [];
    gamesByDay.forEach(function (day) {
      (day.games || []).forEach(function (g) { out.push(g); });
    });
    return out;
  }

  function renderAll() {
    var tbody = document.querySelector("#games-table tbody");
    tbody.innerHTML = "";

    var shownGames = [];
    state.days.forEach(function (day) {
      var games = (day.games || []).filter(function (g) { return matchesFilters(g, day.date); });
      if (!games.length) return;
      games.forEach(function (g) { shownGames.push(g); });
      renderGames(games, true);
      // The day label is inserted before the games of that day.
      var label = document.createElement("tr");
      label.className = "date-group-row";
      label.innerHTML = '<td colspan="14">' + escapeHtml(day.date || "") + "</td>";
      tbody.insertBefore(label, tbody.children[tbody.children.length - games.length]);
    });

    if (!shownGames.length) {
      tbody.innerHTML = '<tr><td colspan="14" class="empty">No games for this filter</td></tr>';
    }

    // The summary describes what is on screen, not what the last request
    // happened to return for one day: with several days loaded (and a
    // filter applied) the two are different numbers.
    renderSummaryForGames(shownGames);
    renderAnalysis(shownGames);
    renderFilterOptions();
    renderTrades(flattenTrades(), true);
  }

  // The same figures the API's summary carries, but over the games that
  // are actually displayed.
  function renderSummaryForGames(games) {
    var counts = { armed: 0, triggered: 0, traded: 0, trades: 0, wins: 0, losses: 0 };
    var realised = 0, settled = 0, mark = 0;

    games.forEach(function (g) {
      var status = String(g.status || "");
      if (status === "armed") counts.armed += 1;
      else if (status === "triggered") counts.triggered += 1;
      else if (status === "traded") counts.traded += 1;

      var trades = g.trades || [];
      counts.trades += trades.length;
      trades.forEach(function (t) {
        if (String(t.outcome || "") === "win") counts.wins += 1;
        else if (String(t.outcome || "") === "loss") counts.losses += 1;
      });

      realised += Number(g.realised_pnl) || 0;
      settled += Number(g.settled_pnl) || 0;
      mark += Number(g.mark_to_market) || 0;
    });

    renderSummary({
      game_count: games.length,
      armed_count: counts.armed,
      triggered_count: counts.triggered,
      traded_count: counts.traded,
      trade_count: counts.trades,
      wins: counts.wins,
      losses: counts.losses,
      settled_pnl: settled,
      realised_pnl: realised,
      mark_to_market: mark,
      total_pnl: settled + realised + mark
    });
  }

  // Rebuild each dropdown from the loaded data. The current selection is
  // kept when it still exists, so a filter never silently resets - but a
  // value that is no longer present (a day scrolled away) falls back to
  // "all" rather than hiding every row.
  //
  // A select is never rebuilt while it has focus: rewriting its options
  // closes the open dropdown, which loses the reader's click half-way
  // through picking a value. The auto-refresh therefore leaves the
  // dropdown being used alone, and it is rebuilt on the next render after
  // it loses focus.
  function renderFilterOptions() {
    var games = flatten(state.days);

    var dates = [];
    state.days.forEach(function (d) { if (d.date) dates.push(d.date); });
    dates.sort().reverse();
    var statuses = unique(games.map(function (g) { return String(g.status || ""); }));
    var thresholds = unique(games.map(function (g) { return priceBucket(g.trigger_threshold); }));
    var lowests = unique(games.map(function (g) { return priceBucket(g.lowest_bid); }));
    var results = unique(games.map(resultKey));

    // The two ends of the date range offer the same dates; "All" means the
    // range is open at that end.
    var dateOptions = dates.map(function (d) { return { value: d, label: d }; });
    fillSelect("filter-date-from", dateOptions, state.filters.dateFrom);
    fillSelect("filter-date-to", dateOptions, state.filters.dateTo);
    fillSelect("filter-status", statuses.map(function (s) { return { value: s, label: s || "-" }; }), state.filters.status);
    fillSelect("filter-threshold", thresholds.map(function (b) { return { value: b, label: b }; }), state.filters.threshold);
    fillSelect("filter-lowest", lowests.map(function (b) { return { value: b, label: b }; }), state.filters.lowest);
    fillSelect("filter-result", results.map(function (r) { return { value: r, label: r }; }), state.filters.result);

    // How much of what is loaded survives the filters, so a narrow filter
    // is visible before the table is read.
    var shown = 0;
    state.days.forEach(function (day) {
      (day.games || []).forEach(function (g) {
        if (matchesFilters(g, day.date)) shown += 1;
      });
    });
    var count = el("filter-count");
    if (count) count.textContent = shown + " of " + games.length + " games";
  }

  function unique(values) {
    var seen = {};
    var out = [];
    values.forEach(function (v) {
      if (v === null || v === undefined || v === "") return;
      if (seen[v]) return;
      seen[v] = true;
      out.push(v);
    });
    // Price ranges sort numerically; everything else sorts as text.
    out.sort(function (a, b) {
      var ra = bucketRange(a), rb = bucketRange(b);
      if (ra && rb) return ra.low - rb.low;
      return String(a).localeCompare(String(b));
    });
    return out;
  }

  function fillSelect(id, options, selected) {
    var select = el(id);
    if (!select) return;
    // Never rewrite the options of the dropdown the reader is using.
    if (document.activeElement === select) return;
    var html = '<option value="' + ALL + '">All</option>';
    var stillExists = selected === ALL;
    options.forEach(function (o) {
      if (o.value === selected) stillExists = true;
      html += '<option value="' + escapeHtml(o.value) + '"' +
        (o.value === selected ? " selected" : "") + ">" +
        escapeHtml(o.label) + "</option>";
    });
    select.innerHTML = html;
    if (!stillExists) select.value = ALL;
  }

  function flattenTrades() {
    var out = [];
    state.days.forEach(function (day) {
      (day.trades || []).forEach(function (t) { out.push(t); });
    });
    return out;
  }

  function renderLogs(logs) {
    var box = el("log");
    box.innerHTML = "";
    if (!logs || !logs.length) {
      box.innerHTML = '<div class="empty">No activity</div>';
      return;
    }
    logs.slice().reverse().forEach(function (l) {
      var row = document.createElement("div");
      row.className = "log-row";
      var time = l.ts ? fmtHktFromEpoch(l.ts) : "-";
      row.innerHTML =
        '<span class="log-time">' + escapeHtml(time) + "</span>" +
        '<span class="log-slug">' + escapeHtml(l.slug || "") + "</span>" +
        "<span>" + escapeHtml(l.message || "") + "</span>";
      box.appendChild(row);
    });
  }

  function dayFromPayload(data) {
    return { date: data.date, games: data.games || [], trades: data.trades || [] };
  }

  /* --- scroll loading ----------------------------------------------------
   *
   * Scrolling the games table loads older slates. The next request asks for
   * the days immediately before the oldest one loaded, so the table grows
   * backwards in time without gaps, and it stops at MAX_LOADED_DAYS (the
   * API's own cap).
   */

  function oldestLoadedDate() {
    return state.days.length ? state.days[state.days.length - 1].date : null;
  }

  // Insert a batch of days into the table, newest first, replacing days
  // that are already there. Days loaded by scrolling that the batch does
  // not cover are left untouched.
  function mergeDays(batch) {
    var byDate = {};
    state.days.forEach(function (d) { if (d.date) byDate[d.date] = d; });
    batch.forEach(function (d) { if (d.date) byDate[d.date] = d; });
    state.days = Object.keys(byDate)
      .sort(function (a, b) { return a < b ? 1 : (a > b ? -1 : 0); })
      .map(function (key) { return byDate[key]; });
  }

  var loadAllRunning = false;
  var loadAllHistoryActive = false;

  function setSentinel(message, hidden) {
    var sentinel = el("games-sentinel");
    if (!sentinel) return;
    sentinel.hidden = hidden;
    sentinel.textContent = message;
  }

  // Load all available history in small, Lambda-friendly batches. Each
  // batch asks for DAYS_PER_BATCH days (the same size as scroll loading)
  // until no older games are found, MAX_LOADED_DAYS is hit, or a request
  // fails. During the walk, loadAllRunning stays true so the scroll
  // observer cannot start a competing batch.
  function loadAllHistory() {
    var step = function () {
      if (state.exhausted) return Promise.resolve();
      return loadOlderBatches(DAYS_PER_BATCH).then(function () {
        if (state.exhausted) return;
        return step();
      });
    };
    return step();
  }

  function loadOlderBatches(days) {
    if (state.loading || state.exhausted || loadAllRunning) return Promise.resolve();
    var oldest = oldestLoadedDate();
    if (!oldest) return Promise.resolve();

    var isLoadAll = loadAllHistoryActive;
    loadAllRunning = true;
    var anchor = shiftDays(oldest, -1);
    var url = apiBase() + "?date=" + encodeURIComponent(anchor) + "&days=" + days;
    var failed = false;
    state.loading = true;
    setSentinel("Loading older games...", false);

    diag("info", "GET older " + url, { url: url, at: new Date().toLocaleTimeString() });
    return fetch(url)
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (data) {
        var batch = [dayFromPayload(data)].concat(
          (data.extra_days || []).map(function (extra) {
            return { date: extra.date, games: extra.games || [], trades: extra.trades || [] };
          })
        );
        // Guard against appending the same day twice (the sentinel can fire
        // more than once while a request is in flight).
        var known = {};
        state.days.forEach(function (d) { known[d.date] = true; });
        var added = 0;
        batch.forEach(function (d) {
          if (d.date && !known[d.date]) {
            known[d.date] = true;
            added += 1;
          }
        });
        mergeDays(batch);
        if (state.days.length >= MAX_LOADED_DAYS) state.exhausted = true;
        // An empty batch is not necessarily the end: a day with no NBA games
        // is normal, so the scroll keeps walking back a few more batches
        // before it gives up.
        if (added && batch.some(function (d) { return (d.games || []).length; })) {
          state.emptyBatches = 0;
        } else {
          state.emptyBatches = (state.emptyBatches || 0) + 1;
          if (state.emptyBatches >= 10) state.exhausted = true;
        }
        renderAll();
      })
      .catch(function (err) {
        failed = true;
        diag("error", "older games failed: " + (err && err.message ? err.message : err), {
          url: url,
          at: new Date().toLocaleTimeString()
        });
        state.exhausted = true; // stop trying further batches on a failed request
      })
      .then(function () {
        state.loading = false;
        // Only a scroll-triggered batch releases loadAllRunning; a
        // load-all walk keeps it held until every batch is finished.
        if (!isLoadAll) loadAllRunning = false;
        // Keep the sentinel in layout when there is more to load: a hidden
        // sentinel can never intersect, so hiding it would stop scroll loading.
        setSentinel(state.exhausted ? "No older games" : "", state.exhausted);
        if (failed) return;
        if (!state.exhausted) return loadOlderBatches(days);
      });
  }

  function loadOlder() {
    return loadOlderBatches(DAYS_PER_BATCH);
  }

  function setupScrollLoading() {
    var sentinel = el("games-sentinel");
    var wrap = el("games-table-wrap");
    if (!sentinel || !wrap || typeof IntersectionObserver === "undefined") return;
    // The sentinel sits at the bottom of the scroll area, so it intersects
    // exactly when the reader has scrolled to the end of what is loaded.
    var observer = new IntersectionObserver(
      function (entries) {
        entries.forEach(function (entry) {
          if (entry.isIntersecting && !loadAllRunning) loadOlder();
        });
      },
      { root: wrap, rootMargin: "200px" }
    );
    observer.observe(sentinel);
  }

  function setStatus(ok, message) {
    var dot = el("status-dot");
    dot.className = "dot " + (ok ? "ok" : "err");
    el("footer-note").textContent = message;
  }

  function refresh(opts) {
    opts = opts || {};
    // Dates are stored under the ET slate, and the filters list those
    // dates, so the range reads as ET dates.
    var hktDate = hktToday();
    var date = etDateForHkt(hktDate);
    // One request per batch: the selected day plus the days before it, so
    // the first paint already fills the table and the scroll only has to
    // ask for more.
    var url = apiBase() + "?date=" + encodeURIComponent(date) + "&days=" + INITIAL_DAYS;
    if (el("live-toggle").checked) url += "&live=1";

    var startedAt = new Date().toLocaleTimeString();
    diag("info", "GET " + url, { url: url, at: startedAt });

    fetch(url)
      .then(function (r) {
        diag("info", "response " + r.status + " " + (r.statusText || ""), {
          url: url,
          status: r.status,
          at: new Date().toLocaleTimeString()
        });
        // The headers show who actually answered: x-amzn-RequestId is set
        // by API Gateway, x-cache by CloudFront. A CloudFront-generated
        // error has neither.
        var hdr = {};
        try {
          r.headers.forEach(function (value, key) { hdr[key] = value; });
        } catch (e) {
          hdr = { error: "could not read headers: " + e.message };
        }
        diag("info", "headers: " + JSON.stringify(hdr), {
          url: url,
          status: r.status,
          at: new Date().toLocaleTimeString()
        });
        // Read the body as text first, so a non-JSON error page (an
        // API Gateway or CloudFront error page) is still visible.
        return r.text().then(function (text) {
          diag("info", "body received, " + text.length + " bytes", {
            url: url,
            status: r.status,
            at: new Date().toLocaleTimeString()
          });
          var body = {};
          try {
            body = text ? JSON.parse(text) : {};
          } catch (e) {
            diag("error", "response body is not valid JSON: " + e.message, {
              url: url,
              status: r.status,
              at: new Date().toLocaleTimeString(),
              body: text.slice(0, 500)
            });
          }
          return { ok: r.ok, status: r.status, body: body, text: text };
        });
      })
      .then(function (res) {
        if (!res.ok) {
          // The API puts the reason in the body. Showing it turns a
          // bare "HTTP 500" into something actionable.
          var detail = res.body && res.body.error ? res.body.error : "HTTP " + res.status;
          diag("error", "API returned " + res.status + ": " + detail, {
            url: url,
            status: res.status,
            at: new Date().toLocaleTimeString(),
            body: res.text.slice(0, 500)
          });
          throw new Error(detail);
        }
        diag("info", "payload keys: " + Object.keys(res.body || {}).join(", "), {
          url: url,
          status: res.status,
          at: new Date().toLocaleTimeString()
        });
        return res.body;
      })
      .then(function (data) {
        diag("info", "rendering dashboard", { url: url, status: 200, at: new Date().toLocaleTimeString() });
        state.lastPayload = data;
        // A fresh load of the selected day first, then the older days the
        // API returned in the same request.
        var batch = [dayFromPayload(data)].concat(
          (data.extra_days || []).map(function (extra) {
            return { date: extra.date, games: extra.games || [], trades: extra.trades || [] };
          })
        );
        if (opts.reset) {
          state.days = batch;
          state.exhausted = false;
          state.emptyBatches = 0;
        } else {
          // A periodic refresh only updates the days it fetched. Older
          // days loaded by scrolling are kept, otherwise the table would
          // collapse back to one batch every 20 seconds.
          mergeDays(batch);
        }
        state.exhausted = state.exhausted || state.days.length >= MAX_LOADED_DAYS;

        renderSummary(data.summary);
        renderListener(data.listener);
        renderAll();
        renderLogs(data.logs);
        // After a fresh load the sentinel is back in play, unless the
        // loaded batch already reached the cap.
        var sentinel = el("games-sentinel");
        if (sentinel && !loadAllRunning) {
          sentinel.hidden = state.exhausted;
          sentinel.textContent = state.exhausted ? "No older games" : "";
        }
        var cfg = data.config || {};
        // The newest ET slate loaded, and the HKT day it plays out on.
        setStatus(true,
          "Updated " + new Date().toLocaleTimeString() +
          " | newest slate ET " + data.date +
          " (HKT " + hktDateForEt(data.date) + ")" +
          " | drop ratio " + cfg.price_drop_ratio +
          " | " + (cfg.dry_run ? "DRY RUN" : "LIVE"));
        diag("info", "rendered ok", { url: url, status: 200, at: new Date().toLocaleTimeString() });
      })
      .catch(function (err) {
        var message = err && err.message ? err.message : String(err);
        diag("error", "load failed: " + message, {
          url: url,
          at: new Date().toLocaleTimeString(),
          stack: err && err.stack ? String(err.stack).split("\n").slice(0, 4).join(" | ") : null
        });
        setStatus(false, "Failed to load: " + message);
      });
  }

  /* --- init ------------------------------------------------------------- */

  function init() {
    el("refresh-btn").addEventListener("click", function () { refresh(); });
    el("live-toggle").addEventListener("change", function () { refresh(); });

    // The filter dropdowns only re-render what is already loaded - they
    // never refetch.
    [
      ["filter-date-from", "dateFrom"],
      ["filter-date-to", "dateTo"],
      ["filter-status", "status"],
      ["filter-threshold", "threshold"],
      ["filter-lowest", "lowest"],
      ["filter-result", "result"]
    ].forEach(function (pair) {
      el(pair[0]).addEventListener("change", function (ev) {
        state.filters[pair[1]] = ev.target.value || ALL;
        renderAll();
      });
    });
    el("filter-clear").addEventListener("click", function () {
      Object.keys(state.filters).forEach(function (key) { state.filters[key] = ALL; });
      renderAll();
    });
    setupScrollLoading();

    // Collapsible panels. Analysis starts closed; Games starts open.
    [
      ["analysis-toggle", "analysis-body"],
      ["games-toggle", "games-body"]
    ].forEach(function (pair) {
      var btn = el(pair[0]);
      var body = el(pair[1]);
      if (!btn || !body) return;
      btn.addEventListener("click", function () {
        var expanded = btn.getAttribute("aria-expanded") === "true";
        btn.setAttribute("aria-expanded", expanded ? "false" : "true");
        body.hidden = expanded;
      });
    });

    var loadAllBtn = el("load-all-games");
    if (loadAllBtn) {
      loadAllBtn.addEventListener("click", function () {
        if (loadAllRunning || state.exhausted) return;
        loadAllHistoryActive = true;
        loadAllRunning = true;
        var old = loadAllBtn.textContent;
        loadAllBtn.disabled = true;
        loadAllBtn.textContent = "Loading...";
        loadAllHistory().then(function () {
          loadAllHistoryActive = false;
          loadAllRunning = false;
          loadAllBtn.disabled = false;
          loadAllBtn.textContent = state.exhausted ? "All history loaded" : old;
        }, function () {
          loadAllHistoryActive = false;
          loadAllRunning = false;
          loadAllBtn.disabled = false;
          loadAllBtn.textContent = old;
        });
      });
    }

    el("diag-toggle").addEventListener("click", function () {
      var panel = el("diag-log");
      var grid = el("diag-grid");
      var hidden = !panel.hidden;
      panel.hidden = hidden;
      grid.hidden = hidden;
      this.textContent = hidden ? "Show" : "Hide";
    });

    refresh({ reset: true });
    // The periodic refresh updates prices in place; it must not discard the
    // older days the reader scrolled in.
    setInterval(function () { refresh(); }, REFRESH_MS);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
