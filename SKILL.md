---
name: memaudit
description: Memory dashboard for this WSL machine. Use when the user asks to check memory, RAM, or swap, asks what is using memory, or asks to open the memory dashboard.
allowed-tools: Bash
---

# memaudit

`memaudit` (on PATH; the script is `memaudit.py` beside this file) draws a
colored terminal dashboard: a donut of what holds the RAM, small swap and CPU
rings, a CPU history plot, and a RAM layout bar with callouts. `memaudit --help`
lists the options.

## Show it to the user

Run `memaudit --pane`. Inside tmux it opens the live view in a pane beside
yours, or restarts the one already open, and prints the pane ID. Tell the user
which pane it is. Outside tmux it exits with an error; then tell the user to run
`memaudit` in a terminal of their own.

## Read the numbers yourself

Run `memaudit --no-watch --plain` for one uncolored snapshot, then answer in
words. The colored live view is for the user's eyes; your Bash output is not
shown to them.

## Reading the dashboard

- **In use** is process memory plus Shmem (tmpfs files and shared memory):
  memory that can't be handed back on demand. In use, file cache, and free add
  up to the total.
- **File cache** is drawn as an outline because the kernel drops it whenever a
  program needs the room; it counts toward available.
- **Groups** are RSS summed by project (a worktree or checkout path in the
  command line, the worktree a git fsmonitor daemon watches, a Docker
  container, or the project of the working directory), then by category for
  processes outside every project (Claude Code, Chrome, and so on), and
  otherwise by program name (the script name for node and python). A Claude
  Code session counts toward the worktree it runs in. Shared pages count once
  per process. Groups under
  2.5% of RAM are drawn together: projects as **Other projects**, and the rest
  as **Other processes**.
- **Swap** that is full but idle (no pages moving in or out) is harmless: Linux
  reads a page back only when a program touches it. The WSL swap disk is
  `/dev/sdc`, which WSL turns on at boot and which is not in `/etc/fstab`. To
  empty swap, use `sudo swapoff /dev/sdc && sudo swapon /dev/sdc`;
  `swapon -a` alone leaves swap off.
- **CPU** reads like `top`: 230% / 800% means 2.3 of 8 CPUs' worth of busy
  time since the last redraw (over a quarter second with `--no-watch`; idle and
  iowait count as idle), and the ring and its center show that as a share of
  all CPUs (29%). The **CPU USAGE** plot shows that share once per redraw,
  newest at the right; it fills in only in the live view, so a `--no-watch`
  snapshot shows a single reading.
- **/tmp** is a RAM-backed tmpfs. Leftover Puppeteer profiles
  (`/tmp/puppeteer_dev_chrome_profile-*`) pile up there and hold RAM and swap.

## Tuning

This skill folder is a symlink to the git repo `~/github-repos/memaudit`, the
source of truth; `install.sh` there sets up both symlinks.

The look was tuned by eye with the user; the knobs are constants at the top of
the script (`PIE_ROWS`, `PIE_HOLE`, `PIE_WIDTH_FACTOR`, `SWAP_GRADIENT`,
`CPU_GRADIENT`, `PALETTE_ORDER`). `WT_RE`, `REPO_RE`, `CHECKOUT_RE`, and
`CONTAINER_WT_RE` match this machine's worktree, checkout, and container naming;
adjust them when groups come out wrong.
