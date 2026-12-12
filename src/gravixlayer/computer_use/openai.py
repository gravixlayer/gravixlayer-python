"""OpenAI computer-use driver — the computer-use-preview tool onto the
runtime display.

Same platform mechanics as the Anthropic driver: model coordinates are
screenshot pixels, inputs carry ``coordinate_space: "screenshot"``, the
platform inverse-maps, one ``act`` round trip per step.
"""

from __future__ import annotations

from typing import Any, Dict, List

from .base import (
    DEFAULT_CAPTURE_WIDTH, b64_image, capture_size, input_action, observe_shot,
)

TOOL_TYPE = "computer_use_preview"


def map_action(act: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One computer_call action object → the input batch for one step.
    Unknown types raise — dropping an action corrupts the loop."""
    kind = act.get("type", "")
    x, y = int(act.get("x") or 0), int(act.get("y") or 0)
    if kind == "screenshot" or kind == "wait":
        ms = int((act.get("ms") or 1000)) if kind == "wait" else 1
        return [input_action("wait", ms=ms)]
    if kind == "click":
        button = (act.get("button") or "left").lower()
        if button not in ("left", "right", "middle"):
            button = "left"
        return [input_action("click", mouse={"x": x, "y": y, "button": button})]
    if kind == "double_click":
        return [input_action("click", mouse={"x": x, "y": y, "button": "left", "click_count": 2})]
    if kind == "move":
        return [input_action("move", mouse={"x": x, "y": y})]
    if kind == "scroll":
        return [input_action("scroll", mouse={
            "x": x, "y": y,
            "dx": int(act.get("scroll_x") or 0),
            "dy": int(act.get("scroll_y") or 0),
        })]
    if kind == "type":
        return [input_action("type", key={"text": act.get("text") or ""})]
    if kind == "keypress":
        keys = [str(k) for k in (act.get("keys") or [])]
        if len(keys) == 1:
            return [input_action("press", key={"key": keys[0]})]
        return [input_action("hotkey", key={"keys": keys})]
    if kind == "drag":
        path = act.get("path") or []
        if not path:
            raise ValueError("drag action carries no path")
        start, end = path[0], path[-1]
        return [input_action("drag", mouse={
            "x": int(start.get("x") or 0), "y": int(start.get("y") or 0),
            "to_x": int(end.get("x") or 0), "to_y": int(end.get("y") or 0),
        })]
    raise ValueError(f"unsupported computer-use action type '{kind}'")


def shape_result(r: Dict[str, Any]) -> Dict[str, Any]:
    return {"settled": r.get("settled"), "rev": r.get("rev"), "image": b64_image(r)}


class OpenAIComputerDriver:
    """Sync driver over a ``RuntimeDisplay``-shaped client."""

    def __init__(self, display: Any, runtime_id: str,
                 display_width: int = 1920, display_height: int = 1080,
                 capture_width: int = DEFAULT_CAPTURE_WIDTH):
        self.display = display
        self.runtime_id = runtime_id
        self.capture_width = capture_width
        self.width, self.height = capture_size(display_width, display_height, capture_width)

    @property
    def tool(self) -> Dict[str, Any]:
        """The tool schema for the responses API — environment is the
        guest's actual desktop OS family."""
        return {
            "type": TOOL_TYPE,
            "display_width": self.width,
            "display_height": self.height,
            "environment": "linux",
        }

    def execute(self, act: Dict[str, Any]) -> Dict[str, Any]:
        """Execute one computer_call action — inputs + settle + observation
        in one round trip. Returns ``{settled, rev, image}``."""
        actions = map_action(act)
        r = self.display.act(self.runtime_id, actions,
                             observe=observe_shot(self.capture_width))
        return shape_result(r)


class AsyncOpenAIComputerDriver(OpenAIComputerDriver):
    """Async variant — same schema, same mapping, async display client."""

    async def execute(self, act: Dict[str, Any]) -> Dict[str, Any]:
        actions = map_action(act)
        r = await self.display.act(self.runtime_id, actions,
                                   observe=observe_shot(self.capture_width))
        return shape_result(r)
