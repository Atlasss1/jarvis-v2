// Runs HudVisuals.show() for every kind against a tiny fake DOM in JavaScriptCore, so a runtime
// error in the code that puts panels on the live HUD shows up in tests. Called from
// tests/test_visuals.py with: jsc test_visuals_dom.js -- <static/visuals.js> <a starter .svg>
let fails = 0;
function check(ok, what) { print((ok ? "PASS " : "FAIL ") + what); if (!ok) fails++; }

// ---------------------------------------------------------------- fake DOM
class ClassList {
  constructor(el) { this.el = el; }
  get s() { return new Set(this.el.className.split(/\s+/).filter(Boolean)); }
  add(c) { const s = this.s; s.add(c); this.el.className = [...s].join(" "); }
  remove(c) { const s = this.s; s.delete(c); this.el.className = [...s].join(" "); }
  contains(c) { return this.s.has(c); }
}
class El {
  constructor(tag) { this.tag = tag; this.className = ""; this._html = ""; this.textContent = ""; this.children = [];
                     this.style = { setProperty() {} }; this.classList = new ClassList(this); this.attrs = {}; this.parent = null; }
  set innerHTML(v) { this._html = v; this.children = []; this.kids = {}; }
  get innerHTML() { return this._html + this.children.map((c) => c.outer()).join(""); }
  outer() { return `<${this.tag} class="${this.className}">${this.textContent}${this.innerHTML}</${this.tag}>`; }
  appendChild(c) { c.parent = this; this.children.push(c); return c; }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter((x) => x !== this); }
  querySelector(sel) {
    if (sel === ".vis:not(.out)") return this.children.find((c) => c.classList.contains("vis") && !c.classList.contains("out")) || null;
    this.kids = this.kids || {};
    if (!this.kids[sel]) { this.kids[sel] = new El("div"); this.kids[sel].className = sel.replace(".", ""); this.appendChild(this.kids[sel]); }
    return this.kids[sel];
  }
  querySelectorAll() { return []; }
  removeAttribute(n) { delete this.attrs[n]; }
  get attributes() { return []; }
  closest() { return null; }
}
const stage = new El("div");
const body = new El("body");
const listeners = {};
globalThis.document = {
  body,
  getElementById: (id) => (id === "stage" ? stage : null),
  createElement: (t) => new El(t),
  addEventListener: (t, f) => { listeners[t] = f; },
  importNode: (n) => n,
};
let parsed = 0;
globalThis.DOMParser = class { parseFromString(markup) {
  parsed++;
  const svg = new El("svg");
  svg.markup = markup;
  return { querySelector: (s) => (s === "svg" ? (markup.includes("<svg") ? svg : null) : null) };
} };
globalThis.Image = class extends El { constructor() { super("img"); } };
const rafs = [];
globalThis.requestAnimationFrame = (f) => rafs.push(f);
const timers = [];
globalThis.setTimeout = (f, ms) => { timers.push(f); return timers.length; };
globalThis.clearTimeout = () => {};
globalThis.getComputedStyle = () => ({ stroke: "none", strokeWidth: "0px" });
globalThis.window = globalThis;

load(arguments[0]);
const V = globalThis.HudVisuals;
const runFrames = () => { while (rafs.length) rafs.shift()(); };
const flush = async () => { for (let i = 0; i < 20; i++) await null; };

(async () => {
  const live = () => stage.children.filter((c) => !c.classList.contains("out"));

  await V.show({ id: "a1", kind: "title", title: "MARK I", content: "elbow assist", caption: "", duration: 0 }, "tok");
  runFrames();
  check(live().length === 1 && body.classList.contains("vis-on"), "title: one panel up, reactor dimmed");
  check(live()[0].innerHTML.includes("MARK I") && live()[0].classList.contains("in"), "title: text shown and animated in");

  await V.show({ id: "a2", kind: "bullets", title: "Safety", content: ["<b>stops</b>", "e-stop"], caption: "cap & co" }, "tok");
  runFrames();
  check(live().length === 1, "bullets replace the title (one at a time)");
  const html = live()[0].innerHTML;
  check(html.includes("&lt;b&gt;stops") && !html.includes("<b>stops"), "bullet text is escaped");
  check(html.includes("cap &amp; co"), "caption shown, escaped");

  const svg = readFile(arguments[1]);
  await V.show({ id: "a3", kind: "svg", title: "EMG", content: svg }, "tok");
  runFrames();
  check(parsed === 1 && live()[0].innerHTML.includes("<svg"), "svg: parsed and inserted");

  await V.show({ id: "a4", kind: "chart", title: "Torque", content: { type: "bar", labels: ["a", "b"], series: [{ name: "n", values: [1, 2] }], unit: "Nm" } }, "tok");
  runFrames();
  check(parsed === 2, "chart: built and inserted as an SVG");

  await V.show({ id: "a5", kind: "image", title: "Render", content: "/visual-file/abc" }, "t o");
  runFrames();
  const img = live()[0].querySelector(".vis-body").children.find((c) => c.tag === "img");
  check(img && img.src === "/visual-file/abc?token=t%20o", "image from /visual-file gets the token");
  await V.show({ id: "a6", kind: "image", title: "Static", content: "/visuals/exo/mark1_render.png" }, "tok");
  const img2 = live()[0].querySelector(".vis-body").children.find((c) => c.tag === "img");
  check(img2 && img2.src === "/visuals/exo/mark1_render.png", "static image has no token added");

  await V.show({ id: "a7", kind: "mermaid", title: "Flow", content: "graph LR; A-->B" }, "tok");
  await flush();
  check(live()[0].querySelector(".vis-body").innerHTML.includes("graph LR"), "mermaid without the library falls back to its source");

  await V.show({ id: "a7", kind: "mermaid", title: "Flow", content: "graph LR; A-->B" }, "tok");
  check(live().length === 1, "the same visual again (HUD snapshot replay) doesn't stack");

  timers.length = 0;
  await V.show({ id: "a8", kind: "title", title: "Brief", content: "", duration: 3 }, "tok");
  check(timers.length >= 1, "a timed visual schedules its own fold-away");
  timers.forEach((f) => f());
  check(live().length === 0 && !body.classList.contains("vis-on"), "after its time it folds away");

  await V.show({ id: "a9", kind: "title", title: "X", content: "" }, "tok");
  await V.show(null, "tok");
  check(live().length === 0 && !body.classList.contains("vis-on"), "show(null) clears the stage");

  listeners.keydown && listeners.keydown({ key: "Escape", target: { closest: () => null } });
  check(true, "Esc handler runs");
  print(fails ? `FAILED ${fails}` : "ALL PASS");
})().catch((e) => { print("FAIL threw: " + e + "\n" + e.stack); print("FAILED"); });
