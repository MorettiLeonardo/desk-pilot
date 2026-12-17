#!/usr/bin/env python3
"""desk-pilot: talk or type, and Claude drives your GNOME (Wayland) desktop.

Screen: GNOME's ScreenCast D-Bus API -> PipeWire -> GStreamer (no screenshot prompts).
Input:  GNOME's RemoteDesktop D-Bus API (real mouse/keyboard events, no root, no uinput).
Brain:  Claude computer-use toolset (claude-opus-5-5).
Voice:  arecord + faster-whisper, locally.

Setup:  python3 -m venv --system-site-packages .venv && .venv/bin/pip install -r requirements.txt
        (system-site-packages: uses Ubuntu's python3-gi and GStreamer with the pipewire plugin)
Run:    .venv/bin/python desk_pilot.py          (Enter on an empty line = talk)
Check:  .venv/bin/python desk_pilot.py --selftest
Stop:   Ctrl+C in the terminal, or bind a GNOME shortcut to: pkill -INT -f desk_pilot.py
"""
import base64
import ctypes
import functools
import io
import subprocess
import sys
import tempfile
import time

import anthropic
import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gio, GLib, Gst  # noqa: E402
from PIL import Image  # noqa: E402

MODEL = "claude-opus-5-5"
EFFORT = "medium"  # "low" = faster and cheaper, "high" = more careful
MAX_EDGE = 1280  # long edge of screenshots sent to Claude; smaller = faster
MAX_STEPS = 60  # model turns per request before giving control back
WHISPER_MODEL = "base"  # "small" understands accents better, but is slower

SYSTEM = """You control the user's Linux desktop (Ubuntu, GNOME on Wayland) with the computer tools.
Each request comes with a current screenshot. Be fast: batch several actions in one turn when you can predict their result, and take a screenshot only when you need to see what happened.
Before anything hard to undo (sending a message or email, posting, deleting files, buying, submitting a form, changing system settings), stop and ask the user to confirm, saying exactly what you will do.
When the task is done, reply with one short sentence. Reply in the user's language."""

BTN = {"left": 272, "right": 273, "middle": 274}  # evdev BTN_LEFT/RIGHT/MIDDLE
CLICKS = {"left_click": ("left", 1), "right_click": ("right", 1), "middle_click": ("middle", 1),
          "double_click": ("left", 2), "triple_click": ("left", 3)}
SCROLL = {"up": (0, -1), "down": (0, 1), "left": (1, -1), "right": (1, 1)}  # (axis, sign)

# --- key names -> X keysyms, via libxkbcommon (always present on GNOME) ---
_xkb = ctypes.CDLL("libxkbcommon.so.0")
_xkb.xkb_keysym_from_name.restype = ctypes.c_uint32
_xkb.xkb_keysym_from_name.argtypes = [ctypes.c_char_p, ctypes.c_int]
_xkb.xkb_utf32_to_keysym.restype = ctypes.c_uint32
_xkb.xkb_utf32_to_keysym.argtypes = [ctypes.c_uint32]
ALIASES = {"ctrl": "Control_L", "control": "Control_L", "alt": "Alt_L", "shift": "Shift_L",
           "super": "Super_L", "meta": "Super_L", "win": "Super_L", "cmd": "Super_L",
           "enter": "Return", "esc": "Escape", "del": "Delete", "backspace": "BackSpace",
           "pageup": "Prior", "pagedown": "Next", "pgup": "Prior", "pgdn": "Next"}


def keysym(name: str) -> int:
    name = ALIASES.get(name.lower(), name)
    sym = _xkb.xkb_keysym_from_name(name.encode(), 0) or _xkb.xkb_keysym_from_name(name.encode(), 1)
    if not sym:
        raise ValueError(f"unknown key {name!r}")
    return sym


def char_keysym(ch: str) -> int:
    return {"\n": keysym("Return"), "\t": keysym("Tab")}.get(ch) or _xkb.xkb_utf32_to_keysym(ord(ch))


