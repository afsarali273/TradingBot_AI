# Log Management & Rotation

## Current Log Files & Sizes

```bash
logs/
├── ui_stdout.log           # 580KB - UI server stdout/stderr
├── ai_engine.log           # 324KB - AI engine operations
├── agent_activity.log      # 132KB - Autonomous agent activity
├── agent_decisions.jsonl   # 132KB - Agent decision history
├── ai_decisions.jsonl      #  24KB - AI model decisions
├── ui_server.log           #   4KB - UI server events
├── ai_engine_stdout.log    #   0B  - AI engine stdout (unused)
└── mcp_stdout.log          #   0B  - MCP server stdout (unused)
```

## Automatic Rotation (Python Logs)

**Enabled for:**
- `ai_engine.log` - Rotates automatically via `RotatingFileHandler`
- `agent_activity.log` - Rotates automatically via `RotatingFileHandler`

**Rotation Policy:**
- **Max file size:** 10 MB per log file
- **Backups kept:** 5 rotated files (`.log.1`, `.log.2`, `.log.3`, `.log.4`, `.log.5`)
- **Total disk usage:** ~60 MB max per log file (10MB × 6 files)
- **Behavior:** When a log reaches 10MB, it's renamed to `.log.1`, previous backups shift up, oldest is deleted

**Implementation:**
```python
# ai_engine/config.py
from logging.handlers import RotatingFileHandler
file_handler = RotatingFileHandler(
    "logs/ai_engine.log",
    maxBytes=10 * 1024 * 1024,  # 10 MB
    backupCount=5
)
```

## Manual Rotation (stdout/stderr Logs)

**For logs written via shell redirect** (e.g., `nohup >> logs/ui_stdout.log`):

### Run rotation script manually:
```bash
./scripts/rotate_logs.sh
```

### Or set up automatic rotation via cron:
```bash
# Edit crontab
crontab -e

# Add this line to rotate every 30 minutes:
*/30 * * * * /Users/afsarali/AI_POC/TradingBot/scripts/rotate_logs.sh
```

**What the script does:**
1. Checks `ui_stdout.log`, `ai_engine_stdout.log`, `mcp_stdout.log`
2. If file > 10MB, rotates: `file.log` → `file.log.1` (keeps 5 backups)
3. Trims JSONL files to last 10,000 lines if they grow too large

## JSONL Log Trimming

**Decision logs** (`*.jsonl`) are trimmed to keep last 10,000 entries when they exceed that limit.

**Size estimates:**
- 10,000 lines ≈ 1-2 MB for typical JSON log entries
- Keeps ~7-14 days of history at 1-min cycle intervals

## Monitoring Log Sizes

Check current sizes:
```bash
du -h logs/* | sort -h
```

View rotation history:
```bash
ls -lh logs/*.log*
```

Check rotation script logs:
```bash
./scripts/rotate_logs.sh 2>&1 | tee -a logs/rotation.log
```

## Best Practices

1. **Monitor disk usage periodically:**
   ```bash
   df -h .
   ```

2. **Run manual rotation before long-running tests:**
   ```bash
   ./scripts/rotate_logs.sh
   ```

3. **Set up cron for production:** Add the cron job to automatically rotate every 30 min

4. **Archive old logs:** Backups (`.log.1`, `.log.2`, etc.) can be compressed or moved:
   ```bash
   gzip logs/*.log.[2-5]
   mv logs/*.log.*.gz archive/
   ```

5. **Emergency cleanup:** If disk space critical:
   ```bash
   # Delete all backup logs (keeps only current .log files)
   rm logs/*.log.[1-9]*
   
   # Truncate current logs (CAREFUL - loses data!)
   truncate -s 0 logs/*.log
   ```

## Disk Usage Estimates

**Maximum disk usage (if all files at max size):**
- `ai_engine.log`: 60 MB (10MB × 6 files)
- `agent_activity.log`: 60 MB (10MB × 6 files)
- `ui_stdout.log`: 60 MB (10MB × 6 files) - *manual rotation*
- `agent_decisions.jsonl`: 2 MB (trimmed to 10k lines)
- `ai_decisions.jsonl`: 2 MB (trimmed to 10k lines)
- **Total:** ~184 MB maximum

**Typical usage (active trading):**
- ~100-200 MB total log space
- Grows ~50-100 MB per week without rotation
- With rotation: stable at ~100-150 MB

## Troubleshooting

**Q: Logs still growing beyond 10MB?**
- Check if rotation is enabled: `grep RotatingFileHandler ai_engine/*.py`
- Restart services to activate handlers: `pkill ui_server; ./scripts/restart_ai.sh`
- Run manual rotation: `./scripts/rotate_logs.sh`

**Q: Old backup files not being deleted?**
- Verify `backupCount=5` in `RotatingFileHandler` config
- Check file permissions: `ls -la logs/`

**Q: JSONL files growing too large?**
- Run rotation script: `./scripts/rotate_logs.sh`
- Adjust trim limit in script if needed (default: 10,000 lines)

---

**Last Updated:** 2026-03-08  
**Rotation Status:** ✓ Automatic rotation enabled for Python logs  
**Manual Script:** `scripts/rotate_logs.sh` (ready to use)
