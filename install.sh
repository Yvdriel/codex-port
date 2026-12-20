#!/bin/sh
set -eu
root=$(CDPATH= cd -P -- "$(dirname -- "$0")" && pwd)
dest="$HOME/.agents/skills"
mkdir -p "$dest"
for src in "$root"/skills/port-*; do
    link="$dest/${src##*/}"
    if [ -e "$link" ] || [ -L "$link" ]; then
        if [ "$(readlink "$link" || true)" != "$src" ]; then
            echo "Existing skill at $link. No changes made." >&2
            exit 1
        fi
    fi
done
for src in "$root"/skills/port-*; do
    link="$dest/${src##*/}"
    [ -L "$link" ] || ln -s "$src" "$link"
    printf '%s -> %s\n' "$link" "$src"
done
