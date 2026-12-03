#!/usr/bin/env bash
# Run from the repository root. Keep preflight and the confirmed run separate.
set -euo pipefail
umask 077

usage() {
    printf '%s\n' \
        'Usage:' \
        '  bash scripts/broker_inspection.sh preflight <workflow-id> <version> <serial>' \
        '  bash scripts/broker_inspection.sh run <run-dir> <broker-profile> --confirm-side-effect' >&2
    exit 2
}

log_command() {
    local label=$1 status=0
    shift
    printf '\n--- %s ---\n' "$label" | tee -a "$run_dir/console.log"
    PYTHONUNBUFFERED=1 NO_COLOR=1 "$@" 2>&1 | tee -a "$run_dir/console.log" || status=$?
    printf '%s: exit %d\n' "$label" "$status" | tee -a "$run_dir/console.log"
    return "$status"
}

case "${1:-}" in
    preflight)
        [[ $# == 4 ]] || usage
        workflow=$2 version=$3 device=$4
        [[ $workflow =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*$ && $version =~ ^[1-9][0-9]*$ ]] || usage
        [[ -n $device && $device != *$'\n'* ]] || usage
        stamp=$(TZ=Asia/Shanghai date +%Y-%m-%d_%H-%M-%S)
        runs_dir="workflows/$workflow/runs/${stamp%%_*}"
        mkdir -p "$runs_dir"
        run_dir=$(mktemp -d "$runs_dir/${stamp}_XXXXXXXX")
        : > "$run_dir/console.log"
        printf 'Run directory: %s\nConsole log: %s/console.log\n' "$run_dir" "$run_dir"
        log_command 'adb devices' adb devices
        log_command 'mobilerun doctor' uv run mobilerun doctor --device "$device"
        log_command 'workflow validate' uv run mobilerun workflow validate "$workflow" --version "$version"
        log_command 'workflow inspect' uv run mobilerun workflow inspect "$workflow" --version "$version"
        printf '%s\n' "$version" "$device" > "$run_dir/.preflight"
        ;;
    run)
        [[ $# == 4 && $4 == --confirm-side-effect ]] || usage
        run_dir=${2%/}
        broker=$3
        [[ $run_dir =~ ^workflows/([a-zA-Z0-9][a-zA-Z0-9._-]*)/runs/([0-9]{4}-[0-9]{2}-[0-9]{2}/)?([a-zA-Z0-9][a-zA-Z0-9._-]*)$ ]] || usage
        workflow=${BASH_REMATCH[1]} bucket=${BASH_REMATCH[2]} run_id=${BASH_REMATCH[3]}
        [[ -z $bucket || $run_id == "${bucket%/}_"* ]] || usage
        if [[ ! -f $run_dir/.preflight || ! -f $run_dir/console.log ]]; then
            printf 'No completed preflight in %s.\n' "$run_dir" >&2
            exit 2
        fi
        { IFS= read -r version; IFS= read -r device; } < "$run_dir/.preflight"
        # Claim the attempt before appending, including if the CLI later fails validation.
        if ! mkdir "$run_dir/.broker-run-attempt"; then
            printf 'This inspection directory has already been used: %s\n' "$run_dir" >&2
            exit 2
        fi
        printf 'Console log: %s/console.log\n' "$run_dir"
        log_command 'workflow broker-run' uv run mobilerun workflow broker-run \
            --workflow "$workflow" --run-id "$run_id" --broker "$broker" \
            --version "$version" --device "$device" --confirm-side-effect --on-divergence recover
        ;;
    *) usage ;;
esac
