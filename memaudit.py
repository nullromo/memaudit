#!/usr/bin/env python3
"""memaudit: a live memory dashboard for the terminal (run with --help for options).

Shows a donut of what holds the RAM, swap and CPU rings, a CPU history plot,
and a RAM layout bar with callouts, redrawn in place until Ctrl+C. Group sizes are RSS from /proc.
Processes are grouped by the project path in their command line, the worktree
a git fsmonitor daemon watches, or the Docker container they run in, then by
the project their working directory is in, then by fixed categories (Claude
Code, Chrome, MCP servers, and so on); the rest are grouped by program name.
Small project groups fold into one, and the other small groups into another.
"""
import argparse
import datetime
import math
import os
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections import defaultdict, deque
from itertools import zip_longest

PLAIN = "NO_COLOR" in os.environ  # main() also sets it for --plain
GiB, MiB = 1024**3, 1024**2

FG = (192, 202, 245)
DIM = (86, 95, 137)
MUTED = (139, 148, 190)
TRACK = (60, 66, 96)
CACHE = (82, 94, 140)
TMPFS = (150, 120, 96)
OTHER = (150, 154, 172)
OTHER_PROJECTS = (124, 129, 150)
EMPTY = (110, 118, 160)
INK = (26, 27, 38)  # text drawn on a colored fill
COLORS = {
    "blue": (122, 162, 247), "purple": (187, 154, 247), "green": (158, 206, 106),
    "amber": (224, 175, 104), "red": (247, 118, 142), "teal": (115, 218, 202),
    "orange": (255, 158, 100), "sky": (125, 207, 255),
}
GREEN, AMBER, RED = COLORS["green"], COLORS["amber"], COLORS["red"]
PALETTE_NAMES = ("blue", "purple", "green", "amber", "red", "teal", "orange", "sky")
# Shuffled once per run. The first frame hands these out biggest first; after
# that, a group keeps its color while it is shown (see pin_colors).
PALETTE_ORDER = tuple(random.sample(PALETTE_NAMES, len(PALETTE_NAMES)))
PALETTE = [COLORS[n] for n in PALETTE_ORDER]
PIN_COLORS = True  # False: hand colors out by size on every frame
PIE_CHARS = "█#@%&$*="
PIE_ROWS = 14
PIE_HOLE = 0.60  # inner radius as a fraction of the outer one
# Terminal cells are a bit more than twice as tall as wide; widening by this
# factor on top of a 1:2 assumption makes circles look round (picked by eye).
PIE_WIDTH_FACTOR = 1.1
GAUGE_ROWS = 5  # the small swap and CPU donuts in the donut section's top right corner
# Color stops along the swap ring, from 12 o'clock (0) around to full (1).
# Green holds for the first 15%, passes through amber at 40%, reaches pink by
# 65%, then stays pink.
SWAP_GRADIENT = (
    (0.0, (158, 206, 106)), (0.15, (158, 206, 106)), (0.40, (224, 175, 104)),
    (0.65, (247, 118, 142)), (1.0, (247, 118, 142)),
)
# The same colors along the CPU ring, where only a nearly busy machine is a
# concern: green holds for the first 50%, passes through amber at 75%, and
# reaches pink by 90%.
CPU_GRADIENT = (
    (0.0, (158, 206, 106)), (0.50, (158, 206, 106)), (0.75, (224, 175, 104)),
    (0.90, (247, 118, 142)), (1.0, (247, 118, 142)),
)
CPU_SAMPLE_SECONDS = 0.25  # shortest span CPU usage is measured over
CPU_HISTORY_ROWS = 4  # height of the CPU history plot under the CPU dial
CPU_HISTORY_LENGTH = 1000  # readings kept; the plot shows as many as fit its width
EIGHTHS = " ▁▂▃▄▅▆▇█"
CORNER_GAP = 4  # columns between the CPU history and what sits left of it
GRADIENT_STEPS = 36  # slices per full turn when drawing a gradient
PIE_MIN_SHARE = 0.025
OTHER_LABEL = "System & other"
OTHER_PROJECTS_LABEL = "Other projects"
FOLD_LABELS = (OTHER_PROJECTS_LABEL, OTHER_LABEL)
FOLD_BELOW = 100 * MiB
MAX_GROUPS = 12

WT_RE = re.compile(r"/([^/\s]+?)(?:_\d+)?__worktrees/([^/\s]+)")
REPO_RE = re.compile(r"/github-repos/([^/\s]+)")
# A numbered checkout in a home folder, such as ~/oss_97542 (WT_RE matches its
# worktrees in ~/oss_97542__worktrees).
CHECKOUT_RE = re.compile(r"/home/[^/\s]+/([^/\s]+?)_\d+(?=[/\s]|$)")
# Interpreters whose processes are better named by the script they run.
SCRIPT_HOST_RE = re.compile(r"node|bun|deno|python[\d.]*|ruby|perl")
CONTAINER_WT_RE = re.compile(r"^(.+?)-wt-(.+)$")
DOCKER_CG_RE = re.compile(r"docker[-/]([0-9a-f]{64})")


# ── text helpers ────────────────────────────────────────────────────────────

def paint(rgb, s, bold=False):
    if PLAIN or not s:
        return s
    b = "1;" if bold else ""
    return f"\x1b[{b}38;2;{rgb[0]};{rgb[1]};{rgb[2]}m{s}\x1b[0m"


def mix(a, b, t):
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def vlen(s):
    return len(re.sub(r"\x1b\[[0-9;]*m", "", s))


def pad(s, n, right=False):
    gap = " " * max(0, n - vlen(s))
    return gap + s if right else s + gap


def size(b):
    """Always GB with one decimal, so amounts compare at a glance."""
    return f"{b / GiB:.1f} GB"


def rule(width, stops=(COLORS["blue"], COLORS["purple"], COLORS["red"])):
    out = []
    for i in range(width):
        t = i / max(1, width - 1) * (len(stops) - 1)
        k = min(int(t), len(stops) - 2)
        out.append(paint(mix(stops[k], stops[k + 1], t - k), "━"))
    return "".join(out)


def paint2(top, bottom, s, bold=False):
    """Foreground and background color on a run of cells (for upper-half-block
    pixels, or text on a colored fill)."""
    if PLAIN or not s:
        return s
    b = "1;" if bold else ""
    return f"\x1b[{b}38;2;{top[0]};{top[1]};{top[2]};48;2;{bottom[0]};{bottom[1]};{bottom[2]}m{s}\x1b[0m"


