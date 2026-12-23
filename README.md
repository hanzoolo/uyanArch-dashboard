# uyanArch · Dashboard

**SUPER+D**: a GTK4 desktop dashboard for Hyprland. It brings your tasks, Pomodoro timer, daily routine, focus statistics, Claude usage, system health and your Obsidian vault together on one screen.

![Dashboard overview](docs/screenshots/overview.png)

<p align="center">
  <img src="docs/screenshots/overview-cyberpunk.png" width="49%" alt="Overview in the Cyberpunk look">
  <img src="docs/screenshots/overview-daylight.png" width="49%" alt="Overview in the Daylight look">
</p>

*Part of [uyanArch](https://github.com/hanzoolo/uyanArch), a hand-built Arch Linux + Hyprland desktop. Every screenshot uses demo data. The colours follow whichever look is active (15 themes, from [uyanArch-settings](https://github.com/hanzoolo/uyanArch-settings)).*

## Why I made it

I wanted my tasks, Pomodoro timer and daily routine in one place, with one way in. Routine items with no target were easy to skip, so they got a "done when". I also caught myself working on tasks without starting the timer, so it reminds me. The statistics are there so I can see whether I am actually keeping up.

## Pages

| | |
|---|---|
| **Overview** | Personal performance rings (today, week, goals, streak), a 12-week consistency heatmap, tasks, the daily routine, notes, system health (CPU, RAM, GPU, disk, network, fans, power), Claude plan usage, daily and weekly focus charts |
| **Tasks & Pomodoro** | Assignments and to-dos with deadlines, colour-coded urgency and checklists, plus the Pomodoro timer in the same place |
| **Routine & stats** | Daily routine items with "done when" targets and per-weekday timers; Routine, Focus, Tasks and Claude statistics |
| **Note graph** | Your Obsidian vault as a live graph with link health (broken links, orphans, stale notes), a board layout and a local view |
| **Projects window** (SUPER+P) | Your app projects as a board in layers, with comments pinned to modules |
| **System map** | Every tool on the machine as boxes with features, live status and connections, read from Markdown notes. Includes a flow view of what needs what |

<p align="center">
  <img src="docs/screenshots/tasks-pomodoro.png" width="49%" alt="Tasks and Pomodoro">
  <img src="docs/screenshots/routine-stats.png" width="49%" alt="Routine and stats">
</p>
<p align="center">
  <img src="docs/screenshots/note-graph.png" width="49%" alt="Note graph">
  <img src="docs/screenshots/system-map.png" width="49%" alt="System map">
</p>

## Features

- **One task store, one timer.** Tasks, the Pomodoro timer and the focus log all live here. A Waybar ring shows the timer while it runs.
- **Pomodoro that knows your day.** Focus and break cycles; a routine item can start a timed session, and untimed items tick themselves after 10 minutes of focus.
- **A gentle nudge.** "No Pomodoro running" after 10 minutes at the keyboard, at most 6 times a day (`taskbar-tick.timer`).
- **Statistics that are honest.** The time actually worked, goal streaks, week-on-week comparisons, and a 7-day average line.
- **Claude Code usage.** Plan limits and token counts, collected by [uyanArch-waybar](https://github.com/hanzoolo/uyanArch-waybar)'s `ai-usage-collect` timer.
- **Obsidian graph with physics.** Node size shows backlinks, colour shows the folder, and a ring marks recent edits. Click a note to see its links, then open it in Obsidian.
- **Lessons (optional, private).** Your own lessons as Markdown in the vault, one shown each day. The full tree sits behind its own password.
- **Keyboard first.** Everything clickable is reachable with Tab and the arrow keys.
- **Cheap to leave open.** Software rendering (`GSK_RENDERER=cairo`) and pages released when unused: about 57 MiB instead of about 200 with the GPU renderer.
- **Preferences** live in SUPER+I › Dashboard: start page, sections, chart periods, text size, density.

## Install

Needs [uyanArch-settings](https://github.com/hanzoolo/uyanArch-settings) (the shared look and the `design.py` / `sysmon.py` modules) and [uyanArch-hyprland](https://github.com/hanzoolo/uyanArch-hyprland) (the popover base). The [hub installer](https://github.com/hanzoolo/uyanArch) installs everything in order.

```sh
git clone https://github.com/hanzoolo/uyanArch-dashboard
cd uyanArch-dashboard
./install.sh            # copies config/taskbar into ~/.config, backs up what it replaces
./install.sh --link     # or: symlink, so `git pull` updates it
```

Packages: `python-gobject python-cairo python-numpy gtk4 jq hyprland` (the installer lists the missing ones and never runs sudo).

Then press **SUPER+D**, or run `~/.config/taskbar/dashboard`. Hyprland's config (from uyanArch-hyprland) binds the key and puts the dashboard on its own `dash` workspace.

### From a terminal

```sh
~/.config/taskbar/taskctl add --type todo --title "Write the README" --deadline "2027-01-15 18:00"
~/.config/taskbar/taskctl list
~/.config/taskbar/pomoctl start            # also: pause | resume | skip | reset | stop | status | stats
~/.config/taskbar/taskctl --help
```

### Where your data lives

| | |
|---|---|
| Tasks, routine, notes, focus log | `~/.local/share/taskbar/` (JSON, written atomically under a lock) |
| Claude usage cache | `~/.local/state/ai-usage/claude.json` |
| Obsidian vault | the vault Obsidian has open (from its own `obsidian.json`); `NOTEGRAPH_VAULT` overrides it |
| System map notes | `<vault>/arch-linux/map/` or `SYSMAP_DIR` |
| Lessons | `<vault>/lessons/` or `LESSONS_DIR` |

## Uninstall

```sh
./uninstall.sh          # removes what it added and puts back what it replaced
```
Your data in `~/.local/share/taskbar/` is left alone.

## How it's built

Plain Python 3 + PyGObject (GTK 4), no build step. `dashboard.py` is the window; the `*_core.py` modules (tasks, Pomodoro, routine, notes, stats, note graph, system map) have no GTK and are tested on their own; `charts.py` draws with cairo. The look is derived at start from the active theme through `controlpanel/design.py`.

## License

MIT, see [LICENSE](LICENSE).
