# Changelog

## 1.3.3

- Log expected LSW-3 TCP `ConnectionResetError` and `BrokenPipeError` disconnects as clean `[INFO]` messages without `[ERROR]` tracebacks.

## 1.3.2

- Fixed LSW-3 HTTP auto-restart reliability: match `curl`'s HTTP/1.1 Keep-Alive header order (omit `Connection: close`, include `User-Agent`/`Accept`) and read the complete `Content-Length` HTTP response from `POST /success.html` before closing instead of closing mid-response after 1024 bytes (avoiding a TCP `RST` that aborted LSW-3's deferred reboot).

## 1.3.1

- Fixed LSW-3 HTTP auto-restart command delivery: send the `POST /success.html` request (`HF_PROCESS_CMD=RESTART`) headers and body in a single TCP segment so the embedded LSW-3 lwIP HTTP server actually triggers a reboot instead of returning `HTTP 200` without rebooting.

## 1.3.0

- Removed the redundant `listen_port` option from add-on configuration (container always listens on port `10000`; remap the external host port in the Home Assistant **Network** section if needed).
- Added optional LSW-3 HTTP auto-restart watchdog (`logger_auto_restart`, `logger_host`, `logger_username`, `logger_password`, `logger_restart_cooldown_seconds`) to automatically reboot the datalogger when it stays online during the day with `status_b="0"` after `offline_timeout_seconds` without V5 frames.

## 1.2.0

- Added configurable `listen_protocol` option (`tcp` or `udp`) and UDP listener support on port `10000/udp` for LSW-3 Remote Server B datagrams.

## 1.0.4

- Increased TCP client idle read timeout from 360s to 660s and enabled TCP keepalive (`SO_KEEPALIVE`, 60s idle / 30s interval / 5 probes) to keep LSW-3 Server B sessions stable.

## 1.0.3

- Added AI assistance disclosure badge and note to README and add-on documentation.

## 1.0.2

- Added add-on icon (`icon.png`) and banner logo (`logo.png`) featuring the Afore brand style with a LOCAL connection badge.

## 1.0.1

- Fixed swapped byte offsets in `decode_afore_t4_0x4210`: AC output power (`ac_power`, W) is read from `payload[61:65]` (`uint32` LE) and inverter temperature (`inverter_temperature`, °C) from `payload[37:39]` (`int16` LE / 10).

## 1.0.0

- Initial release of **Afore data collector**.
- Local TCP V5 listener (`Server B`) with handshake (`0x4110`), live telemetry (`0x4210`), heartbeat (`0x4710`), and cached historical frame (`0x81`) filtering.
- Automatic Home Assistant MQTT Discovery for inverter (21 entities) and LSW-3 datalogger (5 diagnostic entities).
- Automatic Supervisor Mosquitto broker credential lookup with optional manual override.
- Safe night/offline handling preserving cumulative and daily energy counters.
