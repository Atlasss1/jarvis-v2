"""Small native helpers, compiled on first use with the Xcode command line tools (`xcode-select --install`)."""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
BIN = HERE.parents[1] / "data" / "bin"


def build(name: str = "jarvis_audio") -> Path:
    """Compile jarvis/native/<name>.swift to data/bin/<name with dashes>, if it's missing or out of date."""
    src = HERE / f"{name}.swift"
    out = BIN / name.replace("_", "-")
    if out.exists() and out.stat().st_mtime >= src.stat().st_mtime:
        return out
    BIN.mkdir(parents=True, exist_ok=True)
    print(f"Building {out.name} (one time, about 20 seconds)…", flush=True)
    cache = Path(tempfile.gettempdir()) / "jarvis-swift-cache"
    env = {**os.environ, "CLANG_MODULE_CACHE_PATH": str(cache)}
    p = subprocess.run(["swiftc", "-O", "-module-cache-path", str(cache), "-o", str(out), str(src)],
                       capture_output=True, text=True, env=env, timeout=300)
    if p.returncode != 0 or not out.exists():
        errors = "\n".join(line for line in (p.stderr or "").splitlines() if "error" in line)[-1500:]
        raise RuntimeError(f"Couldn't compile {src.name}. Is Xcode's command line tools installed "
                           f"(xcode-select --install)?\n{errors}")
    return out
