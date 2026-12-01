#!/bin/sh
# Select this host's installer role without changing the Python installer's gates.
set -eu

if ! current_uid=$(id -u) || [ "$current_uid" != "0" ]; then
    printf '%s\n' 'Please run this script with sudo: sudo ./install.sh' >&2
    exit 1
fi

# Resolve companions relative to this script, including checkout paths with spaces.
script_directory=$(CDPATH= cd -P -- "$(dirname -- "$0")" && pwd -P)
if ! command -v python3 >/dev/null 2>&1; then
    printf '%s\n' 'Python 3 is required. Install python3, then rerun sudo ./install.sh.' >&2
    exit 1
fi
if [ ! -f "$script_directory/install.py" ]; then
    printf '%s\n' 'install.py is missing. Run install.sh from a complete media-manager checkout.' >&2
    exit 1
fi

# A failed hostname lookup must prompt rather than use partial output or guess.
if ! detected_hostname=$(hostname 2>/dev/null); then
    detected_hostname=''
fi
detected_hostname=$(printf '%s' "$detected_hostname" | LC_ALL=C tr '[:upper:]' '[:lower:]')
case "$detected_hostname" in
    filer|omv|openmediavault) role='omv' ;;
    mediamanager|media-manager|media) role='media' ;;
    *) role=$(python3 "$script_directory/scripts/install_prompts.py") ;;
esac

# Only fixed roles may cross into the installer; never evaluate hostname/input text.
case "$role" in
    media|omv) ;;
    *) printf '%s\n' 'Host selection failed; installer not started.' >&2; exit 1 ;;
esac
printf 'Starting the %s installer.\n' "$role"
# Preserve supported Python installer flags, signals and its final exit status.
exec python3 "$script_directory/install.py" "$role" "$@"