class Desktop:
    RD, SC = "org.gnome.Mutter.RemoteDesktop", "org.gnome.Mutter.ScreenCast"

    def __init__(self):
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        self.rd = self._call(self.RD, "/org/gnome/Mutter/RemoteDesktop", self.RD, "CreateSession")[0]
        sid = self.bus.call_sync(self.RD, self.rd, "org.freedesktop.DBus.Properties", "Get",
                                 GLib.Variant("(ss)", (self.RD + ".Session", "SessionId")),
                                 None, Gio.DBusCallFlags.NONE, -1, None)[0]
        sc = self._call(self.SC, "/org/gnome/Mutter/ScreenCast", self.SC, "CreateSession",
                        GLib.Variant("(a{sv})", ({"remote-desktop-session-id": GLib.Variant("s", sid)},)))[0]
        # ponytail: primary monitor only; pass a connector name instead of "" for multi-monitor
        self.stream = self._call(self.SC, sc, self.SC + ".Session", "RecordMonitor",
                                 GLib.Variant("(sa{sv})", ("", {"cursor-mode": GLib.Variant("u", 1)})))[0]
        node = []
        self.bus.signal_subscribe(self.SC, self.SC + ".Stream", "PipeWireStreamAdded", self.stream, None,
                                  Gio.DBusSignalFlags.NONE, lambda *a: node.append(a[5][0]))
        self._call(self.RD, self.rd, self.RD + ".Session", "Start")
        ctx, deadline = GLib.MainContext.default(), time.time() + 10
        while not node and time.time() < deadline:
            ctx.iteration(False) or time.sleep(0.01)
        if not node:
            raise RuntimeError("GNOME did not start the screen stream")

        Gst.init(None)
        self.pipe = Gst.parse_launch(
            f"pipewiresrc path={node[0]} always-copy=true ! videoconvert ! video/x-raw,format=RGBx"
            " ! appsink name=sink max-buffers=1 drop=true sync=false")
        self.sink = self.pipe.get_by_name("sink")
        self.pipe.set_state(Gst.State.PLAYING)
        self.frame = None
        self.full()  # wait for the first frame, sets self.scale
        self.pos = (0, 0)

    def _call(self, name, path, iface, method, args=None):
        return self.bus.call_sync(name, path, iface, method, args, None, Gio.DBusCallFlags.NONE, -1, None)

    def _rd(self, method, sig, *args):
        self._call(self.RD, self.rd, self.RD + ".Session", method, GLib.Variant(sig, args))

    # --- screen ---
    def full(self) -> Image.Image:
        """Newest full-resolution frame. GNOME only sends frames when the screen changes."""
        sample = self.sink.emit("try-pull-sample", 0 if self.frame else 10 * Gst.SECOND)
        if sample:
            s = sample.get_caps().get_structure(0)
            w, h = s.get_value("width"), s.get_value("height")
            buf = sample.get_buffer()
            ok, info = buf.map(Gst.MapFlags.READ)
            self.frame = Image.frombuffer("RGBX", (w, h), bytes(info.data), "raw", "RGBX", 0, 1).convert("RGB")
            buf.unmap(info)
            self.scale = min(1.0, MAX_EDGE / max(w, h))
        if self.frame is None:
            raise RuntimeError("no frame from the screen stream")
        return self.frame

    def _jpeg(self, im):
        b = io.BytesIO()
        im.save(b, "JPEG", quality=85)
        return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                            "data": base64.b64encode(b.getvalue()).decode()}}

    def shot(self):
        time.sleep(0.3)  # let the UI settle after the last action
        im = self.full()
        return self._jpeg(im.resize((round(im.width * self.scale), round(im.height * self.scale))))

    def zoom(self, region):
        im = self.full()
        crop = im.crop(tuple(round(v / self.scale) for v in region))
        crop.thumbnail((round(im.width * self.scale), round(im.height * self.scale)))
        return self._jpeg(crop)

    # --- input (coordinates are in screenshot pixels) ---
    def move(self, x, y):
        # ponytail: assumes monitor scale 1; on HiDPI, divide by the GNOME scale factor too
        self.pos = (x, y)
        self._rd("NotifyPointerMotionAbsolute", "(sdd)", self.stream, x / self.scale, y / self.scale)

    def button(self, name, pressed):
        self._rd("NotifyPointerButton", "(ib)", BTN[name], pressed)

    def key(self, sym, pressed):
        self._rd("NotifyKeyboardKeysym", "(ub)", sym, pressed)

    def press(self, combo, hold=0.0):
        syms = [keysym(k) for k in combo.split("+")]
        for s in syms:
            self.key(s, True)
        time.sleep(hold)
        for s in reversed(syms):
            self.key(s, False)

    def act(self, name, inp):
        """Run one computer-toolset member. Returns tool_result content."""
        if name == "screenshot":
            return [self.shot()]
        if name == "zoom":
            return [self.zoom(inp["region"])]
        if name == "wait":
            time.sleep(min(float(inp.get("duration", 1)), 300))
            return "OK"
        if name == "cursor_position":
            return f"X={self.pos[0]}, Y={self.pos[1]}"
        if name == "type":
            for ch in inp["text"]:
                sym = char_keysym(ch)
                self.key(sym, True)
                self.key(sym, False)
            return "OK"
        if name == "key":
            for _ in range(int(inp.get("repeat", 1))):
                self.press(inp["text"])
            return "OK"
        if name == "hold_key":
            self.press(inp["text"], hold=min(float(inp["duration"]), 300))
            return "OK"

        if "start_coordinate" in inp:
            self.move(*inp["start_coordinate"])
        elif "coordinate" in inp:
            self.move(*inp["coordinate"])
        mods = [keysym(k) for k in inp["text"].split("+")] if inp.get("text") else []
        for m in mods:
            self.key(m, True)
        try:
            if name in CLICKS:
                btn, n = CLICKS[name]
                for _ in range(n):
                    self.button(btn, True)
                    self.button(btn, False)
                    time.sleep(0.05)
            elif name == "left_click_drag":
                self.button("left", True)
                (x0, y0), (x1, y1) = inp["start_coordinate"], inp["coordinate"]
                for i in range(1, 11):  # move in steps so apps see a drag, not a jump
                    self.move(x0 + (x1 - x0) * i / 10, y0 + (y1 - y0) * i / 10)
                    time.sleep(0.02)
                self.button("left", False)
            elif name in ("left_mouse_down", "left_mouse_up"):
                self.button("left", name == "left_mouse_down")
            elif name == "scroll":
                axis, sign = SCROLL[inp["scroll_direction"]]
                self._rd("NotifyPointerAxisDiscrete", "(ui)", axis, sign * int(inp["scroll_amount"]))
            elif name != "mouse_move":
                raise ValueError(f"unsupported action {name}")
        finally:
            for m in reversed(mods):
                self.key(m, False)
        return "OK"


