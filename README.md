# Local Screenshot MCP Plugin for Antigravity

A self-contained, read-only local screenshot MCP plugin for [Antigravity](https://antigravity.google/), supporting **macOS** and **Linux (GNOME Wayland)**.

## Features

- **Self-contained plugin**: Uses `${PLUGIN_ROOT}` and `${PLUGIN_DATA}` — zero hardcoded user paths, ready to drop into `~/.gemini/config/plugins/screenshot`.
- **Read-only by design**: Exposes a single tool (`take_screenshot`) with `readOnlyHint: true` and no keyboard/mouse control.
- **macOS support (zero external Python dependencies)**: Uses macOS built-in `/usr/sbin/screencapture`, writing to an isolated `0700` temp directory and deleting the file immediately after reading into memory.
- **Linux GNOME Wayland support (100% in-memory)**: Captures via `org.freedesktop.portal.ScreenCast (v5)` + PipeWire + GStreamer. Only persists the opaque XDG Portal `restore_token` (`0600`) inside `${PLUGIN_DATA}` so GNOME asks for permission once.
- **Bundled agent rule**: Includes `rules/AGENTS.md` so the agent automatically inspects the screen when you say things like "你自己看问题在哪里".

## Installation

### macOS

1. Clone this repository into Antigravity's global plugins directory:

```bash
mkdir -p ~/.gemini/config/plugins
git clone https://github.com/samuelchintex-lab/screenshot-mcp-plugin.git ~/.gemini/config/plugins/screenshot
```

2. Ensure Python 3 is available (`python3 --version`). No `pip install` is required.
   - *(Optional)* Install Pillow (`pip3 install pillow`) if you have multiple monitors and want `monitor: 0` to return a single stitched image instead of separate images per monitor.
3. Restart Antigravity (or refresh Plugins) and verify **Local Screenshot** is enabled.
4. On first screenshot, grant **Screen Recording** permission in:
   **System Settings → Privacy & Security → Screen & System Audio Recording** (enable for Antigravity, then restart Antigravity if macOS prompts you to).

### Linux (GNOME Wayland)

1. Install system dependencies (Ubuntu / Debian):

```bash
sudo apt install python3-gi gir1.2-gstreamer-1.0 \
  gstreamer1.0-pipewire gstreamer1.0-plugins-base \
  gstreamer1.0-plugins-good python3-pil
```

2. Clone into Antigravity's global plugins directory:

```bash
mkdir -p ~/.gemini/config/plugins
git clone https://github.com/samuelchintex-lab/screenshot-mcp-plugin.git ~/.gemini/config/plugins/screenshot
```

> Note: If your default `python3` in `PATH` is a virtualenv/conda Python without `gi`, change `"command"` in `mcp_config.json` to `"/usr/bin/python3"`.

## Tool Reference

### `take_screenshot`

| Parameter | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `monitor` | integer | `1` | `1` = primary/first monitor, `2`+ = specific monitor, `0` = all monitors |
| `include_cursor` | boolean | `false` | Whether to embed the mouse cursor in the screenshot |

## License

MIT