def sextant_glyph(bits):
    """Unicode sextant for a 2x3 pattern; cells 1 2 / 3 4 / 5 6, cell k is bit k-1.
    Four patterns predate the sextant block and use older characters."""
    old = {0: " ", 21: "▌", 42: "▐", 63: "█"}
    return old[bits] if bits in old else chr(0x1FB00 + bits - 1 - (bits > 21) - (bits > 42))



def luminance(rgb):
    return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]


def cell_colors(sub, lum):
    """Pick the two colors one cell can show for its subpixel values.

    sub: slice index or None (empty) per subpixel; lum: slice index ->
    luminance. Returns (fg, bg, bits): fg is drawn by the glyph's set bits, bg
    (None = terminal background) by the rest; fg is None for an all-empty cell.
    With three or more values, every fg/bg pair is tried and each leftover
    subpixel goes to whichever costs less: a speck of color in empty space
    looks worst (3), then a gap in a colored area (2), then a neighboring
    slice's color, which only nudges a slice boundary by a subpixel (1, or 1.5
    when the neighbor is clearly brighter, since a bright speck on a dim slice
    stands out more than the reverse). Ties prefer an empty background, then
    the more common color in the glyph.
    """
    values = set(sub)
    colors = [v for v in values if v is not None]
    if not colors:
        return None, None, 0
    if len(values) == 1:
        return colors[0], None, 63

    def cost(v, target):
        if v is None:
            return 3
        if target is None:
            return 2
        return 1.5 if lum[target] > lum[v] + 20 else 1

    best = None
    for fg in colors:
        for bg in values - {fg}:
            total, bits = 0, 0
            for k, v in enumerate(sub):
                if v == fg:
                    bits |= 1 << k
                elif v != bg:
                    to_fg, to_bg = cost(v, fg), cost(v, bg)
                    if to_fg < to_bg:
                        bits |= 1 << k
                    total += min(to_fg, to_bg)
            key = (total, bg is not None, -sub.count(fg))
            if best is None or key < best[0]:
                best = (key, fg, bg, bits)
    return best[1], best[2], best[3]



def gradient_at(stops, t):
    """Color at position t (0..1) along (position, rgb) stops."""
    for (t0, c0), (t1, c1) in zip(stops, stops[1:]):
        if t <= t1:
            return mix(c0, c1, (t - t0) / (t1 - t0) if t1 > t0 else 0)
    return stops[-1][1]


def gauge_slices(frac, stops, steps=GRADIENT_STEPS):
    """Donut slices for a gauge filled to frac: gradient steps, then the track."""
    out, k = [], 0
    while k / steps < frac:
        out.append((min(1 / steps, frac - k / steps), gradient_at(stops, (k + 0.5) / steps), "█"))
        k += 1
    return out + [(1 - frac, TRACK, "░")]


def sextant_donut(slices, rows, width, hole=PIE_HOLE, center=(), outline=(), per_cell=False):
    """Rows of a donut chart drawn with sextants: width cells by rows rows.

    slices: (value, rgb, plain_char), counterclockwise from 12 o'clock. A slice
    whose rgb is None is left transparent; slices whose index is in outline
    keep only the subpixels that border empty space (a colored neighbor slice
    already closes the shape on that side). Each cell is a 2x3 grid of
    subpixels but can show only two colors; see cell_colors for how a cell
    with three is resolved. With per_cell, each cell instead takes one color,
    its most common slice (the dimmer one on a tie, since a bright cell poking
    into a dim slice stands out more than the reverse): slice ends snap to whole
    cells, but no cell ever has to drop a color. Slices are measured by angle
    before the ellipse is stretched to width.
    center: painted text lines written into the hole, centered.
    """
    total = sum(v for v, _, _ in slices) or 1
    bounds, acc = [], 0.0
    for v, _, _ in slices:
        acc += v / total
        bounds.append(acc)
    sx, sy = 2, 3
    w, h = width * sx, rows * sy

    def pick(px, py):
        x = ((px + 0.5) / sx - width / 2) / (width / 2)
        y = (2 * (py + 0.5) / sy - rows) / rows
        d = math.hypot(x, y)
        if d > 1 or d < hole:
            return None
        t = (math.atan2(-x, -y) / math.tau) % 1.0
        i = next((i for i, b in enumerate(bounds) if t < b), len(slices) - 1)
        return None if slices[i][1] is None else i

    grid = [[pick(px, py) for px in range(w)] for py in range(h)]
    lum = {i: luminance(rgb) for i, (_, rgb, _) in enumerate(slices) if rgb is not None}

    def on_edge(py, px):
        return any(not (0 <= py + dy < h and 0 <= px + dx < w) or grid[py + dy][px + dx] is None
                   for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)))

    if outline:
        grid = [[v if v not in outline or on_edge(py, px) else None for px, v in enumerate(row)]
                for py, row in enumerate(grid)]

    out = []
    for r in range(rows):
        cells = []
        for c in range(width):
            sub = [grid[r * sy + j][c * sx + i] for j in range(sy) for i in range(sx)]
            if per_cell:
                colored = [v for v in sub if v is not None]
                fg = min(set(colored), key=lambda v: (-colored.count(v), lum[v])) if colored else None
                bg, bits = None, sum(1 << k for k, v in enumerate(sub) if v is not None)
            else:
                fg, bg, bits = cell_colors(sub, lum)
            if fg is None:
                cells.append(" ")
            elif PLAIN:
                cells.append(slices[fg][2])
            elif bits == 63 or bg is None:
                cells.append(paint(slices[fg][1], sextant_glyph(bits)))
            else:
                cells.append(paint2(slices[fg][1], slices[bg][1], sextant_glyph(bits)))
        out.append(cells)

    first = (rows - len(center)) // 2
    for k, text in enumerate(center):
        n = vlen(text)
        start = width // 2 - n // 2
        out[first + k][start:start + n] = [text] + [""] * (n - 1)
    return ["".join(cells) for cells in out]


CALLOUT_LEVELS = 14
CALLOUT_AMOUNT_FIRST = False  # column labels read "● name   4.5 GB" or "● 4.5 GB  name"
BAR_NAMES = True  # write a short name inside each RAM layout segment
BAR_NAME_MIN = 3  # fewest characters of a name shown before the "…"


