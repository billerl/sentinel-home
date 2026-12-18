// The football screen (/football): the followed teams' NFL games from /api/football (sentinel/engine/football.py),
// drawn on a fixed 1920x1080 screen scaled to the window. ES5 only: the Samsung TV's browser is Chrome 56.
// Address options: ?team=GB (that team's game), ?view=both (two followed teams' games side by side; without either,
// the screen splits by itself while both are played at the same time), ?replay=<ESPN game id>[&step=N][&speed=7]
// (step through a finished game, to try the screen out; arrow keys step, space pauses). &embed=1 = one half of the
// split screen (no corner box; a tap shows that game full screen).
(function () {
  "use strict";
  var W = 1920, H = 1080, FW = 1600, FH = 560, GL = 133.33, P = 13.333;  // field: 120 "yards" of 13.333 px
  var LIVE_POLL = 2500, IDLE_POLL = 60000, KICKOFF_POLL = 5000, KICKOFF_SOON = 15 * 60 * 1000;
  var TOKEN_FOOT = .65;  // where the small field helmet stands: this far down its picture (512 x 460, bottom included)
  var screen = document.getElementById("screen"), live = document.getElementById("live"),
      matchup = document.getElementById("matchup"), flashEl = document.getElementById("flash"),
      statusEl = document.getElementById("status");
  var args = {};
  location.search.replace(/^\?/, "").split("&").forEach(function (kv) {
    var i = kv.indexOf("=");
    if (i > 0) args[decodeURIComponent(kv.slice(0, i))] = decodeURIComponent(kv.slice(i + 1));
  });
  var replay = /^\d+$/.test(args.replay || "") ? args.replay : "";
  var step = replay ? Number(args.step || 0) : null, paused = false;
  var speed = Math.max(2, Number(args.speed || 7)) * 1000;
  var embed = args.embed === "1", wantBoth = args.view === "both", split = null;
  var SAME_SLOT = 30 * 60 * 1000, SPLIT_EARLY = 3 * 3600 * 1000;  // kickoffs this close = played together
  var scale = 1, built = null, view = null, lastId = null, lastScores = null, otherScores = {}, busyUntil = 0;
  var pollTimer = null, NS = "http://www.w3.org/2000/svg";

  // ------------------------------------------------------------ helpers
  function fit() {
    scale = Math.min(window.innerWidth / W, window.innerHeight / H);
    var x = (window.innerWidth - W * scale) / 2, y = (window.innerHeight - H * scale) / 2;
    screen.style.transform = screen.style.webkitTransform = "translate(" + x + "px," + y + "px) scale(" + scale + ")";
    if (view && view.state === "in") drawPlay(view, false);  // (overlays are placed from the projected field)
  }
  window.addEventListener("resize", fit);
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c];
    });
  }
  function el(tag, cls, parent, html) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (html != null) e.innerHTML = html;
    if (parent) parent.appendChild(e);
    return e;
  }
  function svgEl(tag, attrs, parent) {
    var e = document.createElementNS(NS, tag);
    for (var k in attrs) e.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(e);
    return e;
  }
  function rgb(hex) {
    var m = /^#?([0-9a-f]{6})$/i.exec(hex || "");
    var n = m ? parseInt(m[1], 16) : 0x777777;
    return [n >> 16 & 255, n >> 8 & 255, n & 255];
  }
  function lum(c) { return (0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]) / 255; }
  function mix(c, t) { return [0, 1, 2].map(function (i) { return Math.round(c[i] + (255 - c[i]) * t); }); }
  function css(c, a) { return a == null ? "rgb(" + c.join(",") + ")" : "rgba(" + c.join(",") + "," + a + ")"; }
  // A team's colour bright enough to glow on a projector (the Browns' brown -> their orange; navy -> lightened)
  function glow(team) {
    var a = rgb(team && team.color), b = rgb(team && team.alt);
    var ok = function (c) { return lum(c) > 0.2 && lum(c) < 0.92; };
    var c = ok(a) ? a : ok(b) && Math.max(b[0], b[1], b[2]) - Math.min(b[0], b[1], b[2]) > 40 ? b : mix(a, 0.35);
    while (lum(c) < 0.3) c = mix(c, 0.2);
    return c;
  }
  var HELMETS_V = 2;  // (pictures are kept a day by browsers: raise this when the helmet pictures change)
  function helmetSrc(abbr, left) {
    return "/football/helmet/" + String(abbr || "").toLowerCase() + (left ? "_left" : "") + ".png?v=" + HELMETS_V;
  }
  // No picture of this team's helmet: a plain one drawn in its colours (facing right, or mirrored for the left)
  function drawnHelmet(team, left) {
    var c = css(rgb(team.color)), s = css(rgb(team.alt));
    return "data:image/svg+xml;charset=utf-8," + encodeURIComponent(
      '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 330 240"><defs><radialGradient id="g" cx="38%" cy="30%" r="80%">' +
      '<stop offset="0" stop-color="#fff" stop-opacity=".55"/><stop offset=".4" stop-color="#fff" stop-opacity="0"/></radialGradient></defs>' +
      (left ? '<g transform="translate(330,0) scale(-1,1)">' : "<g>") + '<path d="M30,160 C20,78 92,16 172,16 C244,16 288,68 290,128 C291,142 282,150 268,150 L242,150 C233,150 227,156 225,165 L219,192 ' +
      'C216,203 207,210 196,210 L96,210 C60,210 36,192 30,160 Z" fill="' + c + '"/>' +
      '<path d="M36,120 C60,50 120,20 172,20 C232,20 272,58 286,110" fill="none" stroke="' + s + '" stroke-width="18"/>' +
      '<path d="M30,160 C20,78 92,16 172,16 C244,16 288,68 290,128 C291,142 282,150 268,150 L242,150 C233,150 227,156 225,165 L219,192 ' +
      'C216,203 207,210 196,210 L96,210 C60,210 36,192 30,160 Z" fill="url(#g)"/><circle cx="150" cy="150" r="11" fill="#000" opacity=".6"/>' +
      '<g fill="none" stroke="#ddd" stroke-width="11" stroke-linecap="round"><path d="M244,150 L298,152 Q314,154 314,170 L314,202 Q314,218 298,218 L222,218"/>' +
      '<path d="M248,184 L314,186"/><path d="M272,152 L270,218"/></g></g>' +
      '<text x="' + (left ? 180 : 150) + '" y="112" font-family="Arial" font-weight="900" font-size="54" fill="#fff" text-anchor="middle">' + esc(team.abbr) + '</text></svg>');
  }
  function helmetImg(img, team, left) {
    img.onerror = function () {
      img.onerror = null;
      img.src = drawnHelmet(team, left);
    };
    img.src = helmetSrc(team.abbr, left);
  }
  function period(v) {
    if (/half/i.test(v.detail || "") && !/\d:\d/.test(v.detail || "")) return "HALFTIME";
    var p = v.period;
    if (!p) return String(v.detail || "").toUpperCase();
    var name = p > 4 ? "OT" : ["", "1ST", "2ND", "3RD", "4TH"][p] + " QTR";
    return v.clock ? name + " · " + v.clock : name;
  }
  function X(u) { return GL + u * P; }
  function dirOf(side) { return side === "home" ? -1 : 1; }  // (the away team attacks to the right)

  // ------------------------------------------------------------ the live screen, built once per game
  function build(v) {
    live.innerHTML = "";
    var b = {event: v.event};
    b.glowL = el("div", "glow l", live); b.glowR = el("div", "glow r", live);
    var s1 = el("div", "spot", live); s1.style.left = "180px"; s1.style.transform = s1.style.webkitTransform = "rotate(24deg)";
    var s2 = el("div", "spot", live); s2.style.right = "180px"; s2.style.transform = s2.style.webkitTransform = "rotate(-24deg)";
    b.barL = el("div", "bar l", live, '<div class="name"></div><div class="pts"></div>');
    b.barR = el("div", "bar r", live, '<div class="pts"></div><div class="name"></div>');
    b.helL = el("img", "hel l", live); b.helR = el("img", "hel r", live);
    b.tosL = el("div", "tos l", live); b.tosR = el("div", "tos r", live);
    b.mid = el("div", "mid", live, '<div class="t"></div><div class="s"></div>');
    var stage = el("div", "stage", live);
    b.field = el("div", "field", stage);
    b.ezL = el("div", "ez l", b.field, "<span></span>"); b.ezR = el("div", "ez r", b.field, "<span></span>");
    var y, t;
    for (y = 5; y <= 95; y += 5) el("div", "yl" + (y % 10 ? "" : " ten"), b.field).style.left = (X(y) - 2) + "px";
    for (y = 1; y < 100; y++) if (y % 5) [6, 190, 356, 538].forEach(function (top) {
      var h = el("div", "hash", b.field); h.style.left = X(y) + "px"; h.style.top = top + "px";
    });
    for (y = 10; y <= 90; y += 10) {
      var n = String(y <= 50 ? y : 100 - y);
      t = el("div", "num", b.field, n); t.style.left = X(y) + "px"; t.style.top = "440px";
      t = el("div", "num far", b.field, n); t.style.left = X(y) + "px"; t.style.top = "50px";
      if (y !== 50) [[470, false], [80, true]].forEach(function (a) {
        var sideLeft = (y < 50) !== a[1], ar = el("div", "arw", b.field);
        ar.style.left = (X(y) + (sideLeft ? -64 : 52)) + "px"; ar.style.top = a[0] + "px";
        ar.style[sideLeft ? "borderRight" : "borderLeft"] = "14px solid rgba(255,255,255,.9)";
      });
    }
    b.los = el("div", "line los", b.field); b.fd = el("div", "line fd", b.field);
    b.svg = svgEl("svg", {"class": "paths", width: FW, height: FH, viewBox: "0 0 " + FW + " " + FH}, b.field);
    svgEl("defs", {}, b.svg).innerHTML = '<filter id="gl" x="-50%" y="-50%" width="200%" height="200%"><feGaussianBlur stdDeviation="6" result="b"/>' +
      '<feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter>';
    b.draw = svgEl("g", {}, b.svg);
    b.mk = el("div", "mk", b.field);
    b.posts = svgEl("svg", {"class": "posts", width: W, height: H}, live);
    b.ovs = el("div", "", live);
    b.pbp = el("div", "pbp", live, '<div class="tab"><div class="a"></div><div class="b">LAST PLAY</div></div>' +
      '<div class="pl"><div class="badge"></div><div class="txt"></div></div><div class="ds"><h4></h4><p></p><div class="wp"></div></div>');
    b.minis = el("div", "", live);
    b.banner = el("div", "banner hidden", live);
    built = b;
    return b;
  }
  function proj(u, z) {
    var mk = built.mk, sr = screen.getBoundingClientRect();
    mk.style.left = X(u) + "px"; mk.style.top = z + "px";
    var r = mk.getBoundingClientRect();
    return [(r.left - sr.left) / scale, (r.top - sr.top) / scale];
  }
  function ov(cls, at, html, anchor) {  // something standing on the field at a projected point
    var d = el("div", "ov " + cls, built.ovs, html);
    place(d, at, anchor);
    return d;
  }
  function place(d, at, anchor) {
    var w = d.offsetWidth, h = d.offsetHeight, a = anchor || [0.5, 1];
    d.style.left = (at[0] - w * a[0]) + "px"; d.style.top = (at[1] - h * a[1]) + "px";
  }

  function header(v) {
    var b = built, A = v.away, Hm = v.home, gA = glow(A), gH = glow(Hm);
    b.glowL.style.background = "radial-gradient(circle, " + css(gA, .5) + ", " + css(gA, 0) + " 65%)";
    b.glowR.style.background = "radial-gradient(circle, " + css(gH, .5) + ", " + css(gH, 0) + " 65%)";
    b.barL.style.background = "linear-gradient(90deg, " + css(gA, .2) + ", " + css(gA) + " 55%, " + css(mix(gA, .15)) + ")";
    b.barR.style.background = "linear-gradient(270deg, " + css(gH, .2) + ", " + css(gH) + " 55%, " + css(mix(gH, .15)) + ")";
    b.barL.querySelector(".name").textContent = String(A.name || A.abbr).toUpperCase();
    b.barR.querySelector(".name").textContent = String(Hm.name || Hm.abbr).toUpperCase();
    b.barL.querySelector(".pts").textContent = A.score == null ? "0" : A.score;
    b.barR.querySelector(".pts").textContent = Hm.score == null ? "0" : Hm.score;
    b.barL.classList.toggle("has-ball", v.possession === "away");
    b.barR.classList.toggle("has-ball", v.possession === "home");
    if (b.helL.getAttribute("data-t") !== A.abbr) { b.helL.setAttribute("data-t", A.abbr); helmetImg(b.helL, A, false); }
    if (b.helR.getAttribute("data-t") !== Hm.abbr) { b.helR.setAttribute("data-t", Hm.abbr); helmetImg(b.helR, Hm, true); }
    var hf = function (c) { return "drop-shadow(0 0 22px " + css(mix(c, .2)) + ") drop-shadow(0 0 50px " + css(c, .7) + ")"; };
    b.helL.style.filter = b.helL.style.webkitFilter = hf(gA);
    b.helR.style.filter = b.helR.style.webkitFilter = hf(gH);
    [[b.tosL, A, gA], [b.tosR, Hm, gH]].forEach(function (x) {
      var n = x[1].timeouts, h = "";
      for (var i = 0; i < 3 && n != null; i++) h += '<div class="to' + (i < n ? "" : " used") + '" style="background:' + css(x[2]) +
        ";box-shadow:0 0 10px " + css(x[2]) + '"></div>';
      x[0].innerHTML = h;
    });
    b.ezL.style.background = "linear-gradient(90deg, " + css(rgb(A.color)) + ", " + css(gA) + ")";
    b.ezR.style.background = "linear-gradient(270deg, " + css(rgb(Hm.color)) + ", " + css(gH) + ")";
    b.ezL.firstChild.textContent = String(A.name || A.abbr).toUpperCase();
    b.ezR.firstChild.textContent = String(Hm.name || Hm.abbr).toUpperCase();
    b.mid.querySelector(".t").textContent = period(v);
    var spot = v.spot_text ? "BALL ON " + String(v.spot_text).toUpperCase() : "";
    b.mid.querySelector(".s").innerHTML = (v.down_text ? '<span class="dd">' + esc(String(v.down_text).toUpperCase()) + "</span>" : "") +
      (spot ? "<span>" + esc(spot) + "</span>" : "") + (!v.down_text && !spot ? "<span>" + esc(v.detail || "") + "</span>" : "");
    b.mid.classList.toggle("redzone", !!v.red_zone);
    // goal posts at the back of each end zone, drawn upright
    var h = "";
    [-10, 110].forEach(function (u) {
      var p = proj(u, 280), x = p[0], y = p[1];
      h += '<g stroke="#ffe600" stroke-width="9" stroke-linecap="round" fill="none" style="filter: drop-shadow(0 0 10px #ffd000)">' +
        '<path d="M' + x + ',' + y + ' L' + x + ',' + (y - 60) + '"/><path d="M' + (x - 46) + ',' + (y - 60) + ' L' + (x + 46) + ',' + (y - 60) + '"/>' +
        '<path d="M' + (x - 46) + ',' + (y - 60) + ' L' + (x - 46) + ',' + (y - 190) + '"/><path d="M' + (x + 46) + ',' + (y - 60) + ' L' + (x + 46) + ',' + (y - 190) + '"/></g>';
    });
    b.posts.innerHTML = h;
  }

  // ------------------------------------------------------------ plays
  var KIND = {  // label, icon, colour ("team" = the offense's)
    run: ["RUN", "run", "team"], scramble: ["SCRAMBLE", "run", "team"], pass: ["PASS COMPLETE", "ball", "team"],
    incomplete: ["PASS", "ball", "#8fa3bf"], sack: ["SACK", "stop", "#ff3b3b"], touchdown: ["TOUCHDOWN", "run", "#35e07a"],
    interception: ["INTERCEPTED", "alert", "#ff3b3b"], fumble: ["FUMBLE", "alert", "#ff3b3b"],
    field_goal: ["FIELD GOAL", "post", "#35e07a"], field_goal_missed: ["FIELD GOAL", "post", "#ff3b3b"],
    extra_point: ["EXTRA POINT", "post", "#35e07a"], safety: ["SAFETY", "alert", "#ff3b3b"],
    punt: ["PUNT", "kick", "#b48cff"], kickoff: ["KICKOFF", "kick", "#b48cff"], penalty: ["FLAG", "flag", "#ffd000"],
    timeout: ["TIMEOUT", "clock", "#9fe6ff"], "break": ["", "clock", "#9fe6ff"], other: ["", "ball", "#9fe6ff"]
  };
  var ICONS = {
    run: '<g fill="#120700"><circle cx="40" cy="9" r="7"/><path d="M33 18 L44 20 L52 30 L47 33 L41 26 L37 37 L46 45 L44 61 L37 60 L38 48 L29 42 L24 54 L12 58 L10 52 L19 47 L25 30 L19 33 L15 41 L9 38 L16 26 Z"/></g>',
    ball: '<g transform="rotate(-35 32 32)"><ellipse cx="32" cy="32" rx="28" ry="16" fill="#120700"/><path d="M18 32 H46 M24 27 V37 M30 27 V37 M36 27 V37 M42 27 V37" stroke="#fff" stroke-width="3"/></g>',
    stop: '<g fill="#120700"><circle cx="32" cy="32" r="26"/><path d="M18 18 L46 46 M46 18 L18 46" stroke="#fff" stroke-width="7"/></g>',
    alert: '<g fill="#120700"><path d="M32 4 L62 58 H2 Z"/><rect x="29" y="22" width="6" height="20" fill="#fff"/><rect x="29" y="46" width="6" height="6" fill="#fff"/></g>',
    post: '<g fill="none" stroke="#120700" stroke-width="7" stroke-linecap="round"><path d="M32 60 V38 M14 38 H50 M14 38 V6 M50 38 V6"/></g>',
    kick: '<g fill="#120700"><ellipse cx="44" cy="16" rx="14" ry="8" transform="rotate(-35 44 16)"/><path d="M6 58 Q20 20 40 22" stroke="#120700" stroke-width="5" fill="none" stroke-dasharray="6 5"/></g>',
    flag: '<g fill="#120700"><path d="M14 4 V62" stroke="#120700" stroke-width="6"/><path d="M17 6 Q34 0 52 8 Q40 18 52 30 Q34 22 17 28 Z"/></g>',
    clock: '<g fill="none" stroke="#120700" stroke-width="6"><circle cx="32" cy="32" r="25"/><path d="M32 16 V32 L44 40" stroke-linecap="round"/></g>'
  };
  function isPassTd(p) { return p.kind === "touchdown" && /\bpass\b/i.test(p.text); }
  function airborne(p) {
    return p.kind === "pass" || p.kind === "incomplete" || p.kind === "interception" || p.kind === "punt" ||
      p.kind === "kickoff" || p.kind === "field_goal" || p.kind === "field_goal_missed" || p.kind === "extra_point" || isPassTd(p);
  }
  function lane(p, i) {  // across the field: the side the play went to (as the offense faces)
    var d = dirOf(p.team), far = 150, near = 410;
    if (p.side === "left") return d > 0 ? far : near;
    if (p.side === "right") return d > 0 ? near : far;
    if (p.side === "middle") return 280;
    return 280 + ((i % 3) - 1) * 45;
  }
  function kickTarget(p) { return dirOf(p.team) > 0 ? 110 : -10; }
  function playPath(p, z0, i) {
    // field points [u, z] the ball carrier goes through (scramble zig-zags; an incomplete pass falls short)
    var from = p.from, to = p.to == null ? p.from : p.to, z1 = lane(p, i), d = dirOf(p.team);
    if (from == null) return null;
    if (p.kind === "scramble") {
      var span = to - from;
      return [[from, z0], [from - d * 2, z0 + 90], [from + span * .3, z0 + 140], [from + span * .6, (z0 + z1) / 2 + 30], [to, z1]];
    }
    if (p.kind === "incomplete") return [[from, z0], [from + d * Math.max(8, Math.abs(p.yards || 0) + 12), z1]];
    if (p.kind === "field_goal" || p.kind === "field_goal_missed" || p.kind === "extra_point") return [[from, 280], [kickTarget(p), 280]];
    return [[from, z0], [to, z1]];
  }
  function yardsText(p) {
    if (p.kind === "incomplete") return "INCOMPLETE";
    if (p.kind === "field_goal" || (p.kind === "extra_point" && !/no good|blocked|failed/i.test(p.text))) return "GOOD";
    if (p.kind === "field_goal_missed" || p.kind === "extra_point") return "NO GOOD";
    if (p.kind === "punt" || p.kind === "kickoff") {
      var m = /(?:punts|kicks)\s+(\d+)\s+yards/i.exec(p.text);
      return /touchback/i.test(p.text) ? "TOUCHBACK" : m ? m[1] + " YDS" : "";
    }
    if (p.kind === "penalty") { var pm = /,\s*(\d+)\s+yards?/i.exec(p.text); return pm ? pm[1] + " YDS" : "PENALTY"; }
    if (p.kind === "touchdown") return "!";
    if (p.kind === "interception" || p.kind === "fumble" || p.kind === "timeout" || p.kind === "break" || p.kind === "other") return "";
    if (p.yards == null) return "";
    return p.yards === 0 ? "NO GAIN" : (p.yards > 0 ? "+" : "") + p.yards + " YDS";
  }
  function kindColor(p, v) {
    var k = KIND[p.kind] || KIND.other;
    if (k[2] === "team") return glow(p.team === "home" ? v.home : v.away);
    if (p.kind === "sack" || (p.yards || 0) < 0 && (p.kind === "run" || p.kind === "scramble")) return [255, 59, 59];
    return rgb(k[2]);
  }
  function offenseTeam(v, p) { return p.team === "home" ? v.home : v.away; }

  // the drive so far as dots, the last play as a bright trail, the lines and labels
  function drawPlay(v, keepTrail) {
    if (!built) return;
    var b = built, g = b.draw;
    b.ovs.innerHTML = "";
    if (!keepTrail) while (g.firstChild) g.removeChild(g.firstChild);
    var ball = v.ball, fd = v.first_down;
    b.los.style.display = ball == null ? "none" : ""; b.fd.style.display = fd == null ? "none" : "";
    if (ball != null) b.los.style.left = X(ball) + "px";
    if (fd != null) b.fd.style.left = X(fd) + "px";
    var drive = v.drive || {plays: []}, plays = drive.plays.filter(function (p) {
      return p.from != null && p.kind !== "kickoff" && p.kind !== "timeout" && p.kind !== "break";
    });
    var dc = glow(drive.side === "home" ? v.home : v.away), pts = [], z = 280, last = v.last;
    plays.forEach(function (p, i) {
      if (!pts.length) pts.push([p.from, 280]);
      z = p.kind === "incomplete" ? z : lane(p, i);
      pts.push([p.to == null ? p.from : p.kind === "incomplete" ? p.from : p.to, z]);
    });
    if (!keepTrail) {
      if (pts.length > 1) svgEl("polyline", {points: pts.map(function (q) { return X(q[0]) + "," + q[1]; }).join(" "), fill: "none",
        stroke: css(dc), "stroke-width": 9, "stroke-dasharray": "22 14", filter: "url(#gl)"}, g);
      pts.forEach(function (q, i) {
        svgEl("circle", {cx: X(q[0]), cy: q[1], r: i === pts.length - 1 ? 18 : 15, fill: css(dc.map(function (c) { return Math.round(c * .25); })),
          stroke: css(dc), "stroke-width": 7, filter: "url(#gl)"}, g);
      });
      if (last && last.from != null) trail(v, last, pts.length > 1 ? pts[pts.length - 2][1] : 280, plays.length - 1, 1);
    }
    if (ball != null) {
      ov("flag los", proj(ball, -22), "LINE OF SCRIMMAGE", dirOf(v.possession) > 0 ? [1, 1] : [0, 1]);
      if (fd != null) {
        ov("flag fd", proj(fd, -22), "1ST DOWN LINE", dirOf(v.possession) > 0 ? [0, 1] : [1, 1]);
        var gu = fd + dirOf(v.possession) * 5.5;  // (near a goal line: behind the ball instead)
        if (gu < 6 || gu > 94) gu = ball - dirOf(v.possession) * 6;
        if (v.distance) ov("gain", proj(gu, 215),
          (dirOf(v.possession) < 0 ? "◀ " : "") + v.distance + " YDS" + (dirOf(v.possession) > 0 ? " ▶" : "") + "<small>TO GAIN</small>", [.5, .5]);
      }
      var team = offenseTeam(v, {team: v.possession}), tz = pts.length ? pts[pts.length - 1][1] : 280;
      var tk = ov("token-wrap", proj(ball, tz), "");
      var img = el("img", "token", tk);
      helmetImg(img, team || v.away, dirOf(v.possession) < 0);
      img.style.filter = img.style.webkitFilter = "drop-shadow(0 0 14px #fff) drop-shadow(0 0 30px " + css(glow(team || v.away)) + ")";
      img.onload = function () { place(tk, proj(ball, tz), [.5, TOKEN_FOOT]); };
      place(tk, proj(ball, tz), [.5, TOKEN_FOOT]);
    }
    if (last && (KIND[last.kind] || KIND.other)[0]) callout(v, last);
    if (pts.length > 1 && v.possession === drive.side) {
      var mid = pts[Math.max(0, Math.floor(pts.length / 2) - 1)];
      var dl = ov("dlabel", proj(mid[0], Math.max(150, mid[1] - 70)),
        String(offenseTeam(v, {team: drive.side}).name || "").toUpperCase() + " DRIVE<b>" + esc(drive.description || "") + "</b>");
      dl.style.color = css(mix(dc, .3)); dl.style.textShadow = "0 0 12px " + css(dc) + ", 0 2px 4px #000";
    }
    panel(v);
  }
  function trail(v, p, z0, i, upto) {  // the last play's path, drawn to ``upto`` (0..1) of its length
    var path = playPath(p, z0, i), g = built.draw;
    if (!path) return null;
    var c = kindColor(p, v), d = "M" + path.map(function (q) { return X(q[0]) + "," + q[1]; }).join(" L");
    var air = airborne(p);
    var glowP = svgEl("path", {d: d, fill: "none", stroke: css(mix(c, .5)), "stroke-width": 30, opacity: .25, "stroke-linecap": "round",
      "stroke-linejoin": "round", filter: "url(#gl)"}, g);
    var line = svgEl("path", {d: d, fill: "none", stroke: css(mix(c, .55)), "stroke-width": 11, "stroke-linecap": "round",
      "stroke-linejoin": "round", filter: "url(#gl)"}, g);
    if (air) { line.setAttribute("stroke-dasharray", "4 18"); glowP.setAttribute("opacity", .12); }
    if (p.kind === "incomplete") {
      var e = path[path.length - 1];
      svgEl("path", {d: "M" + (X(e[0]) - 18) + "," + (e[1] - 18) + " L" + (X(e[0]) + 18) + "," + (e[1] + 18) + " M" + (X(e[0]) + 18) + "," +
        (e[1] - 18) + " L" + (X(e[0]) - 18) + "," + (e[1] + 18), stroke: "#ff4040", "stroke-width": 9, "stroke-linecap": "round", filter: "url(#gl)"}, g);
    }
    if (upto < 1) {
      var len = line.getTotalLength ? line.getTotalLength() : 1000;
      [line, glowP].forEach(function (l) {
        if (!air) l.setAttribute("stroke-dasharray", len + " " + len);
        l.setAttribute("stroke-dashoffset", air ? 0 : len * (1 - upto));
      });
    }
    return {line: line, glowP: glowP, path: path};
  }
  function callout(v, p) {
    var k = KIND[p.kind] || KIND.other, c = kindColor(p, v), val = yardsText(p);
    if (p.kind === "touchdown") val = (p.yards ? p.yards + " YDS" : "") || "SCORE!";
    var end = p.to != null ? p.to : p.from != null ? p.from : v.ball;
    if (end == null) return;
    var at = proj(end, 280);
    at[0] = Math.max(520, Math.min(W - 520, at[0])); at[1] = 335;
    var co = ov("call", at, '<div class="k">' + esc(k[0]) + '</div>' + (val ? '<div class="v" style="background:linear-gradient(90deg,' + css(c) + "," +
      css(mix(c, .3)) + ");box-shadow:0 0 30px " + css(c) + '">' + esc(val) + "</div>" : "") +
      '<div class="tip" style="border-top:18px solid ' + css(mix(c, .3)) + '"></div>', [.5, 1]);
    return co;
  }
  function panel(v) {
    var b = built, p = v.last || {kind: "other", text: ""}, k = KIND[p.kind] || KIND.other, c = kindColor(p, v);
    var tc = glow(offenseTeam(v, {team: (v.drive && v.drive.side) || v.possession || "away"}) || v.away);
    b.pbp.style.borderColor = css(tc); b.pbp.style.boxShadow = "0 0 30px " + css(tc, .55) + ", inset 0 0 30px " + css(tc, .12);
    var tab = b.pbp.querySelector(".tab .a");
    tab.textContent = replay ? "REPLAY · PLAY " + ((v.step || 0) + 1) + " OF " + (v.steps || 0) : "LIVE PLAY-BY-PLAY";
    tab.style.background = css(tc); tab.style.color = lum(tc) > .55 ? "#120700" : "#fff";
    var badge = b.pbp.querySelector(".badge");
    badge.style.background = "linear-gradient(135deg, " + css(c) + ", " + css(mix(c, .4)) + ")";
    badge.style.boxShadow = "0 0 24px " + css(c);
    var short = {pass: "CATCH", field_goal_missed: "MISSED", interception: "PICKED", extra_point: "PAT"}[p.kind];
    badge.innerHTML = '<svg viewBox="0 0 64 64">' + ICONS[k[1]] + "</svg><span>" + esc(short || k[0] || "PLAY") + "</span>";
    var txt = esc(p.text || "").replace(/\bfor (-?\d+) yards?\b/i, function (m, n) {
      return 'for <em class="' + (Number(n) < 0 ? "neg" : "") + '">' + n + " yard" + (Math.abs(n) === 1 ? "" : "s") + "</em>";
    }).replace(/\bTOUCHDOWN\b/, '<em>TOUCHDOWN</em>').replace(/\bno gain\b/i, '<em class="neg">no gain</em>');
    b.pbp.querySelector(".txt").innerHTML = txt;
    var dr = v.drive, side = dr ? offenseTeam(v, {team: dr.side}) : null;
    b.pbp.querySelector("h4").textContent = side ? String(side.name || side.abbr).toUpperCase() + " DRIVE" : "";
    var desc = dr ? esc(dr.description || "").replace(/(\d+)/g, "<b>$1</b>") : "";
    if (dr && dr.result) desc += " · " + esc(dr.result);
    var next = v.down_text && v.spot_text ? "<br>Next: " + esc(v.down_text) + " at " + esc(v.spot_text) : "";
    b.pbp.querySelector("p").innerHTML = desc + next;
    var wp = b.pbp.querySelector(".wp");
    if (v.win_home == null) { wp.style.display = "none"; return; }
    var aw = Math.round((1 - v.win_home) * 100), gA = glow(v.away), gH = glow(v.home);
    wp.style.display = "";
    wp.innerHTML = '<div style="width:' + Math.max(aw, 8) + '%;background:' + css(gA) + '">' + esc(v.away.abbr) + " " + aw + '%</div>' +
      '<div style="-webkit-box-flex:1;flex:1;justify-content:flex-end;background:' + css(gH) + '">' + (100 - aw) + "% " + esc(v.home.abbr) + "</div>";
  }

  // ------------------------------------------------------------ a new play: its motion, then the moments
  function animate(v, prev, done) {
    var p = v.last, b = built;
    if (!p || p.from == null || !b) { done(); return; }
    var start = Date.now(), dur = airborne(p) ? 1700 : 1500, z0 = 280;
    var drivePlays = (v.drive && v.drive.plays || []).filter(function (q) { return q.from != null && q.kind !== "kickoff"; });
    if (drivePlays.length > 1) z0 = lane(drivePlays[drivePlays.length - 2], drivePlays.length - 2);
    drawPlay(prev || v, false);  // (the field as it was, lines at the old spot)
    b.ovs.innerHTML = "";
    var t = trail(v, p, z0, drivePlays.length - 1, 0.001);
    if (!t) { done(); return; }
    var team = offenseTeam(v, p), path = t.path, wrap = el("div", "ov", b.ovs), img = null, bal = null;
    if (airborne(p)) {
      bal = el("div", "ballic", wrap); bal.style.position = "relative";
    } else {
      img = el("img", "token", wrap);
      helmetImg(img, team, dirOf(p.team) < 0);
      img.style.filter = img.style.webkitFilter = "drop-shadow(0 0 14px #fff) drop-shadow(0 0 30px " + css(glow(team)) + ")";
    }
    var len = t.line.getTotalLength ? t.line.getTotalLength() : 1;
    var a = proj(path[0][0], path[0][1]), e = proj(path[path.length - 1][0], path[path.length - 1][1]);
    var arcH = /punt|kickoff|field_goal|extra/.test(p.kind) ? 300 : 90 + Math.abs(e[0] - a[0]) * .25;
    function frame() {
      var f = Math.min(1, (Date.now() - start) / dur), ease = f < .5 ? 2 * f * f : 1 - Math.pow(-2 * f + 2, 2) / 2;
      if (!airborne(p)) {
        [t.line, t.glowP].forEach(function (l) { l.setAttribute("stroke-dashoffset", len * (1 - ease)); });
        var pt = t.line.getPointAtLength ? t.line.getPointAtLength(len * ease) : {x: X(path[0][0]), y: path[0][1]};
        place(wrap, proj((pt.x - GL) / P, pt.y), [.5, TOKEN_FOOT]);
      } else {
        var x = a[0] + (e[0] - a[0]) * ease, y = a[1] + (e[1] - a[1]) * ease - Math.sin(Math.PI * ease) * arcH;
        place(wrap, [x, y], [.5, .5]);
        bal.style.transform = bal.style.webkitTransform = "rotate(" + (ease * 720) + "deg)";
      }
      if (f < 1) requestAnimationFrame(frame);
      else setTimeout(done, 350);
    }
    requestAnimationFrame(frame);
  }
  function flash(team, word, sub, small, ms, color) {
    var c = color || glow(team);
    flashEl.className = "layer" + (small ? " small" : "");
    flashEl.innerHTML = '<div class="fbg" style="background:radial-gradient(ellipse at 50% 45%, ' + css(c, .95) + ", " + css(c.map(function (x) {
      return Math.round(x * .35); }), .97) + ' 70%)"></div>' + (team ? '<img class="fhel">' : "") +
      '<div class="fword">' + esc(word) + '</div><div class="fsub">' + esc(sub || "") + "</div>";
    var img = flashEl.querySelector(".fhel");
    if (img) { helmetImg(img, team, false); img.style.filter = img.style.webkitFilter = "drop-shadow(0 0 40px #fff)"; }
    busyUntil = Date.now() + ms;
    setTimeout(function () { flashEl.className = "layer on" + (small ? " small" : ""); }, 30);
    setTimeout(function () { flashEl.className = "layer" + (small ? " small" : ""); }, ms - 400);
  }
  function banner(text, ms) {
    var bn = built && built.banner;
    if (!bn || !text) return;
    bn.textContent = text;
    bn.classList.remove("hidden");
    setTimeout(function () { bn.classList.add("hidden"); }, ms || 5000);
  }
  function moments(v, prev) {
    // a touchdown, a field goal or a turnover fills the screen for a moment (who scored: the score that went up)
    var p = v.last || {}, A = v.away, Hm = v.home;
    var dA = prev ? (A.score || 0) - (prev.away.score || 0) : 0, dH = prev ? (Hm.score || 0) - (prev.home.score || 0) : 0;
    var score = (A.abbr + " " + (A.score || 0) + "   ·   " + Hm.abbr + " " + (Hm.score || 0));
    if (dA >= 6 || dH >= 6) { var t = dA >= 6 ? A : Hm; flash(t, "TOUCHDOWN", String(t.name || t.abbr).toUpperCase() + "   ·   " + score, false, 7000); return; }
    if (dA === 3 || dH === 3) { var f = dA === 3 ? A : Hm; flash(f, "FIELD GOAL", score, true, 4500); return; }
    if (dA === 2 || dH === 2) { var s = dA === 2 ? A : Hm; flash(s, p.kind === "safety" ? "SAFETY" : "2 POINTS", score, true, 4500); return; }
    if (p.turnover || p.kind === "interception" || p.kind === "fumble" && p.turnover) {
      var def = p.team === "home" ? A : Hm;
      flash(def, p.kind === "interception" ? "INTERCEPTED" : "TURNOVER", String(def.name || def.abbr).toUpperCase() + " BALL", true, 4500, [230, 40, 40]);
      return;
    }
    if (p.kind === "timeout") banner(String(p.text || "TIMEOUT").replace(/\s+at\s+\d+:\d+\.?$/, "").toUpperCase(), 5000);
    else if (p.kind === "break") banner(String(p.text || "").toUpperCase(), 6000);
    else if (p.kind === "field_goal_missed") banner("FIELD GOAL NO GOOD", 4000);
  }

  // ------------------------------------------------------------ the other followed game, small in the corner
  function kickoffText(iso) {
    var when = iso ? new Date(iso) : null;
    return when && !isNaN(when.getTime()) ? when.toLocaleDateString("en-US", {weekday: "short"}).toUpperCase() + " " +
      when.toLocaleTimeString("en-US", {hour: "numeric", minute: "2-digit"}) : "";
  }
  function followedIn(g) {  // the followed team playing in a game (settings order)
    return (view && view.followed || []).filter(function (a) { return g && g.away && (a === g.away.abbr || a === g.home.abbr); })[0] || "";
  }
  function minis(v, box) {
    var list = embed ? [] : (v.others || []).slice(0, 2);
    if (box) box.innerHTML = "";
    list.forEach(function (o) {
      var key = o.event, before = otherScores[key];
      otherScores[key] = [o.away.score || 0, o.home.score || 0];
      if (before && v.state === "in" && Date.now() > busyUntil) {
        var up = otherScores[key][0] - before[0] >= 6 ? o.away : otherScores[key][1] - before[1] >= 6 ? o.home : null;
        if (up) flash({abbr: up.abbr, color: up.color, alt: "#999999"}, "TOUCHDOWN",
          up.abbr + "   ·   " + o.away.abbr + " " + (o.away.score || 0) + " – " + o.home.abbr + " " + (o.home.score || 0), true, 5000);
      }
      if (!box) return;
      var pre = o.state === "pre";
      var m = el("div", "mini", box, ["away", "home"].map(function (s) {
        return '<div class="row"><span><i style="background:' + css(glow({color: o[s].color})) + '"></i>' +
          esc(o[s].abbr) + "</span><span>" + esc(pre || o[s].score == null ? "" : o[s].score) + "</span></div>";
      }).join("") + '<div class="st">' + esc(pre ? kickoffText(o.start) || String(o.detail || "").toUpperCase() :
        String(o.detail || "").toUpperCase()) + "</div>");
      m.onclick = function () { var t = followedIn(o); if (t) location.search = "?team=" + t; };
    });
    if (box && list.length && !replay && v.state !== "none") {  // the split screen, by tap
      var both = el("div", "mini both", box, "BOTH GAMES");
      both.onclick = function () { location.search = "?view=both"; };
    }
  }

  // ------------------------------------------------------------ two games side by side
  function splitPair(v) {
    // [left team, right team] when this screen should show two games at once, else null
    if (embed || replay || args.team || !v || !v.away || v.state === "error") return null;
    var mine = followedIn(v), now = v.now ? v.now * 1000 : Date.now(), t0 = new Date(v.start || 0).getTime();
    var o = (v.others || []).filter(function (g) {
      if (!followedIn(g) || followedIn(g) === mine) return false;
      if (wantBoth) return true;
      if (v.state === "in" && g.state === "in") return true;
      var t1 = new Date(g.start || 0).getTime();  // (or both about to kick off together)
      return v.state !== "post" && g.state !== "post" && t0 && t1 && Math.abs(t0 - t1) <= SAME_SLOT &&
        Math.min(t0, t1) - now <= SPLIT_EARLY;
    })[0];
    if (!o || !mine) return null;
    var f = v.followed || [], pair = [mine, followedIn(o)];
    return f.indexOf(pair[0]) <= f.indexOf(pair[1]) ? pair : [pair[1], pair[0]];
  }
  function enterSplit(pair) {
    var key = pair.join(",");
    if (split && split.key === key) return;
    leaveSplit();
    screen.style.display = "none";
    var box = el("div", "split", document.body);
    pair.forEach(function (t, i) {
      var f = el("iframe", "half " + (i ? "r" : "l"), box);
      f.setAttribute("frameborder", "0"); f.setAttribute("scrolling", "no");
      f.src = "/football?team=" + encodeURIComponent(t) + "&embed=1";
    });
    el("div", "divider", box);
    split = {key: key, box: box};
    built = null; lastId = null;
  }
  function leaveSplit() {
    if (!split) return;
    split.box.parentNode.removeChild(split.box);
    split = null;
    screen.style.display = "";
  }

  // ------------------------------------------------------------ before and after a game
  function showMatchup(v) {
    live.classList.add("hidden"); matchup.classList.remove("hidden");
    built = null;
    if (v.state === "none" || !v.away) {
      matchup.innerHTML = '<div class="mnone"><h1>NO GAME RIGHT NOW</h1><p>' + (v.followed && v.followed.length ?
        "Following " + esc(v.followed.join(", ")) + ": the next game shows here before kickoff." :
        "Pick teams to follow in Settings → Weather (Live football scores).") + "</p></div>";
      return;
    }
    var A = v.away, Hm = v.home, gA = glow(A), gH = glow(Hm), post = v.state === "post";
    var h = '<div class="mhalf l" style="background:radial-gradient(ellipse at 35% 45%, ' + css(gA, .55) + ", " + css(gA, .08) + ' 70%)"></div>' +
      '<div class="mhalf r" style="background:radial-gradient(ellipse at 65% 45%, ' + css(gH, .55) + ", " + css(gH, .08) + ' 70%)"></div>' +
      '<div class="mframe l" style="border-color:' + css(gA) + ";box-shadow:0 0 40px " + css(gA, .6) + ', inset 0 0 40px ' + css(gA, .25) + '"></div>' +
      '<div class="mframe r" style="border-color:' + css(gH) + ";box-shadow:0 0 40px " + css(gH, .6) + ', inset 0 0 40px ' + css(gH, .25) + '"></div>' +
      '<div class="bolt"></div><img class="mhel l"><img class="mhel r">' + (post ? "" : '<div class="mvs">VS</div>');
    var when = v.start ? new Date(v.start) : null;
    var day = when ? when.toLocaleDateString("en-US", {weekday: "short"}).toUpperCase() + " " +
      when.toLocaleTimeString("en-US", {hour: "numeric", minute: "2-digit"}) : "";
    var sub = [v.venue, v.tv].filter(Boolean).join("   ·   ");
    if (post) {
      var win = (A.score || 0) > (Hm.score || 0) ? A : (Hm.score || 0) > (A.score || 0) ? Hm : null;
      h += '<div class="mtitle"><h1>' + esc(String(v.detail || "FINAL").toUpperCase()) + "</h1><p>" +
        esc(win ? String(win.name || win.abbr).toUpperCase() + " WIN" : "TIE GAME") + '</p></div>';
      h += '<div class="mscore"><div class="p' + (win === Hm ? " lose" : "") + '" style="text-shadow:0 0 30px ' + css(gA) + '">' + esc(A.score || 0) +
        '</div><div class="d">FINAL</div><div class="p' + (win === A ? " lose" : "") + '" style="text-shadow:0 0 30px ' + css(gH) + '">' + esc(Hm.score || 0) + "</div></div>";
    } else {
      h += '<div class="mtitle"><h1>GAME DAY</h1><p>KICKOFF ' + esc(day) + '</p><p class="sub">' + esc(sub) + "</p></div>" +
        '<div class="mcount"><b id="count"></b><span>UNTIL KICKOFF</span></div>';
    }
    [[A, "l", gA], [Hm, "r", gH]].forEach(function (x) {
      h += '<div class="mname ' + x[1] + '"><div class="c" style="color:' + css(mix(x[2], .35)) + '">' + esc(String(x[0].city || "").toUpperCase()) +
        '</div><div class="n" style="color:' + css(mix(x[2], .1)) + '">' + esc(String(x[0].name || x[0].abbr).toUpperCase()) + '</div>' +
        (x[0].record ? '<div class="rec">' + esc(x[0].record) + "</div>" : "") + "</div>";
    });
    matchup.innerHTML = h;
    helmetImg(matchup.querySelector(".mhel.l"), A, false);
    helmetImg(matchup.querySelector(".mhel.r"), Hm, true);
    matchup.querySelector(".mhel.l").style.filter = "drop-shadow(0 0 40px " + css(gA) + ")";
    matchup.querySelector(".mhel.r").style.filter = "drop-shadow(0 0 40px " + css(gH) + ")";
    countdown();
  }
  function countdown() {
    var c = document.getElementById("count");
    if (!c || !view || !view.start) return;
    var s = Math.round((new Date(view.start).getTime() - Date.now()) / 1000);
    if (s <= 0) { c.textContent = "ANY MINUTE"; return; }
    var d = Math.floor(s / 86400), hr = Math.floor(s % 86400 / 3600), mi = Math.floor(s % 3600 / 60), se = s % 60;
    c.textContent = d ? d + "D " + hr + "H" : hr ? hr + "H " + mi + "M" : mi + ":" + (se < 10 ? "0" : "") + se;
  }
  setInterval(countdown, 1000);

  // ------------------------------------------------------------ updates
  function show(v) {
    var prev = view;
    view = v;
    statusEl.textContent = v.state === "error" ? "Can't reach the scores right now (" + (v.error || "") + ")" : "";
    if (v.state === "error") { view = prev; return; }
    var pair = splitPair(v);
    if (pair) { enterSplit(pair); return; }
    leaveSplit();
    if (v.state !== "in") {
      lastId = null; lastScores = null;
      showMatchup(v);
      if (v.state !== "none") minis(v, el("div", "minis-top", matchup));
      return;
    }
    matchup.classList.add("hidden"); live.classList.remove("hidden");
    var fresh = !built || built.event !== v.event;
    if (fresh) build(v);
    header(v);
    minis(v, built.minis);
    var p = v.last;
    var isNew = p && lastId !== null && p.id !== lastId && !fresh && prev && prev.state === "in";
    lastId = p ? p.id : null;
    if (isNew) {
      animate(v, prev, function () { drawPlay(v, false); moments(v, prev); });
    } else {
      drawPlay(v, false);
    }
    lastScores = [v.away.score, v.home.score];
  }
  function poll() {
    clearTimeout(pollTimer);
    var q = replay ? "replay=" + replay + "&step=" + step : args.team ? "team=" + encodeURIComponent(args.team) : "";
    var x = new XMLHttpRequest();  // (the TV's Chrome 56 fetch() leaves the login cookie out unless told)
    x.open("GET", "/api/football" + (q ? "?" + q : ""));
    x.onload = function () {
      var v = null;
      try { v = JSON.parse(x.responseText); } catch (e) {}
      if (x.status === 401) { location.reload(); return; }
      if (v) show(v);
      schedule(v);
    };
    x.onerror = function () { statusEl.textContent = "Can't reach Sentinel right now"; schedule(null); };
    x.send();
  }
  function schedule(v) {
    if (replay) {
      pollTimer = setTimeout(function () {
        if (paused) { schedule(v); return; }
        if (v && v.steps && step >= v.steps - 1) { step = 0; } else { step += 1; }
        poll();
      }, Math.max(speed, busyUntil - Date.now() + 1500));
      return;
    }
    var soon = v && v.state === "pre" && v.start && new Date(v.start).getTime() - Date.now() < KICKOFF_SOON;
    var wait = split ? 30000 : v && v.state === "in" ? Math.max(LIVE_POLL, busyUntil - Date.now()) :
      soon ? KICKOFF_POLL : IDLE_POLL;
    pollTimer = setTimeout(poll, wait);  // (while split, the halves fetch their own games; this only checks it still should)
  }
  document.addEventListener("keydown", function (e) {
    if (!replay && !embed && (e.keyCode === 37 || e.keyCode === 39)) {  // arrows: the other followed game
      var o = view && (view.others || [])[0], t = o ? followedIn(o) : "";
      if (split) t = split.key.split(",")[e.keyCode === 37 ? 0 : 1];
      if (t) location.search = "?team=" + t;
      return;
    }
    if (!replay) return;
    if (e.keyCode === 39) { step += 1; poll(); }
    else if (e.keyCode === 37) { step = Math.max(0, step - 1); lastId = null; poll(); }
    else if (e.keyCode === 32) { paused = !paused; statusEl.textContent = paused ? "PAUSED" : ""; }
  });
  if (embed) document.addEventListener("click", function () {  // one half of the split screen: that game full screen
    // (the parent = the split page, itself maybe in the TV page's frame: never the TV page itself)
    if (args.team) window.parent.location.href = "/football?team=" + encodeURIComponent(args.team);
  });
  fit();
  poll();
})();
