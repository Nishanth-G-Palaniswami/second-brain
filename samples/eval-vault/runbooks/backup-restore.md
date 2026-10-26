# Backup and restore

Nightly backup of the vault with restic.

## Schedule
`restic backup ~/vault` runs at 02:30 from cron. Retention: keep 7 daily and 4 weekly snapshots (`restic forget --keep-daily 7 --keep-weekly 4 --prune`).

## Restore
```bash
restic snapshots                       # pick one, or use "latest"
restic restore latest --target /tmp/restore
```
Check the restored files before copying anything back over the vault.
