/* HUD visuals: the "stage" panel over the reactor (see jarvis/hud/visuals.py).
 *
 * HudVisuals.show(visual, token) renders one visual with an Iron Man style unfold:
 * the frame wipes open, diagram strokes draw themselves in, bullets type in one by one,
 * chart bars grow. show(null) folds it away. Pure helpers (buildChart, esc) have no DOM
 * dependency so tests can run them in JavaScriptCore (tests/js/test_visuals.js).
 */
(function (root) {
  "use strict";

  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const PALETTE = ["#46d9ff", "#6ef2c4", "#ffb547", "#ff5d6c"];

  /** Round a max value up to a "nice" axis top (1, 2, 2.5, 5 x 10^n). */
  function niceMax(v) {
    if (!(v > 0)) return 1;
    const p = Math.pow(10, Math.floor(Math.log10(v)));
    for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= v) return m * p;
    return 10 * p;
  }

  /** Chart spec -> SVG markup string. spec = {type: "bar"|"line", labels, series:[{name, values}], unit, y_label} */
  function buildChart(spec, w, h) {
    w = w || 760; h = h || 380;
    const pad = { l: 64, r: 24, t: 20, b: 56 };
    const iw = w - pad.l - pad.r, ih = h - pad.t - pad.b;
    const labels = spec.labels || [], series = spec.series || [];
    const all = series.flatMap((s) => s.values);
    const top = niceMax(Math.max(0, ...all));
    const y = (v) => pad.t + ih - (v / top) * ih;
    const out = [];
    out.push(`<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${w} ${h}" class="chart" role="img">`);
    // grid + y axis labels
    for (let i = 0; i <= 4; i++) {
      const v = (top * i) / 4, yy = y(v).toFixed(1);
      out.push(`<line class="grid" x1="${pad.l}" x2="${w - pad.r}" y1="${yy}" y2="${yy}"/>`);
      out.push(`<text class="tick" x="${pad.l - 10}" y="${yy}" text-anchor="end" dominant-baseline="middle">${esc(+v.toFixed(2))}</text>`);
    }
    if (spec.y_label || spec.unit) {
      out.push(`<text class="axis-label" x="14" y="${pad.t + ih / 2}" transform="rotate(-90 14 ${pad.t + ih / 2})" text-anchor="middle">${esc(spec.y_label || "")}${spec.unit ? " (" + esc(spec.unit) + ")" : ""}</text>`);
    }
    const slot = iw / Math.max(1, labels.length);
    labels.forEach((lab, i) => {
      out.push(`<text class="tick xl" x="${(pad.l + slot * (i + 0.5)).toFixed(1)}" y="${h - pad.b + 22}" text-anchor="middle">${esc(lab)}</text>`);
    });
    if (spec.type === "line") {
      series.forEach((s, si) => {
        const pts = s.values.map((v, i) => `${(pad.l + slot * (i + 0.5)).toFixed(1)},${y(v).toFixed(1)}`);
        out.push(`<polyline class="line draw" style="--c:${PALETTE[si % 4]}" points="${pts.join(" ")}"/>`);
        s.values.forEach((v, i) => out.push(`<circle class="dot" style="--c:${PALETTE[si % 4]};--d:${i}" cx="${(pad.l + slot * (i + 0.5)).toFixed(1)}" cy="${y(v).toFixed(1)}" r="4"/>`));
      });
    } else {
      const n = Math.max(1, series.length), bw = Math.min(56, (slot * 0.72) / n);
      series.forEach((s, si) => {
        s.values.forEach((v, i) => {
          const x = pad.l + slot * (i + 0.5) - (bw * n) / 2 + bw * si, yy = y(v), hh = pad.t + ih - yy;
          out.push(`<rect class="bar" style="--c:${PALETTE[si % 4]};--d:${i + si * 0.5}" x="${x.toFixed(1)}" y="${yy.toFixed(1)}" width="${(bw - 4).toFixed(1)}" height="${hh.toFixed(1)}"/>`);
          out.push(`<text class="val" style="--d:${i + si * 0.5}" x="${(x + (bw - 4) / 2).toFixed(1)}" y="${(yy - 8).toFixed(1)}" text-anchor="middle">${esc(+v.toFixed(1))}</text>`);
        });
      });
    }
    out.push(`<line class="axis" x1="${pad.l}" x2="${w - pad.r}" y1="${pad.t + ih}" y2="${pad.t + ih}"/>`);
    if (series.length > 1 || (series[0] && series[0].name)) {
      series.forEach((s, si) => {
        const lx = pad.l + 8 + si * 190;
        out.push(`<rect x="${lx}" y="${h - 18}" width="12" height="12" style="fill:${PALETTE[si % 4]}"/><text class="legend" x="${lx + 18}" y="${h - 8}">${esc(s.name)}</text>`);
      });
    }
    out.push("</svg>");
    return out.join("");
  }

  /** Remove anything executable or external from a parsed SVG (the server already did this; belt and braces). */
  function sanitizeNode(svg) {
    svg.querySelectorAll("script,foreignObject,iframe,object,embed,audio,video").forEach((n) => n.remove());
    svg.querySelectorAll("*").forEach((n) => {
      for (const a of [...n.attributes]) {
        const name = a.name.toLowerCase(), val = a.value.trim().toLowerCase();
        if (name.startsWith("on")) n.removeAttribute(a.name);
        else if ((name === "href" || name === "xlink:href") && !val.startsWith("#")) n.removeAttribute(a.name);
        else if (val.includes("javascript:")) n.removeAttribute(a.name);
      }
    });
    return svg;
  }

  /** Stroke "draw-on": every stroked shape animates its outline in, staggered top to bottom. */
  function drawOn(svg) {
    const shapes = svg.querySelectorAll("path,line,polyline,polygon,circle,rect,ellipse");
    let i = 0;
    shapes.forEach((el) => {
      if (el.closest("defs,marker,pattern,clipPath,mask") || !el.getTotalLength) return;
      const cs = getComputedStyle(el);
      if (cs.stroke === "none" || cs.strokeWidth === "0px") return;
      let len = 0;
      try { len = el.getTotalLength(); } catch { return; }
      if (!(len > 0)) return;
      el.style.strokeDasharray = `${len} ${len}`;
      el.style.strokeDashoffset = `${len}`;
      el.style.animation = `vis-draw ${Math.min(1.4, 0.5 + len / 900)}s ${0.15 + Math.min(i, 40) * 0.035}s cubic-bezier(.6,.1,.3,1) forwards`;
      i++;
    });
  }

  let mermaidMod = null;
  async function renderMermaid(src) {
    if (!mermaidMod) {
      mermaidMod = (await import("https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs")).default;
      mermaidMod.initialize({
        startOnLoad: false, securityLevel: "strict", theme: "base",
        themeVariables: { background: "transparent", primaryColor: "#0a2030", primaryTextColor: "#d3ecf7", primaryBorderColor: "#46d9ff",
                          lineColor: "#46d9ff", secondaryColor: "#0d2a22", tertiaryColor: "#0a1824", fontFamily: "Chakra Petch, sans-serif", fontSize: "18px" },
      });
    }
    const { svg } = await mermaidMod.render("vis" + Math.random().toString(36).slice(2), src);
    return svg;
  }

  let hideTimer = null, current = null;

  function frame(v) {
    const p = document.createElement("div");
    p.className = `vis vis-${v.kind}`;
    p.innerHTML = `<div class="vis-head"><span class="vis-code">VIS-${esc((v.id || "0000").slice(0, 4).toUpperCase())}</span><h3>${esc(v.title)}</h3><span class="vis-blink"></span></div>
      <div class="vis-body"></div>${v.caption ? `<p class="vis-cap">${esc(v.caption)}</p>` : ""}<i class="vis-scan"></i>`;
    return p;
  }

  function insertSvg(body, markup) {
    const doc = new DOMParser().parseFromString(markup, "image/svg+xml");
    const svg = doc.querySelector("svg");
    if (!svg || doc.querySelector("parsererror")) { body.textContent = "(diagram couldn't be read)"; return; }
    sanitizeNode(svg);
    svg.removeAttribute("width"); svg.removeAttribute("height");
    body.appendChild(document.importNode(svg, true));
    requestAnimationFrame(() => drawOn(body.querySelector("svg")));
  }

  async function fill(body, v, token) {
    switch (v.kind) {
      case "title":
        body.innerHTML = `<div class="vis-title">${esc(v.title)}</div><div class="vis-sub">${esc(v.content)}</div>`;
        break;
      case "bullets": {
        const ul = document.createElement("ul");
        (v.content || []).forEach((t, i) => {
          const li = document.createElement("li");
          li.style.setProperty("--d", i);
          li.innerHTML = `<b>${String(i + 1).padStart(2, "0")}</b><span>${esc(t)}</span>`;
          ul.appendChild(li);
        });
        body.appendChild(ul);
        break;
      }
      case "chart":
        insertSvg(body, buildChart(v.content));
        break;
      case "svg":
        insertSvg(body, v.content);
        break;
      case "mermaid":
        body.innerHTML = `<p class="vis-wait">rendering diagram…</p>`;
        try { const svg = await renderMermaid(v.content); body.innerHTML = ""; insertSvg(body, svg); }
        catch (e) { body.innerHTML = `<pre class="vis-src">${esc(v.content)}</pre>`; }
        break;
      case "emg":
        emgMount(body, v, token);
        break;
      case "image": {
        const img = new Image();
        img.alt = v.title || "";
        img.src = v.content + (String(v.content).startsWith("/visual-file/") ? `?token=${encodeURIComponent(token || "")}` : "");
        body.appendChild(img);
        break;
      }
    }
  }

  // ------------------------------------------------ live EMG (hud/emg_live.py streams {"type":"emg"} 25x/s)
  const EMG_KEEP = 250;            // 10 s of history at 25 Hz
  let emgUi = null;

  function emgMount(body, v, token) {
    body.innerHTML = `<div class="emg">
      <div class="emg-top"><div class="emg-big"><b>0</b><small>% EFFORT</small></div>
        <div class="emg-assist"><span>VIRTUAL ASSIST</span><b>0.0 Nm</b><i></i><small>0 lb at the hand</small></div></div>
      <canvas width="1600" height="520"></canvas>
      <div class="emg-banner"></div>
      <div class="emg-foot"><span class="emg-sig">SIGNAL —</span><span class="emg-cal">REST — · MAX —</span><span class="emg-keys">R rest · M max · T target${v.content && v.content.sim ? " · SPACE/1-9 flex · X pad off · U unplug" : ""}</span></div></div>`;
    emgUi = { body, token, sim: !!(v.content && v.content.sim), hist: [], last: null, flexKey: null };
  }

  function emgPost(c, arg) {
    if (!emgUi) return;
    fetch("/api/emg", { method: "POST", headers: { "Content-Type": "application/json", "X-Jarvis-Token": emgUi.token || "" },
      body: JSON.stringify({ c, arg: arg == null ? "" : String(arg) }) }).catch(() => {});
  }

  function emg(ev) {
    if (!emgUi || !emgUi.body.isConnected) { emgUi = null; return; }
    const u = emgUi, q = (s) => u.body.querySelector(s);
    u.last = ev;
    u.hist.push(ev.state === "OK" ? ev.pct : (ev.state === "UNCALIBRATED" ? Math.min(100, ev.v / 40.95) : null));
    if (u.hist.length > EMG_KEEP) u.hist.shift();
    const bad = ev.state === "SIGNAL LOST" || ev.state === "NO DATA";
    q(".emg-big b").textContent = ev.state === "OK" ? Math.round(ev.pct) : (bad ? "—" : "··");
    q(".emg-assist b").textContent = `${ev.assist.toFixed(1)} Nm`;
    q(".emg-assist small").textContent = `${ev.lb.toFixed(1)} lb at the hand`;
    q(".emg-assist i").style.setProperty("--a", Math.min(1, ev.assist / 18));
    const banner = q(".emg-banner");
    let text = "";
    if (bad) text = `${ev.state} · ASSIST 0`;
    else if (ev.calibrating) text = `CALIBRATING ${ev.calibrating.toUpperCase()} · ${ev.calibrating === "rest" ? "RELAX" : "FLEX HARD"} · ${Math.ceil(ev.cal_left)}`;
    else if (ev.state === "UNCALIBRATED") text = ev.detail.toUpperCase();
    banner.textContent = text;
    banner.className = "emg-banner" + (text ? " on" : "") + (bad ? " bad" : "");
    q(".emg-sig").textContent = `SIGNAL ${Math.round(ev.v)}`;
    q(".emg-cal").textContent = `REST ${ev.rest == null ? "—" : Math.round(ev.rest)} · MAX ${ev.max == null ? "—" : Math.round(ev.max)}${ev.target ? ` · TARGET ${ev.target}%` : ""}`;
    emgDraw(u, bad);
  }

  function emgDraw(u, bad) {
    const c = u.body.querySelector("canvas"), g = c.getContext && c.getContext("2d");
    if (!g) return;
    const W = c.width, H = c.height, pad = 8, y = (p) => H - pad - (p / 100) * (H - 2 * pad);
    g.clearRect(0, 0, W, H);
    g.strokeStyle = "rgba(70,217,255,.12)"; g.lineWidth = 1;
    for (const p of [0, 10, 25, 50, 75, 100]) { g.beginPath(); g.moveTo(0, y(p)); g.lineTo(W, y(p)); g.stroke(); }
    g.fillStyle = "rgba(70,217,255,.05)"; g.fillRect(0, y(10), W, y(0) - y(10));          // dead band
    const t = u.last && u.last.target;
    if (t) { g.setLineDash([14, 10]); g.strokeStyle = "rgba(120,255,200,.8)"; g.lineWidth = 3;
             g.beginPath(); g.moveTo(0, y(t)); g.lineTo(W, y(t)); g.stroke(); g.setLineDash([]); }
    const color = bad ? "255,80,90" : "70,217,255";
    g.lineWidth = 4; g.strokeStyle = `rgba(${color},1)`; g.shadowColor = `rgba(${color},.8)`; g.shadowBlur = 18;
    g.beginPath();
    let pen = false;
    u.hist.forEach((p, i) => {
      const x = W - (u.hist.length - 1 - i) * (W / (EMG_KEEP - 1));
      if (p == null) { pen = false; return; }
      pen ? g.lineTo(x, y(p)) : g.moveTo(x, y(p)); pen = true;
    });
    g.stroke(); g.shadowBlur = 0;
  }

  if (typeof document !== "undefined") {
    const SIM_LEVELS = { 1: .1, 2: .2, 3: .3, 4: .4, 5: .5, 6: .6, 7: .7, 8: .8, 9: 1 };
    document.addEventListener("keydown", (e) => {
      if (!emgUi || e.repeat || e.target.closest?.("input,textarea")) return;
      const k = e.key.toLowerCase();
      if (k === "r") emgPost("rest"); else if (k === "m") emgPost("max"); else if (k === "t") emgPost("target");
      else if (emgUi.sim && k === "x") emgPost("sim_fault", "pull");
      else if (emgUi.sim && k === "u") emgPost("sim_fault", "unplug");
      else if (emgUi.sim && (k === " " || SIM_LEVELS[k])) { emgUi.flexKey = k; emgPost("sim_flex", k === " " ? 1 : SIM_LEVELS[k]); e.preventDefault(); }
    });
    document.addEventListener("keyup", (e) => {
      if (emgUi && emgUi.sim && e.key.toLowerCase() === emgUi.flexKey) { emgUi.flexKey = null; emgPost("sim_flex", 0); }
    });
  }

  function hide(stage) {
    clearTimeout(hideTimer);
    const old = stage.querySelector(".vis:not(.out)");
    if (old) { old.classList.add("out"); setTimeout(() => old.remove(), 450); }
    document.body.classList.remove("vis-on");
    current = null;
  }

  async function show(v, token) {
    const stage = document.getElementById("stage");
    if (!stage) return;
    if (!v) return hide(stage);
    if (current && current.id === v.id) return;  // snapshot replay of what's already up
    hide(stage);
    current = v;
    const p = frame(v);
    stage.appendChild(p);
    document.body.classList.add("vis-on");
    await fill(p.querySelector(".vis-body"), v, token);
    requestAnimationFrame(() => p.classList.add("in"));
    if (v.duration > 0) hideTimer = setTimeout(() => { if (current === v) hide(stage); }, v.duration * 1000);
  }

  if (typeof document !== "undefined") {
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && current && !e.target.closest?.("input,textarea")) hide(document.getElementById("stage"));
    });
  }

  root.HudVisuals = { show, emg, buildChart, niceMax, esc };
})(typeof window !== "undefined" ? window : globalThis);
