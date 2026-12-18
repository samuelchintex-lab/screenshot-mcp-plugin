#!/usr/bin/env python3
"""Read-only Local Screenshot MCP Server (Stdio, macOS & Linux GNOME Wayland).

Captures read-only screenshots and returns PNG ImageContent over MCP stdio:
- macOS: Built-in `/usr/sbin/screencapture` (zero external Python dependencies).
  Temp PNG files are written inside a 0700 temp directory and unlinked immediately.
- Linux (GNOME Wayland): Strictly in-memory via
  `org.freedesktop.portal.ScreenCast (v5) -> PipeWire -> GStreamer -> PNG bytes`.
  Persists only the opaque XDG Portal `restore_token` (0600) so GNOME prompts once.

Design guarantees:
- Exposes a single read-only tool: `take_screenshot`.
- Explicit MCP read-only annotations (readOnlyHint=True, destructiveHint=False,
  idempotentHint=True, openWorldHint=False).
- No keyboard, mouse, or UI input capabilities.
"""

from __future__ import annotations

import base64
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

DATA_DIR = Path(__file__).resolve().parent
TOKEN_FILE = Path(os.environ.get("SCREENSHOT_TOKEN_FILE", str(DATA_DIR / "restore_token")))

# Linux XDG ScreenCast Portal constants
PORTAL_BUS_NAME = "org.freedesktop.portal.Desktop"
PORTAL_OBJECT_PATH = "/org/freedesktop/portal/desktop"
SCREENCAST_IFACE = "org.freedesktop.portal.ScreenCast"
REQUEST_IFACE = "org.freedesktop.portal.Request"
SESSION_IFACE = "org.freedesktop.portal.Session"

# 1 = MONITOR, 2 = WINDOW, 3 = MONITOR | WINDOW
SOURCE_TYPES = int(os.environ.get("SCREENSHOT_SOURCE_TYPES", "1"))
PORTAL_START_TIMEOUT_S = int(os.environ.get("SCREENSHOT_PORTAL_TIMEOUT", "120"))
FRAME_CAPTURE_TIMEOUT_S = float(os.environ.get("SCREENSHOT_FRAME_TIMEOUT", "10.0"))
MACOS_CAPTURE_TIMEOUT_S = float(os.environ.get("SCREENSHOT_MACOS_TIMEOUT", "15.0"))
MACOS_MAX_DISPLAYS = int(os.environ.get("SCREENSHOT_MAX_DISPLAYS", "16"))

TOOLS: list[dict[str, Any]] = [
    {
        "name": "take_screenshot",
        "description": (
            "Capture a read-only screenshot on macOS (via built-in screencapture) or Linux GNOME Wayland "
            "(in memory via XDG ScreenCast + PipeWire) and return PNG ImageContent "
            "(0 = all monitors, 1 = primary/first monitor). "
            "On first run, grant Screen Recording (macOS) or GNOME Screen Share (Linux) permission."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "monitor": {
                    "type": "integer",
                    "default": 1,
                    "minimum": 0,
                    "description": "Monitor index to capture: 0 = all monitors, 1 = primary/first monitor.",
                },
                "include_cursor": {
                    "type": "boolean",
                    "default": False,
                    "description": "Whether to embed the mouse cursor in the screenshot (default: false).",
                },
            },
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    }
]


# ---------- Shared Helpers ----------

def _stitch_pngs(frames: list[tuple[bytes, tuple[int, int] | None]]) -> bytes:
    """Stitch multiple monitor PNG images in memory according to their positions."""
    from PIL import Image  # type: ignore[import-not-found]

    decoded: list[tuple[Any, tuple[int, int] | None]] = []
    for png_bytes, pos in frames:
        img = Image.open(io.BytesIO(png_bytes))
        img.load()
        decoded.append((img, pos))

    coords: list[tuple[int, int]] = []
    cursor_x = 0
    for img, pos in decoded:
        if pos is not None and len(pos) == 2:
            coords.append((int(pos[0]), int(pos[1])))
        else:
            coords.append((cursor_x, 0))
            cursor_x += img.width

    min_x = min(x for x, _ in coords)
    min_y = min(y for _, y in coords)
    max_x = max(x + img.width for (img, _), (x, _) in zip(decoded, coords))
    max_y = max(y + img.height for (img, _), (_, y) in zip(decoded, coords))

    canvas = Image.new("RGBA", (max_x - min_x, max_y - min_y), (0, 0, 0, 255))
    for (img, _), (x, y) in zip(decoded, coords):
        canvas.paste(img, (x - min_x, y - min_y))

    out = io.BytesIO()
    canvas.save(out, format="PNG")
    return out.getvalue()


