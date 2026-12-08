# memaudit

A live memory dashboard for the terminal, built for WSL2.

![The memaudit dashboard: a donut of what holds the RAM, a swap ring, and a RAM layout bar with aligned callouts](docs/dashboard.png)

It draws, the following live-updating graphics:

- A pie chart of RAM usage by project worktree, Docker container, category, or
  program
- A small pie chart of swap usage
- A small pie chart of CPU usage, labeled with the total across all CPUs (such
  as 230% / 800%)
- A plot of CPU usage over time
- A RAM layout bar that lists active processes

The display is automatically redrawn every second.

## Requirements

- Linux with `/proc` (written for WSL2)
- Python 3.8 or higher
- A terminal and font that draw Unicode sextant characters (Unicode 13), with
  truecolor
- Optional: `docker` (to name container groups) and `tmux` (for `--pane`)

## Install

```sh
./install.sh
```

This symlinks the checkout into place.

- `~/.claude/skills/memaudit` points to this folder, which makes it a Claude
  Code skill (`SKILL.md`)
- `~/.local/bin/memaudit` points to `memaudit.py`, which makes it a command

## Usage

```sh
memaudit                 # live view, redrawn every second
memaudit --no-watch      # print once (also what a pipe gets)
memaudit --interval 2    # redraw every 2 seconds (minimum 0.5)
memaudit --pane          # open the live view in a tmux pane beside this one
memaudit --palette       # show a random group color order (shuffled every run)
memaudit --demo          # made-up numbers, for screenshots
memaudit --plain         # no colors
```
