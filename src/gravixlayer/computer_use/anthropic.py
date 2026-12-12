"""Anthropic computer-use driver — the model's computer tool onto the
runtime display.

The tool schema matches the provider's computer-use contract: the model
emits actions in screenshot pixels, the driver forwards them with
``coordinate_space: "screenshot"`` and the platform inverse-maps — one
``act`` round trip per step, pixels back in the same call.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .base import (
    DEFAULT_CAPTURE_WIDTH, b64_image, capture_size, input_action,
    observe_shot, split_chord,
)

# The provider's tool type token for the schema version this driver
# implements — batched actions, scroll_direction, wait, cursor_position.
TOOL_TYPE = "computer_20250124"


def map_action(action: str, coordinate: Optional[List[int]] = None,
               start_coordinate: Optional[List[int]] = None,
               text: Optional[str] = None, scroll_direction: Optional[str] = None,
               scroll_amount: Optional[int] = None, duration: Optional[float] = None,
               **_: Any) -> List[Dict[str, Any]]:
    """One provider action → the input batch for one ``act`` step.
    Unknown actions raise rather than silently no-op: a driver that
    drops actions corrupts the loop's state machine."""
    xy = coordinate or [0, 0]
    x, y = int(xy[0]), int(xy[1])
    if action == "screenshot" or action == "cursor_position":
        # A zero-effect input still rides the full step — settle plus
        # observation — so the reply carries fresh pixels either way.
        return [input_action("wait", ms=1)]
    if action == "left_click":
        return [input_action("click", mouse={"x": x, "y": y, "button": "left"})]
    if action == "right_click":
        return [input_action("click", mouse={"x": x, "y": y, "button": "right"})]
    if action == "middle_click":
        return [input_action("click", mouse={"x": x, "y": y, "button": "middle"})]
    if action == "double_click":
        return [input_action("click", mouse={"x": x, "y": y, "button": "left", "click_count": 2})]
    if action == "triple_click":
        return [input_action("click", mouse={"x": x, "y": y, "button": "left", "click_count": 3})]
    if action == "mouse_move":
        return [input_action("move", mouse={"x": x, "y": y})]
    if action == "left_click_drag":
        sxy = start_coordinate or [x, y]
        return [input_action("drag", mouse={
            "x": int(sxy[0]), "y": int(sxy[1]), "to_x": x, "to_y": y,
        })]
    if action == "type":
        return [input_action("type", key={"text": text or ""})]
    if action == "key":
        keys = split_chord(text or "")
        if len(keys) == 1:
            return [input_action("press", key={"key": keys[0]})]
        return [input_action("hotkey", key={"keys": keys})]
    if action == "scroll":
        amount = int(scroll_amount or 3)
        direction = (scroll_direction or "down").lower()
        dy = amount * 120 * (1 if direction == "down" else -1 if direction == "up" else 0)
        dx = amount * 120 * (1 if direction == "right" else -1 if direction == "left" else 0)
        return [input_action("scroll", mouse={"x": x, "y": y, "dx": dx, "dy": dy})]
    if action == "wait":
        return [input_action("wait", ms=int((duration or 1) * 1000))]
    raise ValueError(f"unsupported computer-use action '{action}'")


def shape_result(r: Dict[str, Any]) -> Dict[str, Any]:
    """The driver result shape — image feeds the tool result's image block."""
    return {"settled": r.get("settled"), "rev": r.get("rev"), "image": b64_image(r)}


class AnthropicComputerDriver:
    """Sync driver over a ``RuntimeDisplay``-shaped client.

    ``display`` is the SDK's display resource (or bound desktop handle);
    ``runtime_id`` the target runtime. ``display_width``/``display_height``
    are the live framebuffer geometry — the capture is scaled down to the
    session width and the scaled size is what the tool schema advertises.
    """

    def __init__(self, display: Any, runtime_id: str,
                 display_width: int = 1920, display_height: int = 1080,
                 capture_width: int = DEFAULT_CAPTURE_WIDTH):
        self.display = display
        self.runtime_id = runtime_id
        self.capture_width = capture_width
        self.width, self.height = capture_size(display_width, display_height, capture_width)

    @property
    def tool(self) -> Dict[str, Any]:
        """The tool schema to register with the provider — geometry is the
        capture frame the model will actually see."""
        return {
            "type": TOOL_TYPE,
            "name": "computer",
            "display_width_px": self.width,
            "display_height_px": self.height,
        }

    def execute(self, action: str, **kwargs: Any) -> Dict[str, Any]:
        """Execute one provider action — inputs + settle + observation in
        one round trip. Returns ``{settled, rev, image}`` with base64 png."""
        actions = map_action(action, **kwargs)
        r = self.display.act(self.runtime_id, actions,
                             observe=observe_shot(self.capture_width))
        return shape_result(r)


class AsyncAnthropicComputerDriver(AnthropicComputerDriver):
    """Async variant — same schema, same mapping, async display client."""

    async def execute(self, action: str, **kwargs: Any) -> Dict[str, Any]:
        actions = map_action(action, **kwargs)
        r = await self.display.act(self.runtime_id, actions,
                                   observe=observe_shot(self.capture_width))
        return shape_result(r)
