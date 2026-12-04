// Runs in JavaScriptCore (macOS's built-in `jsc`), called from tests/test_visuals.py.
// argv: [path to static/visuals.js, path to static/index.html]
let fails = 0;
function check(ok, what) { print((ok ? "PASS " : "FAIL ") + what); if (!ok) fails++; }

load(arguments[0]);
const V = globalThis.HudVisuals;
check(typeof V === "object" && typeof V.show === "function", "visuals.js defines HudVisuals without a DOM");
check(V.niceMax(46.6) === 50 && V.niceMax(18) === 20 && V.niceMax(0.7) === 1 && V.niceMax(0) === 1, "niceMax rounds axis tops");
check(V.esc('<b a="1">&') === "&lt;b a=&quot;1&quot;&gt;&amp;", "esc escapes HTML");

const bar = V.buildChart({ type: "bar", labels: ["15 lb", "20 lb"], series: [{ name: "need", values: [24.5, 31.9] }, { name: "assist", values: [18, 18] }], unit: "Nm", y_label: "Torque" });
check(bar.startsWith("<svg") && bar.endsWith("</svg>"), "bar chart is one SVG");
check((bar.match(/class="bar"/g) || []).length === 4, "bar chart has one bar per value (4)");
check(bar.includes("Torque (Nm)") && bar.includes("15 lb") && bar.includes("assist"), "bar chart has axis label, x labels and legend");
const line = V.buildChart({ type: "line", labels: ["a", "b", "c"], series: [{ name: "", values: [1, 2, 3] }] });
check(line.includes("<polyline") && (line.match(/class="dot"/g) || []).length === 3, "line chart draws a polyline and 3 dots");
const evil = V.buildChart({ type: "bar", labels: ["<script>x</script>"], series: [{ name: "<img onerror=1>", values: [1] }] });
check(!evil.includes("<script>") && !evil.includes("<img"), "chart labels are escaped");

// Every inline <script> in the HUD page must at least compile.
const html = readFile(arguments[1]);
const blocks = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]);
let compiled = 0;
for (const b of blocks) { try { new Function(b); compiled++; } catch (e) { print("  syntax: " + e); } }
check(blocks.length > 0 && compiled === blocks.length, `HUD page inline scripts compile (${compiled}/${blocks.length})`);
try { new Function(readFile(arguments[0])); check(true, "visuals.js compiles"); } catch (e) { check(false, "visuals.js compiles: " + e); }

print(fails ? `FAILED ${fails}` : "ALL PASS");