# ---------- macOS Backend (/usr/sbin/screencapture) ----------

def _capture_macos_display(display_idx: int, include_cursor: bool, tmp_dir: str) -> bytes | None:
    """Capture a single 1-based macOS display via /usr/sbin/screencapture.

    Returns PNG bytes on success, or None if the display index does not exist.
    Raises RuntimeError if screencapture itself fails unexpectedly (e.g. permission denied).
    """
    out_path = os.path.join(tmp_dir, f"display_{display_idx}_{uuid.uuid4().hex[:8]}.png")
    cmd = ["/usr/sbin/screencapture", "-x", "-t", "png"]
    if include_cursor:
        cmd.append("-C")
    cmd.extend(["-D", str(display_idx), out_path])

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=MACOS_CAPTURE_TIMEOUT_S,
            check=False,
        )
        if not os.path.exists(out_path):
            if proc.returncode != 0:
                stderr = (proc.stderr or "").strip()
                # Non-existent display index on macOS exits non-zero or produces no file.
                if display_idx > 1 and ("invalid display" in stderr.lower() or not stderr):
                    return None
                if stderr:
                    raise RuntimeError(f"screencapture failed (exit {proc.returncode}): {stderr}")
            return None

        data = Path(out_path).read_bytes()
        if not data or not data.startswith(PNG_SIGNATURE):
            return None
        return data
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(
            f"Timed out after {MACOS_CAPTURE_TIMEOUT_S}s waiting for macOS screencapture."
        ) from exc
    finally:
        try:
            os.unlink(out_path)
        except OSError:
            pass


def _capture_macos(monitor: int, include_cursor: bool) -> list[bytes]:
    """Capture screenshot(s) on macOS using built-in /usr/sbin/screencapture."""
    if not os.path.exists("/usr/sbin/screencapture"):
        raise RuntimeError("macOS /usr/sbin/screencapture was not found.")

    perm_hint = (
        "Ensure Screen Recording permission is granted to Antigravity (or your terminal) in "
        "System Settings -> Privacy & Security -> Screen & System Audio Recording, then restart the app."
    )

    with tempfile.TemporaryDirectory(prefix="screenshot_mcp_") as tmp_dir:
        os.chmod(tmp_dir, 0o700)

        if monitor >= 1:
            png = _capture_macos_display(monitor, include_cursor, tmp_dir)
            if png is None:
                if monitor == 1:
                    raise RuntimeError(f"Failed to capture primary macOS display. {perm_hint}")
                raise ValueError(
                    f"Display {monitor} is not available on this Mac (try monitor=1 for primary or monitor=0 for all)."
                )
            return [png]

        # monitor == 0: capture all connected displays (1..MACOS_MAX_DISPLAYS)
        captured: list[bytes] = []
        for idx in range(1, MACOS_MAX_DISPLAYS + 1):
            png = _capture_macos_display(idx, include_cursor, tmp_dir)
            if png is None:
                break
            captured.append(png)

        if not captured:
            raise RuntimeError(f"Failed to capture any macOS display. {perm_hint}")

        if len(captured) == 1:
            return captured

        try:
            stitched = _stitch_pngs([(b, None) for b in captured])
            return [stitched]
        except ImportError:
            # Zero-dependency fallback: return each monitor as its own ImageContent block.
            return captured


# ---------- Linux GNOME Wayland Backend (XDG ScreenCast + PipeWire + GStreamer) ----------

_GI_INITIALIZED = False
_Gio: Any = None
_GLib: Any = None
_Gst: Any = None


