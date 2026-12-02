#!/usr/bin/env bash
# Install memaudit from this checkout by symlinking, so the checkout stays the
# source of truth:
#   ~/.claude/skills/memaudit -> this folder   (the Claude Code skill)
#   ~/.local/bin/memaudit     -> memaudit.py   (the command)
# Safe to rerun. An existing real folder or file at either spot is moved into
# ~/.cache/memaudit-install-backup-<timestamp>/ instead of being deleted (kept
# out of ~/.claude/skills so it can't load as a second copy of the skill).
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
backup="$HOME/.cache/memaudit-install-backup-$(date +%Y%m%d-%H%M%S)"

link() {
    local target="$1" link_path="$2"
    mkdir -p "$(dirname "$link_path")"
    if [ -L "$link_path" ]; then
        rm "$link_path"
    elif [ -e "$link_path" ]; then
        mkdir -p "$backup"
        mv "$link_path" "$backup/"
        echo "moved existing $link_path into $backup/"
    fi
    ln -s "$target" "$link_path"
    echo "$link_path -> $target"
}

link "$repo" "$HOME/.claude/skills/memaudit"
link "$repo/memaudit.py" "$HOME/.local/bin/memaudit"

case ":$PATH:" in
    *":$HOME/.local/bin:"*) ;;
    *) echo "note: $HOME/.local/bin is not on PATH, so the memaudit command won't be found" ;;
esac