def bar_segment(rgb, ch, body, n, tag=None):
    """One segment of a bar row, n cells: body cells of fill, then a gap. tag,
    if given, is written centered in the fill with at least a cell of margin
    on each side, cut short with "…" when it doesn't fit, and left out when
    not even BAR_NAME_MIN characters fit. An empty segment (rgb None) shows
    no tag. The half block in the gap cell extends the fill on the right by
    half a cell, so an odd leftover fill cell goes on the left of the tag."""
    text = ""
    if tag and rgb is not None:
        room = body - 2
        if len(tag) <= room:
            text = f" {tag} "
        elif room > BAR_NAME_MIN:
            text = f" {tag[:room - 1]}… "
    left = (body - len(text) + 1) // 2
    right = body - left - len(text)
    if rgb is None:
        return paint(EMPTY, "░" * body) + " " * (n - body)
    if PLAIN:
        return ch * left + text + ch * right + " " * (n - body)
    return paint(rgb, "█" * left) + paint2(INK, rgb, text, bold=True) + paint(rgb, "█" * right + "▌" * (n - body))


def callout_bar(parts, width, thickness=2, tags=()):
    """Stacked bar filled left to right, with a pinned label under each segment.

    parts: (value, rgb, plain_char, painted_name, amount_text); an rgb of None
    draws an empty segment with a light-shade fill. tags: short text per part
    to write inside its segment on the bar's first row (None, or past the end
    of tags, for none; see bar_segment). Labels line up in one
    column at the right edge, reached by a leader that drops from the segment
    and turns right ("╰──"). Segments right of the column get a straight
    leader to a label beside the pin, on rows above the column, when one fits;
    any label left over finishes the column without a leader. Nothing covers a
    label or crosses a leader.
    Returns the rows.
    """
    total = sum(max(0, p[0]) for p in parts) or 1
    exact = [max(0, p[0]) / total * width for p in parts]
    cells = [int(x) for x in exact]
    order = sorted(range(len(exact)), key=lambda i: exact[i] - cells[i], reverse=True)
    for i in order[: width - sum(cells)]:
        cells[i] += 1

    bar, tagged, spans, x = [], [], [], 0
    for k, ((_, rgb, ch, _, _), n) in enumerate(zip(parts, cells)):
        body = n - 1 if n >= 2 else n
        bar.append(bar_segment(rgb, ch, body, n))
        tagged.append(bar_segment(rgb, ch, body, n, tags[k] if k < len(tags) else None))
        spans.append((x, x + body) if body else None)
        x += n

    plain_name = {i: re.sub(r"\x1b\[[0-9;]*m", "", parts[i][3]) for i in range(len(parts))}

    def label(i, name_w=0, amount_w=0, total=0):
        """Pin dot plus name and amount, tinted with the segment's color: the
        name lifted toward the text color, any "repo/" prefix and the amount
        pulled toward the dim gray. With name_w and amount_w (column labels),
        the amount is right-aligned in its own column, placed after the name or
        before it per CALLOUT_AMOUNT_FIRST. With total, the label is padded to
        that width with the amount at its right end."""
        _, rgb, _, _, amount = parts[i]
        tint = rgb or EMPTY
        prefix, slash, rest = plain_name[i].rpartition("/")
        text = ((paint(mix(tint, DIM, 0.5), prefix + slash) if slash else "")
                + paint(mix(tint, FG, 0.2), rest, bold=True))
        dot = paint(tint, "●")
        if total:
            amt = paint(mix(tint, DIM, 0.35), amount)
            return f"{dot} {pad(text, total - 2 - len(amount))}{amt}"
        if name_w:
            amt = paint(mix(tint, DIM, 0.35), amount.rjust(amount_w))
            if CALLOUT_AMOUNT_FIRST:
                return f"{dot} {amt}  {text}"
            return f"{dot} {pad(text, name_w)}  {amt}"
        return f"{dot} {text} {paint(mix(tint, DIM, 0.35), amount)}"

    def pin(i):
        """Anchor column for a label beside segment i, running right from its
        dot: mid-segment, or slid left within the segment until the label fits
        before the right edge. None when it can't fit at all."""
        s, e = spans[i]
        n = vlen(label(i))
        mid = s + (e - s - 1) // 2
        if mid + n <= width:
            return mid
        return width - n if s + n <= width else None

    def fits(placed, lvl, a, s0, s1):
        for q in placed:
            if q["lvl"] == lvl and q["s0"] <= s1 and s0 <= q["s1"]:
                return False  # same row: overlaps or touches another label
            if q["lvl"] > lvl and s0 - 1 <= q["a"] <= s1:
                return False  # would cover a leader that passes through this row
            if q["lvl"] < lvl and q["s0"] - 1 <= a <= q["s1"]:
                return False  # this leader would pass through a closer label
        return True

    visible = [i for i in range(len(parts)) if spans[i]]
    mid = {i: spans[i][0] + (spans[i][1] - spans[i][0] - 1) // 2 for i in visible}
    leader = lambda i: paint(mix(parts[i][1], DIM, 0.4) if parts[i][1] else EMPTY, "│")
    # Column labels share one width (widest name, two spaces, widest amount),
    # sized for every label so any of them can land in the column.
    listed = [i for i in range(len(parts)) if parts[i][0] > 0]
    name_w = max((len(plain_name[i]) for i in listed), default=0)
    amount_w = max((len(parts[i][4]) for i in listed), default=0)
    col = max(0, width - (2 + name_w + 2 + amount_w))

    # A segment that reaches left of the column pins there, two cells short if
    # it can ("╰ ●"), so it turns right into the column; one that starts at the
    # column drops straight into its dot.
    for i in visible:
        start = spans[i][0]
        if mid[i] >= col and start < col:
            mid[i] = max(start, col - 2)
        elif start == col:
            mid[i] = col
    elbow = [i for i in visible if mid[i] < col]
    top = [i for i in visible if mid[i] == col]
    in_column = elbow + top

    # Right to left, each beside-the-pin label takes the free row nearest the
    # bar; column leaders pass through all of these rows, so none may be
    # covered. A rightward label pads out so its amount ends where the column's
    # amounts end (the right edge).
    direct = [i for i in visible if i not in in_column]
    placed, rest = [], [i for i in direct if pin(i) is None]
    for i in sorted((i for i in direct if i not in rest), key=pin, reverse=True):
        a = s0 = pin(i)
        text = label(i, total=width - s0)
        n = vlen(text)
        clear = all(not (s0 - 1 <= mid[j] <= s0 + n) for j in in_column)
        lvl = next((l for l in range(CALLOUT_LEVELS) if fits(placed, l, a, s0, s0 + n)), None) if clear else None
        if lvl is None:
            rest.append(i)
            continue
        placed.append({"a": a, "s0": s0, "s1": s0 + n, "lvl": lvl, "i": i, "text": text})

    rows = ["".join(tagged)] + ["".join(bar)] * (thickness - 1)
    for lvl in range(-1, max((q["lvl"] for q in placed), default=-1) + 1):
        row = [" "] * width
        for j in in_column:
            row[mid[j]] = leader(j)
        for q in placed:
            if q["lvl"] > lvl:
                row[q["a"]] = leader(q["i"])
        for q in placed:
            if q["lvl"] == lvl:
                row[q["s0"]:q["s1"]] = [q["text"]] + [""] * (q["s1"] - q["s0"] - 1)
        rows.append("".join(row).rstrip())

    def column_row(j, waiting, turn):
        """A column label row: leaders still on their way down, j's turn (if
        any), then j's label at the column."""
        row = [" "] * width
        for later in waiting:
            row[mid[later]] = leader(later)
        if turn:
            row[mid[j]:col] = turn
        text = label(j, name_w, amount_w)
        row[col:col + vlen(text)] = [text] + [""] * (vlen(text) - 1)
        return "".join(row).rstrip()

    tint = lambda j: mix(parts[j][1], DIM, 0.4) if parts[j][1] else EMPTY
    for j in top:
        rows.append(column_row(j, elbow, None))

    # Elbow rows: the pin nearest the column turns first, so no turn crosses a
    # leader that is still on its way down.
    order = sorted(elbow, key=lambda j: mid[j], reverse=True)
    for k, j in enumerate(order):
        run = col - mid[j]
        turn = [paint(tint(j), "╰" + "─" * max(0, run - 2))] + [""] * (run - 1)
        if run >= 2:
            turn[-1] = " "
        rows.append(column_row(j, order[k + 1:], turn))

    # Labels with no clean path (a crowded right edge, or a segment too small to
    # get a cell) finish the column without a leader, in bar order; the dot's
    # color still ties each one to its segment.
    for j in sorted(rest + [i for i in listed if not spans[i]]):
        rows.append(column_row(j, (), None))
    return rows


SCALE_GAP = 3  # minimum blank columns between scale labels


def scale(total, width):
    """Two rows to sit above a bar of the given width: GB labels, then a tick line."""
    gb = total / GiB
    step = next(st for st in (0.5, 1, 2, 2.5, 5, 10, 20, 25, 50, 100, 250) if gb / st <= 6)
    col = lambda v: min(width - 1, round(v / gb * width))
    ticks = [step * k for k in range(1, int(gb / step) + 1) if step * k < gb]
    end = f"{gb:.1f} GB"
    labels = [(0, "0"), (width - len(end), end)]
    for v in ticks:
        text = f"{v:g}"
        start = col(v) - (len(text) - 1) // 2
        if all(start + len(text) + SCALE_GAP <= s0 or start >= s0 + len(t) + SCALE_GAP for s0, t in labels):
            labels.append((start, text))
    top = [" "] * width
    for start, text in labels:
        top[start:start + len(text)] = list(text)
    line = ["─"] * width
    line[0], line[-1] = "┌", "┐"
    for v in ticks:
        line[col(v)] = "┬"
    return [paint(MUTED, "".join(top).rstrip()), paint(DIM, "".join(line))]


# ── data ────────────────────────────────────────────────────────────────────

def read(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return b""


def meminfo():
    m = {}
    for line in read("/proc/meminfo").decode().splitlines():
        k, v = line.split(":", 1)
        m[k] = int(v.split()[0]) * 1024
    total, free = m["MemTotal"], m["MemFree"]
    cache = m["Buffers"] + m["Cached"] + m["SReclaimable"]
    return {
        "total": total, "free": free, "cache": cache,
        "used": total - free - cache, "avail": m["MemAvailable"],
        # Shmem (tmpfs files, shared memory) is counted inside Cached but cannot
        # be dropped like file cache; it only leaves RAM by moving to swap.
        "shmem": m["Shmem"], "file_cache": cache - m["Shmem"],
        # What can't be handed back on demand: processes plus Shmem. With
        # file_cache and free it adds up to total.
        "in_use": total - free - cache + m["Shmem"],
        "swap_total": m["SwapTotal"], "swap_used": m["SwapTotal"] - m["SwapFree"],
    }


def cpu_jiffies():
    """(busy, total, count): busy and total CPU time in jiffies, summed over
    every CPU since boot, and the number of CPUs. Idle and iowait are idle;
    guest time is already inside user and nice, so it is left out."""
    lines = read("/proc/stat").decode().splitlines()
    ticks = [int(x) for x in lines[0].split()[1:9]]
    total = sum(ticks)
    count = sum(1 for line in lines if re.match(r"cpu\d", line))
    return total - ticks[3] - ticks[4], total, count


_cpu_base = None  # (monotonic time, busy, total) the next reading is measured from
_cpu_count = 0
_cpu_history = deque(maxlen=CPU_HISTORY_LENGTH)  # (monotonic time, busy share of all CPUs)


def cpu_usage():
    """{"busy", "count", "history"}: how many CPUs' worth of time was busy
    since the reading before (2.3 means 230%), the number of CPUs, and every
    reading kept as (monotonic time, busy share of all CPUs), oldest first.
    The first call waits CPU_SAMPLE_SECONDS to have a span to measure; a call
    sooner than that after the last reading takes no new one."""
    global _cpu_base, _cpu_count
    if _cpu_base is None:
        busy, total, _cpu_count = cpu_jiffies()
        _cpu_base = (time.monotonic(), busy, total)
    t0, busy0, total0 = _cpu_base
    wait = CPU_SAMPLE_SECONDS - (time.monotonic() - t0)
    if wait > 0 and not _cpu_history:
        time.sleep(wait)
    if wait <= 0 or not _cpu_history:
        busy, total, _cpu_count = cpu_jiffies()
        if total > total0:
            _cpu_base = (time.monotonic(), busy, total)
            _cpu_history.append((_cpu_base[0], (busy - busy0) / (total - total0)))
    share = _cpu_history[-1][1] if _cpu_history else 0.0
    return {"busy": share * _cpu_count, "count": _cpu_count, "history": list(_cpu_history)}


CONTAINER_CACHE_SECONDS = 30
_container_cache = None


def container_names():
    """Container ID -> name, reused for CONTAINER_CACHE_SECONDS in watch mode."""
    global _container_cache
    if _container_cache and time.monotonic() - _container_cache[0] < CONTAINER_CACHE_SECONDS:
        return _container_cache[1]
    try:
        out = subprocess.run(
            ["docker", "ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}"],
            capture_output=True, text=True, timeout=5,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    names = dict(line.split(None, 1) for line in out.splitlines() if " " in line)
    _container_cache = (time.monotonic(), names)
    return names


def unix_sockets():
    """Socket inode -> path, for the unix sockets bound to a path."""
    sockets = {}
    for line in read("/proc/net/unix").decode(errors="replace").splitlines()[1:]:
        fields = line.split(None, 7)
        if len(fields) == 8 and fields[7].startswith("/"):
            sockets[fields[6]] = fields[7]
    return sockets


def fsmonitor_worktree(pid, sockets):
    """The worktree a git fsmonitor daemon watches, or "". The daemon listens
    on fsmonitor--daemon.ipc in the git dir: <worktree>/.git for a main
    checkout, or <repo>/.git/worktrees/<name> for a linked worktree, whose
    gitdir file holds the path of <worktree>/.git."""
    try:
        fds = os.listdir(f"/proc/{pid}/fd")
    except OSError:
        return ""
    for fd in fds:
        try:
            m = re.fullmatch(r"socket:\[(\d+)\]", os.readlink(f"/proc/{pid}/fd/{fd}"))
        except OSError:
            continue
        path = sockets.get(m.group(1)) if m else None
        if not path or os.path.basename(path) != "fsmonitor--daemon.ipc":
            continue
        git_dir = os.path.dirname(path)
        if linked := read(f"{git_dir}/gitdir").decode(errors="replace").strip():
            return os.path.dirname(linked)
        if os.path.basename(git_dir) == ".git":
            return os.path.dirname(git_dir)
    return ""


def processes():
    me = os.getpid()
    sockets = None  # read once, at the first git fsmonitor daemon
    for d in os.listdir("/proc"):
        if not d.isdigit() or int(d) == me:
            continue
        m = re.search(rb"^VmRSS:\s+(\d+)", read(f"/proc/{d}/status"), re.M)
        if not m or m.group(1) == b"0":
            continue
        comm = read(f"/proc/{d}/comm").decode(errors="replace").strip()
        args = read(f"/proc/{d}/cmdline").replace(b"\0", b" ").decode(errors="replace").strip()
        cg = DOCKER_CG_RE.search(read(f"/proc/{d}/cgroup").decode(errors="replace"))
        try:
            cwd = os.readlink(f"/proc/{d}/cwd")
        except OSError:
            cwd = ""
        worktree = ""
        if comm == "git" and "fsmonitor--daemon" in args:
            if sockets is None:
                sockets = unix_sockets()
            worktree = fsmonitor_worktree(d, sockets)
        yield {
            "rss": int(m.group(1)) * 1024, "comm": comm, "args": args or comm,
            "cid": cg.group(1) if cg else None, "cwd": cwd, "worktree": worktree,
        }


def project_in(text):
    """The project a command line or path points into, or None."""
    if m := WT_RE.search(text):
        return f"{m.group(1)}/{m.group(2)}"
    if m := REPO_RE.search(text):
        return m.group(1)
    if m := CHECKOUT_RE.search(text):
        return m.group(1)
    return None


def project_of(p, names):
    cname = names.get(p["cid"], (p["cid"] or "")[:12]) if p["cid"] else None
    if cname and (m := CONTAINER_WT_RE.match(cname)):
        return f"{m.group(1)}/{m.group(2)}"
    return project_in(p["args"]) or project_in(p["worktree"]) or cname


def program_of(p):
    """A short name for a process outside every project and category: the
    script an interpreter runs (eslint for node .../eslint.js), otherwise the
    process name."""
    words = p["args"].split()
    if words and SCRIPT_HOST_RE.fullmatch(os.path.basename(words[0])):
        script = next((w for w in words[1:] if not w.startswith("-")), None)
        if script:
            return os.path.splitext(os.path.basename(script))[0]
    return p["comm"]


def misc_group(p):
    c, a = p["comm"], p["args"]
    first = a.split()[0] if a else c
    if c == "claude" or c.startswith("claude-shell") or first.endswith("/claude"):
        return "Claude Code"
    if "chrome" in c.lower() or "chromium" in c.lower():
        return "Chrome (Puppeteer)" if "puppeteer" in a else "Chrome"
    if "mcp" in a.lower():
        return "MCP servers"
    if c in ("dockerd", "containerd", "docker-proxy", "runc") or c.startswith("containerd-shim"):
        return "Docker engine"
    if c in ("git", "pnpm", "npm", "npx", "esbuild", "watchman") or "language-server" in a:
        return "Dev tools"
    if c in ("bash", "sh", "zsh", "fish", "nvim", "vim") or c.startswith("tmux"):
        return "Shells, tmux & editors"
    return OTHER_LABEL


def build_groups():
    names = container_names()
    groups = {}
    for p in processes():
        proj = project_of(p, names) or project_in(p["cwd"])
        key = proj or misc_group(p)
        if key == OTHER_LABEL:
            key = program_of(p)
        g = groups.setdefault(key, {"key": key, "project": bool(proj), "rss": 0, "n": 0})
        g["rss"] += p["rss"]
        g["n"] += 1

    ranked = sorted((g for g in groups.values() if g["key"] != OTHER_LABEL),
                    key=lambda g: g["rss"], reverse=True)
    keep = [g for g in ranked if g["rss"] >= FOLD_BELOW][:MAX_GROUPS]
    other = groups.get(OTHER_LABEL) or {
        "key": OTHER_LABEL, "project": False, "rss": 0, "n": 0,
    }
    other_projects = {"key": OTHER_PROJECTS_LABEL, "project": False, "rss": 0, "n": 0}
    for g in ranked:
        if g not in keep:
            fold = other_projects if g["project"] else other
            fold["rss"] += g["rss"]
            fold["n"] += g["n"]
    keep += [fold for fold in (other_projects, other) if fold["rss"]]
    return keep


_pins = {}  # group key -> PALETTE index, for the groups shown on the last frame
_last_pins = {}  # group key -> PALETTE index it had when it was last shown


def pin_colors(shown):
    """Set "color" on each group in shown (at most len(PALETTE) of them,
    biggest first). A group shown on the last frame keeps its color. A newly
    shown group takes the color it had when it was last shown, if that is
    free, and otherwise the first free one in PALETTE_ORDER. With PIN_COLORS
    off, colors go out by size on every frame."""
    if not PIN_COLORS:
        for i, g in enumerate(shown):
            g["color"] = PALETTE[i]
        return
    keys = {g["key"] for g in shown}
    for key in [k for k in _pins if k not in keys]:
        del _pins[key]
    taken = set(_pins.values())
    for g in shown:
        if g["key"] not in _pins:
            last = _last_pins.get(g["key"])
            i = last if last is not None and last not in taken else min(set(range(len(PALETTE))) - taken)
            _pins[g["key"]] = i
            taken.add(i)
        g["color"] = PALETTE[_pins[g["key"]]]
    _last_pins.update(_pins)


# ── render ──────────────────────────────────────────────────────────────────

SHORT_NAMES = {
    "Claude Code": "Claude", "Chrome (Puppeteer)": "Puppeteer", "MCP servers": "MCP",
    "Docker engine": "Docker", "Shells, tmux & editors": "Shells",
}


def short_name(g):
    """A group's name for tight spots: a project's last path part, a
    category's SHORT_NAMES entry, or else the whole key."""
    if g["project"]:
        return g["key"].rpartition("/")[2]
    return SHORT_NAMES.get(g["key"], g["key"])


def label_for(g):
    if g["project"]:
        repo, _, wt = g["key"].rpartition("/")
        return (paint(DIM, repo + "/") if repo else "") + paint(FG, wt, bold=True)
    return paint(FG, g["key"], bold=True)



def dial(title, frac, stops, amount, labels_right=False):
    """A small dial, GAUGE_ROWS rows: the title and amount beside a ring that
    fills to frac along stops over a dim track (an outline would draw two thin
    rails this small), with the percentage in its hole. The text sits left of
    the ring, right-aligned, or with labels_right, right of it. An amount of
    None shows "off" and an empty ring. One color per cell keeps stray
    subpixels out of a ring this thin."""
    frac = min(1.0, max(0.0, frac))
    color = gradient_at(stops, frac)
    ring = sextant_donut(
        gauge_slices(frac, stops), GAUGE_ROWS, round(2 * GAUGE_ROWS * PIE_WIDTH_FACTOR),
        per_cell=True, center=(paint(color, f"{round(100 * frac)}%", bold=True),) if amount else ())
    text = [paint(FG, title, bold=True), paint(color, amount) if amount else paint(AMBER, "off", bold=True)]
    top = (GAUGE_ROWS - len(text)) // 2
    label = lambda k: text[k - top] if 0 <= k - top < len(text) else ""
    if labels_right:
        return [row + "  " + label(k) for k, row in enumerate(ring)]
    return [pad(label(k), 12, right=True) + "  " + row for k, row in enumerate(ring)]


def swap_dial(mi):
    used, total = mi["swap_used"], mi["swap_total"]
    return dial("SWAP", used / total if total else 0, SWAP_GRADIENT,
                f"{used / GiB:.1f} / {total / GiB:.1f} GB" if total else None)


def cpu_dial(cpu, labels_right=False):
    """cpu is as cpu_usage() returns it."""
    busy, count = cpu["busy"], cpu["count"]
    return dial("CPU", busy / count, CPU_GRADIENT, f"{round(100 * busy)}% / {100 * count}%", labels_right)


def span_text(seconds):
    return f"{round(seconds)} s" if seconds < 120 else f"{seconds / 60:.1f} min"


def cpu_history_plot(history, width, rows=CPU_HISTORY_ROWS):
    """A title row, then rows rows of an area chart width cells wide: one
    column per reading of history (as cpu_usage() returns it), newest at the
    right, filled to its busy share of all CPUs in eighth-cell steps over a
    dim track. Each cell takes the CPU_GRADIENT color at its row's height, so
    only busy stretches reach amber and pink. Columns without a reading yet
    show only the track, so the plot's full extent shows from the first
    frame. The title row gives the time the full width covers, at the average
    spacing of the readings shown."""
    shown = history[-width:]
    span = ""
    if len(shown) > 1:
        span = paint(MUTED, "last " + span_text((shown[-1][0] - shown[0][0]) / (len(shown) - 1) * width))
    out = [pad(paint(FG, "CPU USAGE", bold=True), width - vlen(span)) + span]
    levels = [0] * (width - len(shown)) + [round(min(1.0, max(0.0, f)) * rows * 8) for _, f in shown]
    for r in reversed(range(rows)):
        color = gradient_at(CPU_GRADIENT, (r + 0.5) / rows)
        cells = []
        for n in levels:
            k = min(8, max(0, n - 8 * r))
            if PLAIN:
                cells.append(EIGHTHS[k] if k else "░")
            elif k == 0:
                cells.append(paint(TRACK, "█"))
            elif k == 8:
                cells.append(paint(color, "█"))
            else:
                cells.append(paint2(color, TRACK, EIGHTHS[k]))
        out.append("".join(cells))
    return out


def composition(mi, groups):
    """The whole RAM as slices: big groups, then other projects (when there
    are any), other processes, tmpfs, file cache, and free (always the last
    two). Group slices split "used" by RSS share.
    Returns (pie, big, folded): pie items are (bytes, rgb, plain_char,
    painted_label); folded has (short name, RSS) for each slice of groups too
    small to draw on their own, in pie order."""
    rss_total = sum(g["rss"] for g in groups) or 1
    in_use = lambda g: mi["used"] * g["rss"] / rss_total
    big = [g for g in groups
           if g["key"] not in FOLD_LABELS and in_use(g) >= PIE_MIN_SHARE * mi["total"]][:len(PALETTE)]
    pin_colors(big)
    small = [g for g in groups if g not in big]
    projects_rss = sum(g["rss"] for g in small if g["project"] or g["key"] == OTHER_PROJECTS_LABEL)
    rest_rss = sum(g["rss"] for g in small) - projects_rss
    projects = mi["used"] * projects_rss / rss_total
    rest = mi["used"] - sum(in_use(g) for g in big) - projects
    pie = [(in_use(g), g["color"], PIE_CHARS[i % len(PIE_CHARS)], label_for(g))
           for i, g in enumerate(big)]
    folded = []
    if projects_rss:
        pie.append((projects, OTHER_PROJECTS, "~", paint(FG, "Other projects", bold=True)))
        folded.append(("Projects", projects_rss))
    folded.append(("Other", rest_rss))
    pie += [
        (rest, OTHER, "+", paint(FG, "Other processes", bold=True)),
        (mi["shmem"], TMPFS, "▓", paint(MUTED, "tmpfs & shared")),
        (mi["file_cache"], CACHE, "▒", paint(MUTED, "File cache")),
        (mi["free"], None, " ", paint(MUTED, "Free")),
    ]
    return pie, big, folded


FIT_PRIORITY = ("layout", "donut")


def demo_data():
    """Made-up (meminfo, groups, cpu) for screenshots and for trying the layout."""
    named = [("acme/web-app", True, 4.6), ("Claude Code", False, 2.1), ("acme/api-server", True, 1.6),
             ("Chrome", False, 1.1), ("Dev tools", False, 0.9), ("MCP servers", False, 0.6)]
    groups = [{"key": k, "project": p, "rss": gb * GiB, "n": 1} for k, p, gb in named]
    groups.append({"key": OTHER_PROJECTS_LABEL, "project": False, "rss": 0.5 * GiB, "n": 1})
    groups.append({"key": OTHER_LABEL, "project": False, "rss": 0.8 * GiB, "n": 1})
    total, shmem, file_cache = 24 * GiB, 1.2 * GiB, 6.0 * GiB
    used = sum(g["rss"] for g in groups)
    free = total - used - shmem - file_cache
    mi = {"total": total, "free": free, "cache": shmem + file_cache, "used": used, "avail": free + 0.9 * file_cache,
          "shmem": shmem, "file_cache": file_cache, "in_use": used + shmem,
          "swap_total": 3 * GiB, "swap_used": 0.8 * GiB}
    history = [(float(i), 0.22 + 0.05 * math.sin(i / 7) + 0.03 * math.sin(i / 2.3)
                + 0.30 * math.exp(-((i - 262) / 4) ** 2) + 0.55 * math.exp(-((i - 284) / 3) ** 2))
               for i in range(300)]
    history[-1] = (299.0, 2.3 / 8)
    return mi, groups, {"busy": 2.3, "count": 8, "history": history}


def render(max_height=None, interval=None, demo=False):
    """The whole dashboard as one string.

    max_height: keep optional sections, in FIT_PRIORITY order, while they fit
    in that many rows.
    interval: set in watch mode, where the clock also shows seconds.
    demo: draw demo_data() instead of this machine's numbers.
    """
    mi, groups, cpu = demo_data() if demo else (meminfo(), build_groups(), cpu_usage())
    W = max(66, shutil.get_terminal_size((80, 24)).columns)
    inner = W - 4
    sections = []

    def section(name):
        sections.append((name, []))
        return sections[-1][1]

    out = section("header")
    out.append("")
    now = datetime.datetime.now()
    clock = f"{now:%M:%S}" if interval else f"{now:%M}"
    stamp = f"{now:%a %b} {now.day} · {now.hour % 12 or 12}:{clock} {'a.m.' if now.hour < 12 else 'p.m.'}"
    title = paint(COLORS["blue"], "▍") + paint(FG, " MEMAUDIT", bold=True)
    out.append("  " + pad(title, inner - len(stamp)) + paint(MUTED, stamp))
    out.append("  " + rule(inner))
    out.append("")

    pct = lambda part, whole: f"{round(100 * part / whole)}%" if whole else "–"
    pie, big, folded = composition(mi, groups)
    cache_slice = len(pie) - 2
    rings = sextant_donut([(v, rgb, ch) for v, rgb, ch, _ in pie], PIE_ROWS,
                          round(2 * PIE_ROWS * PIE_WIDTH_FACTOR), outline={cache_slice}, center=(
        paint(FG, pct(mi["in_use"], mi["total"]), bold=True),
        paint(DIM, "in use"),
        paint(MUTED, size(mi["in_use"])),
    ))
    names = [label + (paint(DIM, " (can be freed)") if i == cache_slice else "")
             for i, (*_, label) in enumerate(pie)]
    lw = max(vlen(n) for n in names)
    legend = [
        (paint(EMPTY, "··") if rgb is None else ch * 2 if PLAIN
         else paint(rgb, "▏▕") if i == cache_slice else paint(rgb, "██"))
        + "  " + pad(names[i], lw) + "  "
        + pad(paint(FG if i < len(big) or rgb is None else MUTED, pct(v, mi["total"]), bold=rgb is None),
              4, right=True)
        for i, (v, rgb, ch, label) in enumerate(pie)
    ]
    # When the dials fit right of the legend, they stack in the top right
    # corner with the CPU history filling the room under them, and the legend
    # sits beside the donut. In a narrower terminal only the swap dial stays in
    # the corner, the legend starts under it, and a row below the donut and the
    # legend holds the CPU dial (labels on its right) and then the history.
    legend_x = vlen(rings[0]) + 4
    swap = swap_dial(mi)
    room = inner - legend_x - max(vlen(entry) for entry in legend) - CORNER_GAP
    if room >= max(vlen(row) for row in swap + cpu_dial(cpu)):
        corner = swap + [""] + cpu_dial(cpu) + [""] + cpu_history_plot(cpu["history"], room)
        first, below = max(0, (len(rings) - len(legend)) // 2), []
    else:
        corner = swap
        first = max((len(rings) - len(legend)) // 2, len(corner) - 2)
        cpu_rows = cpu_dial(cpu, labels_right=True)
        cpu_w = max(vlen(row) for row in cpu_rows) + CORNER_GAP
        plot = cpu_history_plot(cpu["history"], inner - cpu_w)
        below = [""] + [pad(c, cpu_w) + p for c, p in zip_longest(cpu_rows, plot, fillvalue="")]

    out = section("donut")
    lines = [paint(FG, "MEMORY USAGE", bold=True), ""] + rings
    lines += [""] * max(0, len(corner) - len(lines), 2 + first + len(legend) - len(lines))
    for k, entry in enumerate(legend):
        row = 2 + first + k
        lines[row] = pad(lines[row], legend_x) + entry
    for k, block in enumerate(corner):
        if block:
            lines[k] = pad(lines[k], inner - vlen(block)) + block
    lines += below
    out.extend("  " + line.rstrip() for line in lines)
    out.append("")

    out = section("layout")
    amounts = [size(g["rss"]) for g in big] + [size(rss) for _, rss in folded]
    amounts += [size(mi["shmem"]), size(mi["file_cache"]), size(mi["free"])]
    tags = ([t.lower() for t in [short_name(g) for g in big] + [tag for tag, _ in folded]]
            + ["tmpfs", "cache"] if BAR_NAMES else ())
    rows = callout_bar(
        [(v, rgb, ch, label, amt) for (v, rgb, ch, label), amt in zip(pie, amounts)], inner, tags=tags)
    out.append("  " + paint(FG, "RAM LAYOUT", bold=True))
    out.append("")
    out.extend("  " + row for row in scale(mi["total"], inner) + rows)
    out.append("")

    if max_height:
        by_name = dict(sections)
        keep = {"header"}
        room = max_height - sum(len(by_name[n]) for n in keep)
        for name in FIT_PRIORITY:
            if len(by_name[name]) <= room:
                keep.add(name)
                room -= len(by_name[name])
        sections = [(n, by_name[n]) for n, _ in sections if n in keep]
    return "\n".join(line for _, lines in sections for line in lines)


def clip(s, n):
    """Cut a painted line to n visible characters."""
    out, seen = [], 0
    for tok in re.split(r"(\x1b\[[0-9;]*m)", s):
        if tok.startswith("\x1b["):
            out.append(tok)
            continue
        take = tok[: max(0, n - seen)]
        out.append(take)
        seen += len(take)
        if seen >= n:
            break
    return "".join(out) + ("" if PLAIN else "\x1b[0m")


class Resized(Exception):
    pass


def watch(interval, demo=False):
    """Redraw the dashboard in the alternate screen every interval seconds."""
    def on_winch(*_):
        raise Resized

    def on_term(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGWINCH, on_winch)
    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGHUP, on_term)
    sys.stdout.write("\x1b[?1049h\x1b[?25l")
    try:
        while True:
            try:
                cols, rows = shutil.get_terminal_size((80, 24))
                lines = render(max_height=rows, interval=interval, demo=demo).split("\n")[:rows]
                sys.stdout.write("\x1b[H" + "\n".join(clip(l, cols) + "\x1b[K" for l in lines) + "\x1b[J")
                sys.stdout.flush()
                time.sleep(interval)
            except Resized:
                continue
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGWINCH, signal.SIG_DFL)
        sys.stdout.write("\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()


PANE_TAG = "@memaudit"
PANE_WIDTH = 84


def open_pane(interval):
    """Show the live view in a tmux pane beside the current one, reusing an
    existing memaudit pane in this window (restarted so it runs current code)."""
    if not os.environ.get("TMUX"):
        sys.exit("memaudit: --pane needs to run inside tmux")
    cmd = f"{shlex.quote(sys.executable)} {shlex.quote(os.path.realpath(__file__))} --interval {interval:g}"
    target = os.environ.get("TMUX_PANE", "")
    panes = subprocess.run(
        ["tmux", "list-panes", "-t", target, "-F", f"#{{pane_id}} #{{{PANE_TAG}}}"],
        capture_output=True, text=True,
    ).stdout.split("\n")
    existing = next((p.split()[0] for p in panes if p.endswith(" 1")), None)
    if existing:
        subprocess.run(["tmux", "respawn-pane", "-k", "-t", existing, cmd], check=True)
        print(f"memaudit: restarted pane {existing}")
        return
    pane = subprocess.run(
        ["tmux", "split-window", "-h", "-d", "-l", str(PANE_WIDTH), "-t", target, "-P", "-F", "#{pane_id}", cmd],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    subprocess.run(["tmux", "set-option", "-p", "-t", pane, PANE_TAG, "1"], check=True)
    print(f"memaudit: opened pane {pane}")


def palette_view():
    """The color preference order, with the group each color is on right now."""
    taken = {g["color"]: g for g in composition(meminfo(), build_groups())[1]}
    sw = lambda rgb, ch="█": ch * 6 if PLAIN else paint(rgb, ch * 6)
    out = ["", "  " + paint(FG, "COLOR PREFERENCES", bold=True)
           + paint(DIM, "   shuffled every run; biggest group takes #1, next takes #2, …; the live view keeps them"), ""]
    for i, name in enumerate(PALETTE_ORDER, 1):
        rgb = COLORS[name]
        g = taken.get(rgb)
        who = label_for(g) if g else paint(DIM, "(unused right now)")
        out.append(f"  {paint(MUTED, f'{i:>2}')}  {sw(rgb)}  {paint(rgb, f'{name:<7}', bold=True)}"
                   f" {paint(DIM, '#%02x%02x%02x' % rgb)}   {who}")
    out += ["", "  " + paint(FG, "FIXED", bold=True)]
    for rgb, ch, name, what in [
        (OTHER_PROJECTS, "█", "pewter", "Other projects (project groups too small to draw on their own)"),
        (OTHER, "█", "gray", "Other processes (the rest of the groups too small to draw on their own)"),
        (TMPFS, "█", "bronze", "tmpfs & shared"),
        (CACHE, "█", "slate", "File cache"),
        (EMPTY, "░", "shade", "Free (bar and swap); transparent in the donut"),
    ]:
        out.append(f"      {sw(rgb, ch)}  {paint(rgb, f'{name:<7}', bold=True)}"
                   f" {paint(DIM, '#%02x%02x%02x' % rgb)}   {paint(MUTED, what)}")
    out.append("")
    return "\n".join(out)


def main():
    parser = argparse.ArgumentParser(
        prog="memaudit",
        description="Live memory dashboard: a donut of what holds the RAM, swap and CPU rings, "
                    "a CPU history plot, and a RAM layout bar with callouts. Redraws until Ctrl+C.")
    parser.add_argument("--no-watch", action="store_true",
                        help="print once and exit (also what happens when output is not a terminal)")
    parser.add_argument("--interval", type=float, default=1.0, metavar="SECONDS",
                        help="seconds between redraws (default 1, minimum 0.5)")
    parser.add_argument("--pane", action="store_true",
                        help="open the live view in a tmux pane beside this one, or restart the open one")
    parser.add_argument("--palette", action="store_true",
                        help="show a random group color order (each run shuffles it) and which group has each color")
    parser.add_argument("--demo", action="store_true",
                        help="draw made-up numbers instead of this machine's (for screenshots)")
    parser.add_argument("--plain", action="store_true",
                        help="no ANSI colors (the NO_COLOR environment variable does the same)")
    args = parser.parse_args()
    global PLAIN
    PLAIN = PLAIN or args.plain
    interval = max(0.5, args.interval)
    if args.pane:
        open_pane(interval)
    elif args.palette:
        print(palette_view())
    elif args.no_watch or not sys.stdout.isatty():
        print(render(demo=args.demo))
    else:
        watch(interval, args.demo)


if __name__ == "__main__":
    main()