def _ensure_linux_gi() -> tuple[Any, Any, Any]:
    """Lazy-initialize PyGObject + GStreamer on Linux."""
    global _GI_INITIALIZED, _Gio, _GLib, _Gst
    if _GI_INITIALIZED:
        return _Gio, _GLib, _Gst

    os.environ.setdefault("GST_DEBUG", "0")

    uid = os.getuid()
    default_runtime_dir = f"/run/user/{uid}"
    if not os.environ.get("XDG_RUNTIME_DIR") and os.path.isdir(default_runtime_dir):
        os.environ["XDG_RUNTIME_DIR"] = default_runtime_dir
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        bus_sock = os.path.join(os.environ.get("XDG_RUNTIME_DIR", default_runtime_dir), "bus")
        if os.path.exists(bus_sock):
            os.environ["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_sock}"

    try:
        import gi  # type: ignore[import-not-found]

        gi.require_version("Gio", "2.0")
        gi.require_version("GLib", "2.0")
        gi.require_version("Gst", "1.0")
        from gi.repository import Gio, GLib, Gst  # type: ignore[import-not-found]
    except Exception as exc:
        raise RuntimeError(
            "Linux screenshot backend requires PyGObject and GStreamer (python3-gi, "
            "gir1.2-gstreamer-1.0, gstreamer1.0-pipewire). If using a virtualenv/conda Python, "
            f"point mcp_config.json command to /usr/bin/python3. Details: {exc}"
        ) from exc

    Gst.init(None)
    _Gio, _GLib, _Gst = Gio, GLib, Gst
    _GI_INITIALIZED = True
    return _Gio, _GLib, _Gst


def _load_restore_token() -> str | None:
    try:
        token = TOKEN_FILE.read_text(encoding="utf-8").strip()
        return token or None
    except OSError:
        return None


def _save_restore_token(token: str) -> None:
    token = (token or "").strip()
    if not token:
        return
    try:
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = TOKEN_FILE.with_suffix(".tmp")
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
        try:
            os.write(fd, (token + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp_path, TOKEN_FILE)
    except OSError as exc:
        sys.stderr.write(f"[local-screenshot-mcp] Warning: failed to persist restore_token: {exc}\n")


def _portal_request(
    bus: Any,
    method: str,
    make_params: Any,
    timeout_s: int = 15,
) -> dict[str, Any]:
    """Call an XDG Portal method that returns a Request handle and wait for its Response signal."""
    Gio, GLib, _ = _ensure_linux_gi()
    handle_token = f"shot_{uuid.uuid4().hex[:12]}"
    sender = bus.get_unique_name().lstrip(":").replace(".", "_")
    expected_path = f"/org/freedesktop/portal/desktop/request/{sender}/{handle_token}"
    matched_paths = {expected_path}

    loop = GLib.MainLoop()
    outcome: dict[str, Any] = {}

    def on_response(
        _conn: Any,
        _sender_name: str,
        object_path: str,
        _iface_name: str,
        _signal_name: str,
        parameters: Any,
    ) -> None:
        if object_path not in matched_paths:
            return
        code, results = parameters.unpack()
        outcome["code"] = code
        outcome["results"] = results
        if loop.is_running():
            loop.quit()

    def on_timeout() -> bool:
        outcome["timeout"] = True
        if loop.is_running():
            loop.quit()
        return False

    sub_id = bus.signal_subscribe(
        PORTAL_BUS_NAME,
        REQUEST_IFACE,
        "Response",
        None,
        None,
        Gio.DBusSignalFlags.NONE,
        on_response,
    )
    timeout_id = GLib.timeout_add_seconds(timeout_s, on_timeout)
    try:
        params = make_params(handle_token)
        ret = bus.call_sync(
            PORTAL_BUS_NAME,
            PORTAL_OBJECT_PATH,
            SCREENCAST_IFACE,
            method,
            params,
            GLib.VariantType("(o)"),
            Gio.DBusCallFlags.NONE,
            15000,
            None,
        )
        actual_path = ret.unpack()[0]
        matched_paths.add(actual_path)

        if "code" not in outcome and not outcome.get("timeout"):
            loop.run()
    finally:
        GLib.source_remove(timeout_id)
        bus.signal_unsubscribe(sub_id)

    if outcome.get("timeout"):
        raise TimeoutError(
            f"Timed out after {timeout_s}s waiting for GNOME ScreenCast portal ({method})."
        )

    code = outcome.get("code", -1)
    if code == 0:
        return outcome.get("results") or {}
    if code == 1:
        raise RuntimeError("Screenshot cancelled by user in GNOME ScreenCast dialog.")
    raise RuntimeError(f"GNOME ScreenCast portal ({method}) failed with response code {code}.")


def _close_portal_session(bus: Any, session_handle: str) -> None:
    Gio, _, _ = _ensure_linux_gi()
    try:
        bus.call_sync(
            PORTAL_BUS_NAME,
            session_handle,
            SESSION_IFACE,
            "Close",
            None,
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        )
    except Exception:
        pass


def _grab_pipewire_png(pw_fd: int, node_id: int, timeout_s: float = FRAME_CAPTURE_TIMEOUT_S) -> bytes:
    """Capture a single PNG frame in memory from a PipeWire stream node via GStreamer."""
    _, _, Gst = _ensure_linux_gi()
    dup_fd = os.dup(pw_fd)
    pipeline = Gst.Pipeline.new(f"shot-{node_id}")
    src = Gst.ElementFactory.make("pipewiresrc", "src")
    conv = Gst.ElementFactory.make("videoconvert", "conv")
    enc = Gst.ElementFactory.make("pngenc", "enc")
    sink = Gst.ElementFactory.make("appsink", "sink")

    if not all((pipeline, src, conv, enc, sink)):
        os.close(dup_fd)
        raise RuntimeError(
            "Required GStreamer elements (pipewiresrc, videoconvert, pngenc, appsink) are unavailable."
        )

    src.set_property("fd", dup_fd)
    src.set_property("path", str(node_id))
    src.set_property("do-timestamp", True)
    src.set_property("keepalive-time", 100)
    src.set_property("autoconnect", True)

    enc.set_property("compression-level", 6)

    sink.set_property("emit-signals", False)
    sink.set_property("sync", False)
    sink.set_property("max-buffers", 1)
    sink.set_property("drop", True)

    for elem in (src, conv, enc, sink):
        pipeline.add(elem)
    if not (src.link(conv) and conv.link(enc) and enc.link(sink)):
        pipeline.set_state(Gst.State.NULL)
        os.close(dup_fd)
        raise RuntimeError("Failed to link GStreamer capture pipeline.")

    gst_bus = pipeline.get_bus()
    try:
        ret = pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            raise RuntimeError("Failed to start GStreamer PipeWire capture pipeline.")

        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            msg = gst_bus.timed_pop_filtered(
                50 * Gst.MSECOND,
                Gst.MessageType.ERROR | Gst.MessageType.EOS,
            )
            if msg is not None:
                if msg.type == Gst.MessageType.ERROR:
                    err, dbg = msg.parse_error()
                    raise RuntimeError(f"GStreamer PipeWire error: {err} ({dbg})")
                if msg.type == Gst.MessageType.EOS:
                    break

            sample = sink.emit("try-pull-sample", 200 * Gst.MSECOND)
            if sample is not None:
                buf = sample.get_buffer()
                ok, map_info = buf.map(Gst.MapFlags.READ)
                if not ok:
                    raise RuntimeError("Failed to map captured PNG frame buffer.")
                try:
                    png_bytes = bytes(map_info.data)
                finally:
                    buf.unmap(map_info)
                if not png_bytes.startswith(PNG_SIGNATURE):
                    raise RuntimeError("Captured buffer is not a valid PNG image.")
                return png_bytes

        raise TimeoutError(f"Timed out after {timeout_s}s waiting for a PipeWire video frame.")
    finally:
        pipeline.set_state(Gst.State.NULL)
        pipeline.get_state(2 * Gst.SECOND)
        try:
            os.close(dup_fd)
        except OSError:
            pass


def _capture_linux_wayland(monitor: int, include_cursor: bool) -> list[bytes]:
    """Capture a read-only PNG screenshot in memory via GNOME XDG ScreenCast + PipeWire."""
    Gio, GLib, _ = _ensure_linux_gi()

    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    session_token = f"sess_{uuid.uuid4().hex[:12]}"

    create_res = _portal_request(
        bus,
        "CreateSession",
        lambda htok: GLib.Variant(
            "(a{sv})",
            (
                {
                    "handle_token": GLib.Variant("s", htok),
                    "session_handle_token": GLib.Variant("s", session_token),
                },
            ),
        ),
        timeout_s=15,
    )
    session_handle = create_res.get("session_handle")
    if not session_handle:
        raise RuntimeError("GNOME ScreenCast portal did not return a session_handle.")

    try:
        restore_token = _load_restore_token()
        cursor_mode = 2 if include_cursor else 1  # 1 = Hidden, 2 = Embedded

        def make_select_params(htok: str) -> Any:
            opts: dict[str, Any] = {
                "handle_token": GLib.Variant("s", htok),
                "types": GLib.Variant("u", SOURCE_TYPES),
                "multiple": GLib.Variant("b", True),
                "cursor_mode": GLib.Variant("u", cursor_mode),
                "persist_mode": GLib.Variant("u", 2),
            }
            if restore_token:
                opts["restore_token"] = GLib.Variant("s", restore_token)
            return GLib.Variant("(oa{sv})", (session_handle, opts))

        _portal_request(bus, "SelectSources", make_select_params, timeout_s=15)

        start_res = _portal_request(
            bus,
            "Start",
            lambda htok: GLib.Variant(
                "(osa{sv})",
                (
                    session_handle,
                    "",
                    {"handle_token": GLib.Variant("s", htok)},
                ),
            ),
            timeout_s=PORTAL_START_TIMEOUT_S,
        )

        new_token = start_res.get("restore_token")
        if isinstance(new_token, str) and new_token:
            _save_restore_token(new_token)

        streams = start_res.get("streams") or []
        if not streams:
            raise RuntimeError("GNOME ScreenCast portal returned no authorized streams.")

        if monitor > len(streams):
            raise ValueError(
                f"Invalid monitor {monitor}; valid range is 0..{len(streams)}"
            )

        ret, out_fd_list = bus.call_with_unix_fd_list_sync(
            PORTAL_BUS_NAME,
            PORTAL_OBJECT_PATH,
            SCREENCAST_IFACE,
            "OpenPipeWireRemote",
            GLib.Variant("(oa{sv})", (session_handle, {})),
            GLib.VariantType("(h)"),
            Gio.DBusCallFlags.NONE,
            15000,
            None,
            None,
        )
        if out_fd_list is None:
            raise RuntimeError("OpenPipeWireRemote did not return a Unix FD list.")

        fd_index = ret.unpack()[0]
        pw_fd = os.dup(out_fd_list.get(fd_index))
        try:
            if monitor == 0:
                if len(streams) == 1:
                    node_id = int(streams[0][0])
                    return [_grab_pipewire_png(pw_fd, node_id)]
                frames: list[tuple[bytes, tuple[int, int] | None]] = []
                for node_id, props in streams:
                    png_bytes = _grab_pipewire_png(pw_fd, int(node_id))
                    pos = props.get("position") if isinstance(props, dict) else None
                    frames.append((png_bytes, pos))
                try:
                    return [_stitch_pngs(frames)]
                except ImportError:
                    return [png for png, _ in frames]

            node_id = int(streams[monitor - 1][0])
            return [_grab_pipewire_png(pw_fd, node_id)]
        finally:
            try:
                os.close(pw_fd)
            except OSError:
                pass
    finally:
        _close_portal_session(bus, session_handle)


# ---------- Platform Dispatch ----------

def capture_screenshot(monitor: int = 1, include_cursor: bool = False) -> list[bytes]:
    """Capture one or more read-only PNG screenshots for the current OS."""
    if isinstance(monitor, bool) or not isinstance(monitor, int):
        raise ValueError(f"Invalid monitor {monitor!r}; expected a non-negative integer.")
    if monitor < 0:
        raise ValueError(f"Invalid monitor {monitor}; must be >= 0 (0 = all monitors, 1 = primary).")
    if not isinstance(include_cursor, bool):
        raise ValueError("Invalid include_cursor; expected a boolean.")

    if sys.platform == "darwin":
        return _capture_macos(monitor=monitor, include_cursor=include_cursor)
    if sys.platform.startswith("linux"):
        return _capture_linux_wayland(monitor=monitor, include_cursor=include_cursor)
    raise RuntimeError(
        f"Unsupported platform: {sys.platform}. Supported platforms: macOS and Linux (GNOME Wayland)."
    )


# ---------- Stdio JSON-RPC 2.0 MCP Server ----------

def _send(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle_request(req: dict[str, Any]) -> None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    # Notifications have no id and expect no response.
    if req_id is None:
        return

    if method == "initialize":
        _send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": params.get("protocolVersion") or "2025-03-26",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "local-screenshot-mcp", "version": "1.1.0"},
                },
            }
        )
        return

    if method == "ping":
        _send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        return

    if method == "tools/list":
        _send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        return

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name != "take_screenshot":
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {name}"},
                }
            )
            return

        if not isinstance(args, dict):
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": "Invalid arguments: expected object."}],
                        "isError": True,
                    },
                }
            )
            return

        unknown_keys = set(args.keys()) - {"monitor", "include_cursor"}
        if unknown_keys:
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": f"Unknown argument(s): {', '.join(sorted(unknown_keys))}",
                            }
                        ],
                        "isError": True,
                    },
                }
            )
            return

        try:
            monitor = args.get("monitor", 1)
            include_cursor = args.get("include_cursor", False)
            png_list = capture_screenshot(monitor=monitor, include_cursor=include_cursor)
            content = [
                {
                    "type": "image",
                    "data": base64.b64encode(png_bytes).decode("ascii"),
                    "mimeType": "image/png",
                }
                for png_bytes in png_list
            ]
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": content,
                        "isError": False,
                    },
                }
            )
        except Exception as exc:
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": str(exc)}],
                        "isError": True,
                    },
                }
            )
        return

    _send(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
    )


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            sys.stderr.write(f"[local-screenshot-mcp] Invalid JSON: {exc}\n")
            continue
        if isinstance(req, dict):
            handle_request(req)


if __name__ == "__main__":
    main()
