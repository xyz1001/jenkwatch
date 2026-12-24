# jenkwatch

Cross-platform Vim-style TUI for monitoring and controlling self-hosted Jenkins builds.

## Features

- **Project Picker (`a`)**: Browse Jenkins folders/views and check/uncheck jobs to monitor.
- **Build Monitor Table**: Live progress bar, build result (`SUCCESS`, `FAILURE`, `ABORTED`, `BUILDING`), branch, build `#`, commit message, author, and parsed description.
- **Rebuild (`r`)**: Trigger a rebuild for the selected job/branch (supports parameterized builds with default parameters).
- **Console Log Viewer (`l` / `Enter`)**: View full console output with Vim navigation (`j/k/g/G/Ctrl+d/Ctrl+u`), live auto-refresh while building, and `/` search.
- **Desktop Notifications**: Cross-platform system notifications (Windows / macOS / Linux) when a monitored build finishes.
- **Vim-style Keybindings**: `j`/`k` (down/up), `g`/`G` (top/bottom), `r` (rebuild), `l`/`Enter` (logs), `a` (add/manage projects), `d` (remove), `R` (refresh), `/` (filter), `s` (settings), `q` (quit).

## Quick Start

```bash
uv tool install .
jenkwatch
```
