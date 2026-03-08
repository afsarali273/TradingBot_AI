#!/bin/bash
# Log Rotation Script for stdout/stderr logs not managed by Python logging
# =========================================================================
# These logs are written by shell redirects (nohup >> logs/ui_stdout.log)
# and won't be auto-rotated by Python's RotatingFileHandler.
#
# Run this manually or via cron to rotate large stdout logs:
#   */30 * * * * /path/to/TradingBot/scripts/rotate_logs.sh
#
# Rotation policy: Keep 10MB max per file, 5 backups

MAX_SIZE_BYTES=$((10 * 1024 * 1024))  # 10 MB
BACKUP_COUNT=5
LOG_DIR="$(cd "$(dirname "$0")/.." && pwd)/logs"

rotate_if_large() {
    local logfile="$1"
    
    if [ ! -f "$logfile" ]; then
        return
    fi
    
    local size=$(stat -f%z "$logfile" 2>/dev/null || stat -c%s "$logfile" 2>/dev/null)
    
    if [ "$size" -gt "$MAX_SIZE_BYTES" ]; then
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] Rotating $logfile (${size} bytes > ${MAX_SIZE_BYTES} limit)"
        
        # Rotate backups: .5 -> delete, .4 -> .5, .3 -> .4, etc.
        for i in $(seq $((BACKUP_COUNT - 1)) -1 1); do
            if [ -f "${logfile}.${i}" ]; then
                mv "${logfile}.${i}" "${logfile}.$((i + 1))"
            fi
        done
        
        # Current log becomes .1
        mv "$logfile" "${logfile}.1"
        
        # Create new empty log
        touch "$logfile"
        
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] ✓ Rotated: $logfile -> ${logfile}.1"
    fi
}

# Rotate stdout/stderr logs
rotate_if_large "$LOG_DIR/ui_stdout.log"
rotate_if_large "$LOG_DIR/ai_engine_stdout.log"
rotate_if_large "$LOG_DIR/mcp_stdout.log"

# Clean up JSONL logs if too large (keep last 10,000 lines)
for jsonl in "$LOG_DIR"/*.jsonl; do
    if [ -f "$jsonl" ]; then
        line_count=$(wc -l < "$jsonl")
        if [ "$line_count" -gt 10000 ]; then
            echo "[$(date '+%Y-%m-%d %H:%M:%S')] Trimming $jsonl (${line_count} lines > 10k limit)"
            tail -10000 "$jsonl" > "${jsonl}.tmp" && mv "${jsonl}.tmp" "$jsonl"
            echo "[$(date '+%Y-%m-%d %H:%M:%S')] ✓ Trimmed: $jsonl to 10,000 lines"
        fi
    fi
done

echo "[$(date '+%Y-%m-%d %H:%M:%S')] Log rotation check complete"
