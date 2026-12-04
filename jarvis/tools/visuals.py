"""HUD visuals tools: put diagrams, charts, images and bullet cards on the HUD while explaining,
and play scripted presentations (a visual per spoken line). See jarvis/hud/visuals.py."""
from __future__ import annotations

from ..hud import visuals
from .registry import tool


@tool("Show a visual on the HUD (an Iron Man style panel over the reactor) to go with what you're saying. "
      "Use it when explaining something visual: a diagram, a chart, a part render, a parts list. "
      "Kinds: 'title' (content = subtitle), 'bullets' (content = lines separated by \\n, max 8), "
      "'svg' (content = SVG markup or a file like visuals/exo/emg_flow.svg), "
      "'mermaid' (content = Mermaid diagram source), "
      "'chart' (content = JSON: {\"type\":\"bar\" or \"line\",\"labels\":[...],\"series\":[{\"name\":..,\"values\":[...]}],\"unit\":\"Nm\"}), "
      "'image' (content = a file path inside an allowed folder, e.g. a 3D render in ~/jarvis-nightshift/projects/exoskeleton). "
      "One visual at a time; a new one replaces the old.",
      {"kind": {"type": "string", "enum": list(visuals.KINDS)},
       "title": {"type": "string", "description": "Short panel title, e.g. 'EMG signal path'"},
       "content": {"type": "string", "description": "What to show (see kinds)"},
       "caption": {"type": "string", "description": "One-line caption under the visual, or empty"},
       "seconds": {"type": "number", "description": "Hide after this many seconds; 0 = stay until replaced or hidden"}})
def show_visual(kind: str, title: str, content: str, caption: str, seconds: float) -> str:
    try:
        v = visuals.show(kind, title, content, caption, seconds)
    except (ValueError, TypeError) as e:
        return f"Couldn't show that: {e}"
    return f"Showing a {v['kind']} visual{': ' + v['title'] if v['title'] else ''} on the HUD."


@tool("Clear the visual from the HUD.", {})
def hide_visual() -> str:
    visuals.hide()
    return "Cleared the HUD visual."


@tool("Play a scripted HUD presentation: for each beat, show its visual and speak its line in step, so an "
      "explainer can be filmed in one take. Only when the user asks for it (e.g. 'present the exoskeleton "
      "explainer', 'run the Mark I script'). Use name='list' to see the available sheets. "
      "This speaks the whole script itself; afterwards say only a short closing line.",
      {"name": {"type": "string", "description": "Sheet name, e.g. 'exo_explainer', or 'list'"}})
def present_visuals(name: str) -> str:
    if name.strip().lower() in ("", "list"):
        sheets = visuals.list_sheets()
        return "Sheets: " + (", ".join(sheets) if sheets else "none yet")
    try:
        return visuals.present(name)
    except ValueError as e:
        return f"Couldn't present that: {e}"
