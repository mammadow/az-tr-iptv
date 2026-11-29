# az-tr-iptv

Automated IPTV playlist and trimmed XMLTV EPG builder for an Allwinner H6 (`TX6` / BLUWAV X6 PRO) Android 9 TV box. The pipeline filters upstream open-source lists down to five parent-friendly groups (`Azərbaycan`, `İdman`, `Türkiyə`, `Xəbər və Sənədli`, `Rusiya`), checks live video streams with `ffprobe`, keeps `#EXTVLCOPT` playback headers, and writes a compact `epg.xml.gz` containing schedules only for channels in the playlist.

## Playlist and EPG URLs

Point Televizo at these two auto-updating raw URLs (`mammadow/az-tr-iptv`):

- **Playlist (M3U):** `https://raw.githubusercontent.com/mammadow/az-tr-iptv/main/dist/playlist.m3u`
- **EPG (XMLTV GZ):** `https://raw.githubusercontent.com/mammadow/az-tr-iptv/main/dist/epg.xml.gz`

Local fallback copies are also pushed to `/sdcard/Download/tvbox.m3u` and `/sdcard/Download/tvbox-epg.xml.gz` on the TV box.

## Running Locally

Requires Python 3.11+ and `ffprobe` (`ffmpeg`) on `PATH`:

```bash
python scripts/build_playlist.py --mode local
```

This probes candidate streams from your home IP (preserving geo-restricted Azerbaijani and Turkish streams), updates `dist/playlist.m3u`, `dist/epg.xml.gz`, `dist/report.json`, and `dist/STATUS.md`. In `--mode ci`, GitHub Actions preserves previously verified `geo_protected` streams when a US runner receives HTTP 403/451 or times out.

## Televizo Recommended Settings

- **Video decoder:** Hardware (`HW`)
- **Buffer size:** Normal / Medium (2–3 s)
- **User-Agent:** `IPTVSmartersPlayer` or `VLC` (per-channel `#EXTVLCOPT` headers already override where needed)
- **Auto Frame Rate (AFR):** On
- **Playlist & EPG update interval:** Every 24 hours
- **Parental control:** Lock settings and playlist editing with a PIN

## Remote Maintenance

Use [scripts/audit_box.ps1](scripts/audit_box.ps1) over LAN or Tailscale ADB to verify hardware, Private DNS (`one.one.one.one`), Accessibility services (RustDesk + Projectivy Launcher), and battery optimization whitelists:

```powershell
.\scripts\audit_box.ps1 -DeviceIp 192.168.0.192
```