@functools.cache
def whisper():
    from faster_whisper import WhisperModel
    return WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")


def listen() -> str:
    with tempfile.NamedTemporaryFile(suffix=".wav") as f:
        rec = subprocess.Popen(["arecord", "-q", "-f", "S16_LE", "-r", "16000", "-c", "1", f.name])
        input("  listening... press Enter to stop ")
        rec.terminate()
        rec.wait()
        segments, _ = whisper().transcribe(f.name)
        return " ".join(s.text for s in segments).strip()


def run(client, desk, messages):
    for _ in range(MAX_STEPS):
        r = client.beta.messages.create(
            model=MODEL, max_tokens=16000, system=SYSTEM, messages=messages,
            tools=[{"type": "computer_toolset_20260801"}],
            thinking={"type": "adaptive", "display": "updates"},  # short progress notes
            output_config={"effort": EFFORT},
            cache_control={"type": "ephemeral"},  # re-sent history is billed at cache price
            fallbacks="default",  # if a safety classifier declines, retry on a fallback model
            betas=["server-side-fallback-2026-07-01", "thinking-display-updates-2026-08-18"],
        )
        if r.stop_reason == "refusal":
            messages.clear()
            print("claude: (declined this request; conversation reset)")
            return
        messages.append({"role": "assistant", "content": r.content})

        results, failed = [], False
        for b in r.content:
            if b.type == "thinking" and b.thinking:
                print(f"  · {b.thinking}")
            elif b.type == "text" and b.text:
                print(f"claude: {b.text}")
            elif b.type == "tool_use":
                res = {"type": "tool_result", "tool_use_id": b.id, "toolset_name": b.toolset_name or "computer"}
                if failed:
                    res |= {"content": "Not executed: an earlier computer action in this turn failed.", "is_error": True}
                else:
                    try:
                        print(f"  > {b.name} {b.input or ''}")
                        res["content"] = desk.act(b.name, b.input)
                    except Exception as e:
                        res |= {"content": f"Error: {e}", "is_error": True}
                        failed = True
                results.append(res)
        if not results:  # finished, or asking the user something
            return
        messages.append({"role": "user", "content": results})
    print(f"claude: (stopped after {MAX_STEPS} steps)")


def selftest():
    assert keysym("Return") == 0xFF0D and keysym("enter") == 0xFF0D
    assert keysym("ctrl") == 0xFFE3 and keysym("a") == 0x61 and keysym("A") == 0x41
    assert char_keysym("é") == 0xE9 and char_keysym("\n") == 0xFF0D
    desk = Desktop()
    im = desk.full()
    assert im.width > 100 and im.height > 100
    shot = desk.shot()
    assert base64.b64decode(shot["source"]["data"])[:2] == b"\xff\xd8"
    print(f"ok: screen {im.width}x{im.height}, Claude sees it at scale {desk.scale:.2f}")


def main():
    if "--selftest" in sys.argv:
        return selftest()
    desk, client, messages = Desktop(), anthropic.Anthropic(), []
    print("desk-pilot ready. Type a request, or press Enter on an empty line to talk.")
    print("/new starts a fresh conversation. Ctrl+C stops Claude mid-task; Ctrl+D quits.")
    while True:
        try:
            text = input("\nyou> ").strip()
            if not text:
                text = listen()
                print(f"you said: {text}")
        except (EOFError, KeyboardInterrupt):
            break
        if text == "/new":
            messages.clear()
            continue
        if not text:
            continue
        messages.append({"role": "user", "content": [{"type": "text", "text": text}, desk.shot()]})
        try:
            run(client, desk, messages)
        except KeyboardInterrupt:
            messages.clear()  # history may end mid tool call; start clean
            print("\nstopped (conversation reset)")
        except anthropic.APIError as e:
            messages.clear()
            print(f"API error: {e}")


if __name__ == "__main__":
    main()
