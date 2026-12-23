#!/usr/bin/env bash
# Install this uyanArch component into ~/.config.
#
#   ./install.sh               copy the files into ~/.config (backing up anything they replace)
#   ./install.sh --link        symlink them instead, so a `git pull` here updates the live config
#   ./install.sh --dry-run     show what would happen, change nothing
#   ./install.sh --enable      also enable this component's systemd user units
#
# Never runs sudo: missing packages are listed with the command to install them.
# Undo with ./uninstall.sh (restores the backup this run makes).
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=repo.env
. "$here/repo.env"

mode=copy dry=0 enable=0
for a in "$@"; do
  case "$a" in
    --link) mode=link ;;
    --dry-run|-n) dry=1 ;;
    --enable) enable=1 ;;
    -h|--help) sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $a (see --help)" >&2; exit 2 ;;
  esac
done

config="${XDG_CONFIG_HOME:-$HOME/.config}"
stamp="$(date +%Y%m%d-%H%M%S)"
backup="$config/uyanarch-backup/$REPO-$stamp"
bold=$'\e[1m' dim=$'\e[2m' yellow=$'\e[33m' green=$'\e[32m' off=$'\e[0m'
[ -t 1 ] || bold='' dim='' yellow='' green='' off=''

say() { printf '%s\n' "$*"; }
run() { if [ "$dry" = 1 ]; then say "${dim}would: $*${off}"; else "$@"; fi; }

say "${bold}uyanArch · $REPO${off}  ($mode → $config)"

# 1. packages ---------------------------------------------------------------
missing=() aur_missing=()
if command -v pacman >/dev/null 2>&1; then
  for p in ${DEPS[@]+"${DEPS[@]}"}; do pacman -Qq "$p" >/dev/null 2>&1 || missing+=("$p"); done
  for p in ${AUR_DEPS[@]+"${AUR_DEPS[@]}"}; do pacman -Qq "$p" >/dev/null 2>&1 || aur_missing+=("$p"); done
  if [ ${#missing[@]} -gt 0 ]; then
    say "${yellow}Missing packages:${off} ${missing[*]}"
    say "  install them with:  sudo pacman -S --needed ${missing[*]}"
  fi
  if [ ${#aur_missing[@]} -gt 0 ]; then
    say "${yellow}Optional AUR packages:${off} ${aur_missing[*]}"
    say "  e.g.  yay -S ${aur_missing[*]}   (the features that need them stay off without them)"
  fi
  [ ${#missing[@]} -eq 0 ] && [ ${#aur_missing[@]} -eq 0 ] && say "${green}✓${off} packages"
else
  say "${yellow}pacman not found${off}: this was built for Arch Linux; package names are listed in README.md"
fi

# 2. sibling components -------------------------------------------------------
[ -n "${UYANARCH_ALL:-}" ] && NEEDS=()   # the hub is installing every component anyway
for pair in ${NEEDS[@]+"${NEEDS[@]}"}; do
  dir="${pair%%:*}" repo="${pair#*:}"
  [ -d "$config/$dir" ] || say "${yellow}Needs $repo${off} (~/.config/$dir is missing): https://github.com/hanzoolo/$repo"
done

# 3. files ------------------------------------------------------------------
cd "$here/config"
new=0 replaced=0 same=0
log=()
while IFS= read -r -d '' f; do
  rel="${f#./}" dest="$config/$rel"
  if [ "$mode" = link ]; then
    if [ -L "$dest" ] && [ "$(readlink "$dest")" = "$here/config/$rel" ]; then same=$((same+1)); continue; fi
  elif [ -e "$dest" ] && cmp -s "$f" "$dest"; then
    same=$((same+1)); continue
  fi
  if [ -e "$dest" ] || [ -L "$dest" ]; then
    run mkdir -p "$backup/$(dirname "$rel")"
    run cp -a "$dest" "$backup/$rel"
    log+=("replaced $rel"); replaced=$((replaced+1))
  else
    log+=("new $rel"); new=$((new+1))
  fi
  run mkdir -p "$(dirname "$dest")"
  if [ "$mode" = link ]; then
    run ln -sfn "$here/config/$rel" "$dest"
  else
    [ -L "$dest" ] && run rm -f "$dest"
    run cp -a "$f" "$dest"
  fi
done < <(find . \( -type f -o -type l \) -print0 | sort -z)

if [ ${#log[@]} -gt 0 ] && [ "$dry" = 0 ]; then
  mkdir -p "$backup"
  printf '%s\n' "${log[@]}" > "$backup/installed.txt"
fi
say "${green}✓${off} files: $new new, $replaced replaced (backed up), $same already up to date"
[ "$replaced" -gt 0 ] && [ "$dry" = 0 ] && say "  backup: $backup"

# 4. systemd user units -----------------------------------------------------
if [ ${#UNITS[@]} -gt 0 ] && command -v systemctl >/dev/null 2>&1; then
  run systemctl --user daemon-reload || true
  if [ "$enable" = 1 ]; then
    for u in "${UNITS[@]}"; do run systemctl --user enable --now "$u" || say "${yellow}could not enable $u${off}"; done
  else
    say "Background services (enable when you're ready):"
    say "  systemctl --user enable --now ${UNITS[*]}"
  fi
fi

# 5. component-specific setup (repo.env may define post_install) --------------
if declare -F post_install >/dev/null; then
  if [ "$dry" = 1 ]; then say "${dim}would: run this component's post-install step${off}"; else post_install; fi
fi

[ -n "${NEXT:-}" ] && say "" && say "${bold}Next:${off} $NEXT"
exit 0
