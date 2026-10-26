# Lumen — decisions

## 2026-03-02 — SQLite for the station cache
- **Context:** readings must survive network outages on the device.
- **Decision:** SQLite in WAL mode, not Postgres.
- **Why:** the Raspberry Pi Zero has 512 MB RAM; a Postgres server plus the collector would not fit, and SQLite needs no daemon.

## 2026-03-10 — Sensor polling every 90 seconds
- **Context:** polling every 30 seconds drained the battery in about six hours on cloudy days.
- **Decision:** poll every 90 seconds; burst to 10 seconds only while the wind gust alarm is active.
