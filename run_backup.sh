#!/bin/bash
#
# Zoom Backup Wrapper - Auto-restart with exponential backoff
#
# Features:
# - Auto-restart on failure
# - Exponential backoff between retries
# - Disk availability check
# - Graceful shutdown (Ctrl+C)
#
# Usage:
#   ./run_backup.sh              # Start with auto-restart
#   ./run_backup.sh --scan-only  # Scan only
#   ./run_backup.sh --status     # Show statistics
#

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_SCRIPT="$SCRIPT_DIR/zoom_backup.py"
WRAPPER_LOG="$SCRIPT_DIR/wrapper.log"
MAIN_LOG="$SCRIPT_DIR/zoom_backup.log"

# Restart settings
MAX_RETRIES=100          # Max restart attempts
INITIAL_DELAY=10         # Initial delay (seconds)
MAX_DELAY=300            # Max delay (5 minutes)
SUCCESS_RESET_TIME=3600  # Reset counter after 1 hour of successful operation

log() {
    local timestamp=$(date '+%Y-%m-%d %H:%M:%S')
    echo "[$timestamp] $1" | tee -a "$WRAPPER_LOG"
}

log_info() {
    log "[INFO] $1"
}

log_success() {
    log "[SUCCESS] $1"
}

log_warning() {
    log "[WARNING] $1"
}

log_error() {
    log "[ERROR] $1"
}

# Check Python script exists
if [ ! -f "$PYTHON_SCRIPT" ]; then
    log_error "Script not found: $PYTHON_SCRIPT"
    exit 1
fi

# Check config exists
if [ ! -f "$SCRIPT_DIR/config.json" ]; then
    log_error "Config not found: $SCRIPT_DIR/config.json"
    log_error "Copy config.example.json to config.json and fill in your credentials"
    exit 1
fi

# Get storage path from config
get_storage_path() {
    python3 -c "import json; print(json.load(open('$SCRIPT_DIR/config.json'))['storage']['base_path'])" 2>/dev/null
}

# Check disk availability
check_disk() {
    local storage_path=$(get_storage_path)
    if [ -z "$storage_path" ]; then
        log_error "Cannot read storage path from config"
        return 1
    fi

    # Get mount point
    local mount_point="$storage_path"
    while [ ! -d "$mount_point" ] && [ "$mount_point" != "/" ]; do
        mount_point=$(dirname "$mount_point")
    done

    if [ ! -d "$storage_path" ] && [ ! -d "$mount_point" ]; then
        log_error "Storage path not accessible: $storage_path"
        return 1
    fi

    return 0
}

# Main run function
run_backup() {
    local retry_count=0
    local current_delay=$INITIAL_DELAY
    local args="$@"

    log_info "=========================================="
    log_info "Starting Zoom Backup with auto-restart"
    log_info "Arguments: ${args:-'(none)'}"
    log_info "Max restarts: $MAX_RETRIES"
    log_info "=========================================="

    while [ $retry_count -lt $MAX_RETRIES ]; do
        # Check disk before starting
        if ! check_disk; then
            log_warning "Waiting for disk... (30 sec)"
            sleep 30
            continue
        fi

        local start_time=$(date +%s)

        log_info "Attempt #$((retry_count + 1)): starting script..."

        # Run Python script
        python3 "$PYTHON_SCRIPT" $args
        local exit_code=$?

        local end_time=$(date +%s)
        local duration=$((end_time - start_time))

        # Analyze result
        if [ $exit_code -eq 0 ]; then
            log_success "Script finished successfully (code: 0)"
            log_success "Runtime: ${duration} sec"

            # If --scan-only or --status, just exit
            if [[ "$args" == *"--scan-only"* ]] || [[ "$args" == *"--status"* ]]; then
                exit 0
            fi

            # Check if there's more to download
            local pending=$(python3 "$PYTHON_SCRIPT" --status 2>/dev/null | grep -E "Pending|pending" | grep -oE "[0-9]+" | head -1)
            local downloading=$(python3 "$PYTHON_SCRIPT" --status 2>/dev/null | grep -E "Downloading|downloading" | grep -oE "[0-9]+" | head -1)
            local remaining=$((${pending:-0} + ${downloading:-0}))

            if [ "$remaining" -eq 0 ]; then
                log_success "All files downloaded! Exiting."
                exit 0
            fi

            log_info "Files remaining: $remaining. Continuing..."
            retry_count=0
            current_delay=$INITIAL_DELAY
            continue
        fi

        # Script crashed
        log_error "Script exited with error (code: $exit_code)"
        log_error "Runtime before crash: ${duration} sec"

        # If ran for a long time, reset counter
        if [ $duration -gt $SUCCESS_RESET_TIME ]; then
            log_info "Script ran > 1 hour, resetting retry counter"
            retry_count=0
            current_delay=$INITIAL_DELAY
        else
            retry_count=$((retry_count + 1))
        fi

        if [ $retry_count -ge $MAX_RETRIES ]; then
            log_error "Max retries reached ($MAX_RETRIES)"
            log_error "Check logs: $MAIN_LOG"
            exit 1
        fi

        log_warning "Restarting in ${current_delay} sec... (attempt $retry_count/$MAX_RETRIES)"
        sleep $current_delay

        # Exponential backoff
        current_delay=$((current_delay * 2))
        if [ $current_delay -gt $MAX_DELAY ]; then
            current_delay=$MAX_DELAY
        fi
    done
}

# Signal handlers
cleanup() {
    log_warning "Received stop signal..."
    exit 0
}

trap cleanup SIGINT SIGTERM

# Show help
show_help() {
    echo ""
    echo "Zoom Backup Wrapper - auto-restart on failure"
    echo ""
    echo "Usage:"
    echo "  ./run_backup.sh              # Start download with auto-restart"
    echo "  ./run_backup.sh --scan-only  # Scan only (no auto-restart)"
    echo "  ./run_backup.sh --status     # Show statistics"
    echo "  ./run_backup.sh --resume     # Resume download"
    echo "  ./run_backup.sh --help       # This help"
    echo ""
    echo "Logs:"
    echo "  Wrapper: $WRAPPER_LOG"
    echo "  Main:    $MAIN_LOG"
    echo ""
    echo "Watch logs in real-time:"
    echo "  tail -f $MAIN_LOG"
    echo ""
}

# Entry point
if [[ "$1" == "--help" ]] || [[ "$1" == "-h" ]]; then
    show_help
    exit 0
fi

run_backup "$@"
