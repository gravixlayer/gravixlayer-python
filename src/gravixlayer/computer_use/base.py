"""Shared machinery for computer-use drivers.

A driver adapts a model provider's computer-use tool schema onto the
runtime display surface. Two facts shape the design:

- The model thinks in screenshot pixels. The platform inverse-maps them:
  every input the driver sends carries ``coordinate_space: "screenshot"``
  and the guest maps coordinates back through the capture transform —
  the driver never scales anything itself.
- One agent step is one round trip: actions + settle + observation ride
  a single ``act`` call, which is what the primitive exists for.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

# Capture geometry is fixed per session — the model's coordinate frame
# must not drift between turns. 1280px wide keeps screenshots inside the
# token budgets vision models price images at while leaving UI text
# legible; height follows the display aspect.
DEFAULT_CAPTURE_WIDTH = 1280


def scale_pct_for(display_width: int, capture_width: int = DEFAULT_CAPTURE_WIDTH) -> int:
    """The scale_pct yielding ~capture_width pixels for a display of
    display_width — floor at 1 so narrow displays never upscale."""
    if display_width <= 0:
        return 100
    pct = int(capture_width * 100 / display_width)
    return max(1, min(100, pct))


def capture_size(display_width: int, display_height: int,
                 capture_width: int = DEFAULT_CAPTURE_WIDTH) -> tuple[int, int]:
    """The pixel dimensions the model will see, given the scaling above —
    reported in the tool schema so the model's frame matches reality."""
    pct = scale_pct_for(display_width, capture_width)
    w = max(1, display_width * pct // 100)
    h = max(1, display_height * pct // 100)
    return w, h


def input_action(kind: str, mouse: Optional[Dict[str, Any]] = None,
                 key: Optional[Dict[str, Any]] = None,
                 ms: int = 0) -> Dict[str, Any]:
    """One input body in the act-batch shape — nested mouse/key,
    coordinate_space screenshot on anything positional."""
    a: Dict[str, Any] = {"kind": kind}
    if mouse is not None:
        a["mouse"] = mouse
    if key is not None:
        a["key"] = key
    if ms:
        a["ms"] = ms
    if mouse is not None:
        a["coordinate_space"] = "screenshot"
    return a


def observe_shot(capture_width: int = DEFAULT_CAPTURE_WIDTH) -> Dict[str, Any]:
    """The observation options for one step — png (lossless: JPEG
    artifacts measurably degrade OCR of UI text) scaled to the session's
    capture width."""
    return {"format": "png", "max_width": capture_width}


def b64_image(result: Dict[str, Any]) -> Optional[str]:
    """The base64 payload out of an act/screenshot reply, if one rode in."""
    shot = result.get("screenshot") or {}
    data = shot.get("data") or shot.get("png") or ""
    return data if isinstance(data, str) and data else None


def key_name(text: str) -> str:
    """Normalize a model's key name onto the X11 keysym form the display
    input expects — providers emit 'Return'/'enter'/'ENTER' variants."""
    aliases = {
        "enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape",
        "tab": "Tab", "space": "space", "backspace": "BackSpace", "delete": "Delete",
        "up": "Up", "down": "Down", "left": "Left", "right": "Right",
        "home": "Home", "end": "End", "pageup": "Page_Up", "page_up": "Page_Up",
        "pagedown": "Page_Down", "page_down": "Page_Down",
    }
    return aliases.get(text.lower(), text)


def split_chord(text: str) -> List[str]:
    """'ctrl+l' / 'ctrl+shift+t' → the keys list the input expects."""
    parts = [p.strip() for p in re.split(r"\+", text) if p.strip()]
    return [key_name(p) for p in parts]
