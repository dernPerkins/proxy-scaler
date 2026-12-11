# Example export plugins

Scripts that hook into Proxy Scaler's PDF and ZIP exports. Copy one into
your plugins folder, edit it, then restart the server or call
`POST /api/plugins/reload`.

| File | Hook | What it does |
|------|------|--------------|
| [`color_correction.py`](color_correction.py) | `process_card` | Brightness, contrast, saturation, gamma, per-channel gain on every card |
| [`cmyk_ghostscript.py`](cmyk_ghostscript.py) | `process_pdf` | Converts the finished PDF to CMYK through Ghostscript |

See "Export plugins" in the main [README](../../README.md) for where the
plugins folder is and for the full hook reference.
