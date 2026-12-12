"""Wire-shape tests for the computer-use drivers — the mapping from
model-native actions onto act batches, verified against a recording
fake display client. No network: the driver contract is pure mapping."""

import pytest

from gravixlayer.computer_use import (
    AnthropicComputerDriver, OpenAIComputerDriver,
)
from gravixlayer.computer_use.base import capture_size, scale_pct_for, split_chord


class FakeDisplay:
    """Records act calls; replies with a fixed observation."""

    def __init__(self):
        self.calls = []

    def act(self, runtime_id, actions, settle_ms=0, timeout_ms=0, observe=None, a11y=None):
        self.calls.append({"runtime_id": runtime_id, "actions": actions, "observe": observe})
        return {"settled": True, "rev": 7, "screenshot": {"data": "UE5H", "format": "png", "rev": 7}}


@pytest.fixture
def display():
    return FakeDisplay()


class TestCaptureGeometry:
    def test_scale_pct_never_upscales(self):
        assert scale_pct_for(1920, 1280) == 66
        assert scale_pct_for(1024, 1280) == 100
        assert scale_pct_for(100, 1280) == 100

    def test_capture_size_matches_schema(self):
        w, h = capture_size(1920, 1080, 1280)
        assert w <= 1280
        assert abs(w / h - 1920 / 1080) < 0.05

    def test_tool_schema_geometry_is_capture_frame(self, display):
        d = AnthropicComputerDriver(display, "rt", 1920, 1080)
        assert d.tool["display_width_px"] == d.width
        assert d.tool["display_height_px"] == d.height
        assert d.tool["type"] == "computer_20250124"


class TestAnthropicMapping:
    def test_click_carries_screenshot_space(self, display):
        d = AnthropicComputerDriver(display, "rt")
        r = d.execute("left_click", coordinate=[100, 200])
        call = display.calls[-1]
        a = call["actions"][0]
        assert a["kind"] == "click"
        assert a["mouse"] == {"x": 100, "y": 200, "button": "left"}
        assert a["coordinate_space"] == "screenshot"
        assert r["image"] == "UE5H"

    def test_observe_scales_to_capture_width(self, display):
        d = AnthropicComputerDriver(display, "rt", capture_width=1280)
        d.execute("screenshot")
        assert display.calls[-1]["observe"]["max_width"] == 1280
        assert display.calls[-1]["observe"]["format"] == "png"

    def test_type_and_key(self, display):
        d = AnthropicComputerDriver(display, "rt")
        d.execute("type", text="hello")
        assert display.calls[-1]["actions"][0]["key"]["text"] == "hello"
        d.execute("key", text="ctrl+l")
        assert display.calls[-1]["actions"][0]["kind"] == "hotkey"
        keys = display.calls[-1]["actions"][0]["key"]["keys"]
        assert keys == ["ctrl", "l"]
        d.execute("key", text="Return")
        assert display.calls[-1]["actions"][0]["kind"] == "press"
        assert display.calls[-1]["actions"][0]["key"]["key"] == "Return"

    def test_chord_normalizes_aliases(self):
        assert split_chord("ctrl+enter") == ["ctrl", "Return"]

    def test_drag_uses_start_and_end(self, display):
        d = AnthropicComputerDriver(display, "rt")
        d.execute("left_click_drag", coordinate=[300, 400], start_coordinate=[100, 200])
        m = display.calls[-1]["actions"][0]["mouse"]
        assert (m["x"], m["y"], m["to_x"], m["to_y"]) == (100, 200, 300, 400)

    def test_scroll_direction_sign(self, display):
        d = AnthropicComputerDriver(display, "rt")
        d.execute("scroll", coordinate=[1, 1], scroll_direction="up", scroll_amount=2)
        assert display.calls[-1]["actions"][0]["mouse"]["dy"] == -240
        d.execute("scroll", coordinate=[1, 1], scroll_direction="down", scroll_amount=2)
        assert display.calls[-1]["actions"][0]["mouse"]["dy"] == 240

    def test_unknown_action_raises(self, display):
        d = AnthropicComputerDriver(display, "rt")
        with pytest.raises(ValueError):
            d.execute("levitate", coordinate=[0, 0])

    def test_click_counts(self, display):
        d = AnthropicComputerDriver(display, "rt")
        d.execute("double_click", coordinate=[5, 5])
        assert display.calls[-1]["actions"][0]["mouse"]["click_count"] == 2
        d.execute("triple_click", coordinate=[5, 5])
        assert display.calls[-1]["actions"][0]["mouse"]["click_count"] == 3


class TestOpenAIMapping:
    def test_tool_schema(self, display):
        d = OpenAIComputerDriver(display, "rt", 1920, 1080)
        assert d.tool["type"] == "computer_use_preview"
        assert d.tool["environment"] == "linux"
        assert d.tool["display_width"] == d.width

    def test_click_button_whitelist(self, display):
        d = OpenAIComputerDriver(display, "rt")
        d.execute({"type": "click", "x": 3, "y": 4, "button": "right"})
        assert display.calls[-1]["actions"][0]["mouse"]["button"] == "right"
        d.execute({"type": "click", "x": 3, "y": 4, "button": "bogus"})
        assert display.calls[-1]["actions"][0]["mouse"]["button"] == "left"

    def test_keypress_joins_keys(self, display):
        d = OpenAIComputerDriver(display, "rt")
        d.execute({"type": "keypress", "keys": ["CTRL", "L"]})
        assert display.calls[-1]["actions"][0]["kind"] == "hotkey"
        k = display.calls[-1]["actions"][0]["key"]
        assert k["keys"] == ["CTRL", "L"]
        d.execute({"type": "keypress", "keys": ["Return"]})
        assert display.calls[-1]["actions"][0]["kind"] == "press"

    def test_drag_path_endpoints(self, display):
        d = OpenAIComputerDriver(display, "rt")
        d.execute({"type": "drag", "path": [{"x": 1, "y": 2}, {"x": 5, "y": 6}, {"x": 9, "y": 10}]})
        m = display.calls[-1]["actions"][0]["mouse"]
        assert (m["x"], m["y"], m["to_x"], m["to_y"]) == (1, 2, 9, 10)

    def test_drag_without_path_raises(self, display):
        d = OpenAIComputerDriver(display, "rt")
        with pytest.raises(ValueError):
            d.execute({"type": "drag", "path": []})

    def test_unknown_type_raises(self, display):
        d = OpenAIComputerDriver(display, "rt")
        with pytest.raises(ValueError):
            d.execute({"type": "teleport"})
