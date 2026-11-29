#!/usr/bin/env python3
"""Build a verified, parent-friendly M3U playlist and trimmed XMLTV EPG."""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import gzip
import html
import io
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
DIST_DIR = ROOT / "dist"

DEFAULT_UA = "VLC/3.0.20 LibVLC/3.0.20"
NSFW_KEYWORDS = ("xxx", "porn", "adult", "erotic", "18+", "brazzers", "hustler", "penthouse")

TRANSLIT_MAP = str.maketrans({
    "ə": "e", "Ə": "e",
    "ı": "i", "İ": "i",
    "ş": "s", "Ş": "s",
    "ç": "c", "Ç": "c",
    "ğ": "g", "Ğ": "g",
    "ö": "o", "Ö": "o",
    "ü": "u", "Ü": "u",
    "ё": "е", "Ё": "е",
})


def normalize_key(text: str) -> str:
    """Normalize channel name or ID for fuzzy matching."""
    if not text:
        return ""
    s = html.unescape(text).strip()
    s = re.sub(r"^(?:TR|AZ|RU)\s*:\s*", "", s, flags=re.I)
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"\[[^\]]*\]", " ", s)
    s = re.sub(r"[ⓈⓎⒼⒹⓇ]", " ", s)
    s = s.translate(TRANSLIT_MAP).lower()
    s = re.sub(r"@(?:sd|hd|fhd|uhd|4k)$", "", s, flags=re.I)
    s = re.sub(r"\.(?:az|tr|ru|ca|tv)$", "", s, flags=re.I)
    s = re.sub(r"[^a-z0-9а-я]+", "", s)
    return s


def strip_at_suffix(tvg_id: str) -> str:
    """Strip @SD/@HD suffix from iptv-org style tvg-id."""
    return re.sub(r"@.*$", "", (tvg_id or "").strip())


def clean_display_name(name: str) -> str:
    """Remove resolution/status badges from display names."""
    s = re.sub(r"^(?:TR|AZ|RU)\s*:\s*", "", name.strip(), flags=re.I)
    s = re.sub(r"\s*\[[^\]]*\]", "", s)
    s = re.sub(r"\s*\((?:1080p|720p|576p|480p|360p|240p|SD|HD|FHD|4K)\)", "", s, flags=re.I)
    s = re.sub(r"\s*[ⓈⓎⒼⒹⓇ]+", "", s)
    return re.sub(r"\s{2,}", " ", s).strip()


def fetch_bytes(url: str, timeout: int = 20, ua: str = "Mozilla/5.0") -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": ua})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def fetch_text_auto(url: str, timeout: int = 25) -> str:
    raw = fetch_bytes(url, timeout=timeout)
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return raw.decode("utf-8", errors="ignore")


def parse_m3u(text: str, source_name: str, source_priority: int) -> list[dict[str, Any]]:
    """Parse M3U/M3U8 text into stream candidate records, keeping EXTVLCOPT headers."""
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            attrs_part, _, title = line[8:].partition(",")
            tvg_ids = re.findall(r'tvg-id="([^"]*)"', attrs_part)
            tvg_id = ""
            for tid in tvg_ids:
                if tid and (not tid.isdigit() or not tvg_id):
                    tvg_id = tid.strip()
            tvg_name_m = re.search(r'tvg-name="([^"]*)"', attrs_part)
            tvg_logo_m = re.search(r'tvg-logo="([^"]*)"', attrs_part)
            group_m = re.search(r'group-title="([^"]*)"', attrs_part)
            current = {
                "source": source_name,
                "source_priority": source_priority,
                "raw_title": title.strip(),
                "tvg_id": tvg_id,
                "tvg_name": tvg_name_m.group(1).strip() if tvg_name_m else "",
                "tvg_logo": tvg_logo_m.group(1).strip() if tvg_logo_m else "",
                "group_title": group_m.group(1).strip() if group_m else "",
                "user_agent": "",
                "referrer": "",
                "not_24_7": "[not 24/7]" in title.lower(),
                "geo_tagged": "[geo-blocked]" in title.lower() or "Ⓖ" in title,
            }
        elif line.startswith("#EXTVLCOPT:") and current is not None:
            opt = line[len("#EXTVLCOPT:"):].strip()
            if opt.lower().startswith("http-user-agent="):
                current["user_agent"] = opt.split("=", 1)[1].strip()
            elif opt.lower().startswith("http-referrer=") or opt.lower().startswith("http-referer="):
                current["referrer"] = opt.split("=", 1)[1].strip()
        elif line.startswith("#"):
            continue
        elif current is not None:
            url = line
            blob = f"{current['raw_title']} {current['group_title']} {url}".lower()
            if url.startswith(("http://", "https://")) and not any(k in blob for k in NSFW_KEYWORDS):
                current["url"] = url
                entries.append(current)
            current = None

    return entries


def is_excluded_url(url: str, exclude_urls: set[str], exclude_domains: list[str]) -> bool:
    """Return True if URL is explicitly excluded or hosted on an excluded domain."""
    if url in exclude_urls:
        return True
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return any(host == dom or host.endswith("." + dom) for dom in exclude_domains)


def maybe_downgrade_http(url: str, prefer_http_hosts: set[str]) -> str:
    """Downgrade https:// to http:// for hosts using post-2019 Root CAs unsupported on Android 9."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() == "https" and (parts.hostname or "").lower() in prefer_http_hosts:
        return urllib.parse.urlunsplit(("http", parts.netloc, parts.path, parts.query, parts.fragment))
    return url


def parse_existing_playlist(path: Path) -> dict[str, list[dict[str, Any]]]:
    """Read previously-built dist/playlist.m3u keyed by tvg-id for CI geo_protected fallback."""
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8", errors="ignore")
    by_id: dict[str, list[dict[str, Any]]] = {}
    for entry in parse_m3u(text, "previous_dist", 50):
        tid = entry.get("tvg_id") or ""
        if tid:
            by_id.setdefault(tid, []).append(entry)
    return by_id


_HOST_LOCK = threading.Lock()
_HOST_SEMS: dict[str, threading.Semaphore] = {}


def get_host_semaphore(url: str) -> threading.Semaphore:
    """Limit concurrent probes to the same host/IP to avoid connection resets."""
    host = (urllib.parse.urlsplit(url).hostname or "_default").lower()
    with _HOST_LOCK:
        sem = _HOST_SEMS.get(host)
        if sem is None:
            sem = threading.Semaphore(1)
            _HOST_SEMS[host] = sem
        return sem


def resolve_hls_probe_target(final_url: str, body: str) -> tuple[str, bool]:
    """Pick a single best variant URI from an HLS master playlist for fast probing."""
    if "#EXT-X-STREAM-INF" not in body:
        return final_url, False
    has_ext_audio = "#EXT-X-MEDIA:TYPE=AUDIO" in body
    variants: list[tuple[int, int, str]] = []
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    for idx, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF:"):
            res_m = re.search(r"RESOLUTION=\d+x(\d+)", line)
            bw_m = re.search(r"BANDWIDTH=(\d+)", line)
            h = int(res_m.group(1)) if res_m else 0
            bw = int(bw_m.group(1)) if bw_m else 0
            if idx + 1 < len(lines) and not lines[idx + 1].startswith("#"):
                vurl = urllib.parse.urljoin(final_url, lines[idx + 1])
                variants.append((h, bw, vurl))
    if not variants:
        return final_url, has_ext_audio
    capped = [v for v in variants if v[0] <= 1920]
    pool = capped if capped else variants
    pool.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return pool[0][2], has_ext_audio


def ffprobe_stream(url: str, ua: str, referer: str, timeout: int, ffprobe_bin: str) -> tuple[bool, int, bool, str, str]:
    """Fallback ffprobe check when ffmpeg is unavailable."""
    cmd = [ffprobe_bin, "-v", "error", "-user_agent", ua]
    if referer:
        cmd.extend(["-headers", f"Referer: {referer}\r\n"])
    cmd.extend([
        "-rw_timeout", str(timeout * 1_000_000),
        "-show_entries", "stream=codec_type,codec_name,width,height",
        "-of", "json",
        url,
    ])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout + 4,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, 0, False, "", "ffprobe_timeout"
    except Exception as exc:
        return False, 0, False, "", f"ffprobe_err:{exc}"

    if proc.returncode != 0:
        err = (proc.stderr or "").strip().splitlines()
        return False, 0, False, "", f"ffprobe_fail:{err[-1][:80] if err else proc.returncode}"

    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return False, 0, False, "", "ffprobe_bad_json"

    streams = data.get("streams") or []
    best_h = 0
    has_video = False
    has_audio = False
    audio_codec = ""
    for st in streams:
        if st.get("codec_type") == "video":
            has_video = True
            h = int(st.get("height") or 0)
            if h > best_h:
                best_h = h
        elif st.get("codec_type") == "audio":
            has_audio = True
            if not audio_codec:
                audio_codec = (st.get("codec_name") or "").lower()
    if not has_video:
        return False, 0, False, "", "no_video_stream"
    return True, best_h, has_audio, audio_codec, "ok"


def ffmpeg_decode_probe(
    probe_url: str,
    ua: str,
    referer: str,
    timeout: int,
    ffmpeg_bin: str,
    master_has_ext_audio: bool,
) -> tuple[bool, int, bool, str, str]:
    """Decode a few frames via ffmpeg to confirm playable video and audio."""
    cmd = [ffmpeg_bin, "-v", "info", "-user_agent", ua]
    if referer:
        cmd.extend(["-headers", f"Referer: {referer}\r\n"])
    cmd.extend([
        "-rw_timeout", str(timeout * 1_000_000),
        "-probesize", "1000000",
        "-analyzeduration", "2000000",
        "-i", probe_url,
        "-frames:v", "10",
        "-f", "null",
        "-",
    ])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout + 5,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, 0, False, "", "ffmpeg_timeout"
    except Exception as exc:
        return False, 0, False, "", f"ffmpeg_err:{exc}"

    stderr = proc.stderr or ""
    if proc.returncode != 0:
        err = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
        msg = err[-1][:90] if err else str(proc.returncode)
        return False, 0, False, "", f"ffmpeg_fail:{msg}"

    best_h = 0
    for m in re.finditer(r"Video:\s*[^\n]*?(\d{2,4})x(\d{2,4})", stderr):
        h = int(m.group(2))
        if h > best_h:
            best_h = h
    if best_h == 0 and "Video:" not in stderr:
        return False, 0, False, "", "no_video_stream"

    m_aud = re.search(r"Audio:\s*([^,\s]+)", stderr)
    has_audio = bool(m_aud) or master_has_ext_audio
    audio_codec = m_aud.group(1).lower() if m_aud else ("aac" if master_has_ext_audio else "")
    return True, best_h, has_audio, audio_codec, "ok"


def probe_stream(
    candidate: dict[str, Any],
    timeout: int,
    ffmpeg_bin: str | None,
    ffprobe_bin: str | None,
) -> dict[str, Any]:
    """Probe candidate URL via HTTP first, then decode check."""
    url = candidate["url"]
    ua = candidate.get("user_agent") or DEFAULT_UA
    ref = candidate.get("referrer") or ""
    headers = {"User-Agent": ua}
    if ref:
        headers["Referer"] = ref

    with get_host_semaphore(url):
        t0 = time.monotonic()
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                final_url = resp.geturl()
                ctype = (resp.headers.get("Content-Type") or "").lower()
                sample = resp.read(65536)
        except urllib.error.HTTPError as exc:
            latency_ms = int((time.monotonic() - t0) * 1000)
            if exc.code in (401, 403, 451):
                return {**candidate, "status": "geo_blocked", "http_code": exc.code, "height": 0, "has_audio": False, "latency_ms": latency_ms, "reason": f"http_{exc.code}"}
            return {**candidate, "status": "dead", "http_code": exc.code, "height": 0, "has_audio": False, "latency_ms": latency_ms, "reason": f"http_{exc.code}"}
        except Exception as exc:
            latency_ms = int((time.monotonic() - t0) * 1000)
            msg = str(exc)
            st = "timeout" if "timed out" in msg.lower() else "dead"
            return {**candidate, "status": st, "http_code": 0, "height": 0, "has_audio": False, "latency_ms": latency_ms, "reason": msg[:90]}

        if status >= 400:
            latency_ms = int((time.monotonic() - t0) * 1000)
            return {**candidate, "status": "dead", "http_code": status, "height": 0, "has_audio": False, "latency_ms": latency_ms, "reason": f"http_{status}"}

        sample_txt = sample.decode("utf-8", errors="ignore")
        is_hls = "#EXTM3U" in sample_txt or ".m3u8" in url.lower() or "mpegurl" in ctype
        is_av = any(x in ctype for x in ("video/", "application/octet-stream", "mp2t", "dash+xml"))

        if not (is_hls or is_av):
            latency_ms = int((time.monotonic() - t0) * 1000)
            return {**candidate, "status": "dead", "http_code": status, "height": 0, "has_audio": False, "latency_ms": latency_ms, "reason": f"unexpected_ctype:{ctype}"}

        probe_url = final_url
        master_has_ext_audio = False
        if is_hls:
            probe_url, master_has_ext_audio = resolve_hls_probe_target(final_url, sample_txt)

        media_timeout = timeout + 6 if ffmpeg_bin else min(timeout + 4, 12)
        if ffmpeg_bin:
            ok, height, has_audio, audio_codec, reason = ffmpeg_decode_probe(
                probe_url, ua, ref, timeout=media_timeout, ffmpeg_bin=ffmpeg_bin, master_has_ext_audio=master_has_ext_audio
            )
        elif ffprobe_bin:
            ok, height, has_audio, audio_codec, reason = ffprobe_stream(
                probe_url, ua, ref, timeout=media_timeout, ffprobe_bin=ffprobe_bin
            )
            has_audio = has_audio or master_has_ext_audio
        else:
            ok, height, has_audio, audio_codec, reason = True, 0, True, "aac", "ok_http_only"

        latency_ms = int((time.monotonic() - t0) * 1000)
        if not ok:
            if "403" in reason or "451" in reason or "401" in reason:
                return {**candidate, "status": "geo_blocked", "http_code": status, "height": 0, "has_audio": False, "latency_ms": latency_ms, "reason": reason}
            if "timeout" in reason.lower():
                return {**candidate, "status": "timeout", "http_code": status, "height": 0, "has_audio": False, "latency_ms": latency_ms, "reason": reason}
            return {**candidate, "status": "dead", "http_code": status, "height": 0, "has_audio": False, "latency_ms": latency_ms, "reason": reason}

    return {
        **candidate,
        "status": "live",
        "http_code": status,
        "height": height,
        "has_audio": has_audio,
        "audio_codec": audio_codec,
        "latency_ms": latency_ms,
        "reason": reason,
    }


def load_logos_map(logos_url: str) -> dict[str, str]:
    """Fetch iptv-org logos.json and index preferred logo URL by stripped channel ID."""
    try:
        raw = fetch_bytes(logos_url, timeout=25)
        items = json.loads(raw.decode("utf-8", errors="ignore"))
    except Exception:
        return {}
    logos: dict[str, str] = {}
    for item in items:
        cid = strip_at_suffix(item.get("channel") or "")
        url = (item.get("url") or "").strip()
        if not cid or not url or url.lower().endswith(".svg"):
            continue
        if cid not in logos or item.get("feed") in (None, "", "SD", "HD"):
            logos[cid] = url
    return logos


def build_alias_index(channels_cfg: list[dict[str, Any]]) -> tuple[dict[str, int], dict[str, int]]:
    """Map normalized aliases and stripped tvg-ids to curated channel index."""
    by_id: dict[str, int] = {}
    by_norm: dict[str, int] = {}
    for idx, ch in enumerate(channels_cfg):
        cid_clean = strip_at_suffix(ch["id"]).lower()
        by_id[cid_clean] = idx
        for alias in [ch["name"], ch["id"], *ch.get("aliases", [])]:
            nk = normalize_key(alias)
            if nk and nk not in by_norm:
                by_norm[nk] = idx
            al_low = strip_at_suffix(alias).lower()
            if "." in al_low and al_low not in by_id:
                by_id[al_low] = idx
    return by_id, by_norm


def match_candidate_to_curated(
    entry: dict[str, Any],
    by_id: dict[str, int],
    by_norm: dict[str, int],
) -> int | None:
    tid_clean = strip_at_suffix(entry.get("tvg_id") or "").lower()
    if tid_clean and tid_clean in by_id:
        return by_id[tid_clean]
    for raw in (entry.get("tvg_name"), entry.get("raw_title"), tid_clean):
        nk = normalize_key(raw or "")
        if nk and nk in by_norm:
            return by_norm[nk]
    return None


def pick_best_streams(
    probed: list[dict[str, Any]],
    max_streams: int,
    used_urls: set[str],
) -> list[dict[str, Any]]:
    live = [p for p in probed if p.get("status") == "live" and p.get("has_audio", True) is True and p["url"] not in used_urls]
    non_247 = [p for p in live if not p.get("not_24_7")]
    pool = non_247 if non_247 else live
    pool.sort(key=lambda x: (
        0 if (x.get("audio_codec") or "aac") == "aac" else 1,
        -min(int(x.get("height") or 0), 1080),
        int(x.get("latency_ms") or 99999),
        -int(x.get("source_priority") or 0),
    ))

    picked: list[dict[str, Any]] = []
    for item in pool:
        if item["url"] in used_urls:
            continue
        used_urls.add(item["url"])
        picked.append(item)
        if len(picked) >= max_streams:
            break
    return picked


def parse_xmltv_time(val: str) -> dt.datetime | None:
    m = re.match(r"^(\d{14})(?:\s*([+-]\d{4}))?", (val or "").strip())
    if not m:
        return None
    base = dt.datetime.strptime(m.group(1), "%Y%m%d%H%M%S")
    tz_s = m.group(2)
    if tz_s:
        sign = 1 if tz_s[0] == "+" else -1
        hh = int(tz_s[1:3])
        mm = int(tz_s[3:5])
        tz = dt.timezone(dt.timedelta(hours=hh, minutes=mm) * sign)
        return base.replace(tzinfo=tz).astimezone(dt.timezone.utc)
    return base.replace(tzinfo=dt.timezone.utc)


def is_epg_country_compatible(channel_id: str, epg_cid: str, epg_names: list[str]) -> bool:
    """Reject cross-country EPG false positives such as [AM] matching .az channels."""
    m_ch = re.search(r"\.([a-z]{2})$", (channel_id or "").lower())
    target_cc = m_ch.group(1) if m_ch else ""
    if not target_cc:
        return True
    blob = " ".join([epg_cid, *epg_names])
    tag_matches = re.findall(r"\[([A-Z]{2})\]", blob)
    if tag_matches and target_cc.upper() not in tag_matches:
        return False
    m_epg = re.search(r"(?:^|-)([a-z]{2})$|\.(az|tr|ru)$", epg_cid.lower())
    if m_epg:
        epg_cc = m_epg.group(1) or m_epg.group(2)
        if epg_cc in ("am", "by", "kz", "ua", "md", "kg", "lv", "lt", "ee", "de", "pl", "ro", "pt", "es", "hu", "it", "cz", "il") and epg_cc != target_cc:
            return False
    if "armenia" in blob.lower() and target_cc != "am":
        return False
    return True


def build_trimmed_epg(
    final_channels: list[dict[str, Any]],
    epg_sources: list[dict[str, Any]],
    out_gz_path: Path,
) -> dict[str, Any]:
    """Download fresh EPG feeds, match selected channels, and write compact dist/epg.xml.gz."""
    feeds_raw: dict[str, bytes] = {}
    feed_channels: dict[str, dict[str, list[str]]] = {}
    feed_norm_idx: dict[str, dict[str, list[str]]] = {}

    for src in epg_sources:
        key = src["key"]
        try:
            raw = fetch_bytes(src["url"], timeout=35)
            if raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
        except Exception as exc:
            print(f"[WARN] EPG fetch failed for {key}: {exc}")
            continue
        feeds_raw[key] = raw
        ch_map: dict[str, list[str]] = {}
        norm_map: dict[str, list[str]] = {}
        try:
            for event, elem in ET.iterparse(io.BytesIO(raw), events=("end",)):
                if elem.tag == "channel":
                    cid = (elem.attrib.get("id") or "").strip()
                    names = ["".join(dn.itertext()).strip() for dn in elem.findall("display-name")]
                    if cid:
                        ch_map[cid] = names
                        for nm in [cid, *names]:
                            nk = normalize_key(nm)
                            if nk:
                                norm_map.setdefault(nk, [])
                                if cid not in norm_map[nk]:
                                    norm_map[nk].append(cid)
                    elem.clear()
                elif elem.tag == "programme":
                    # Channels always appear before programmes in XMLTV; stop early once programmes start
                    elem.clear()
                    break
        except ET.ParseError as exc:
            print(f"[WARN] EPG channel scan failed for {key}: {exc}")
        feed_channels[key] = ch_map
        feed_norm_idx[key] = norm_map

    # Determine unique channels and best (source_key, source_channel_id)
    unique_channels: dict[str, dict[str, Any]] = {}
    for ch in final_channels:
        unique_channels.setdefault(ch["id"], ch)

    source_to_targets: dict[str, dict[str, list[str]]] = {}
    matched_epg_info: dict[str, str] = {}

    for cid, ch in unique_channels.items():
        chosen: tuple[str, str] | None = None
        for skey, scid in ch.get("epg_candidates", []):
            if skey in feed_channels and scid in feed_channels[skey]:
                chosen = (skey, scid)
                break
        if chosen is None and not ch.get("disable_epg_fuzzy"):
            # Fuzzy fallback across available feeds in priority order, checking country compatibility
            candidates_names = [ch["name"], ch["id"], *ch.get("aliases", [])]
            for src in epg_sources:
                skey = src["key"]
                nmap = feed_norm_idx.get(skey) or {}
                ch_map = feed_channels.get(skey) or {}
                for cname in candidates_names:
                    nk = normalize_key(cname)
                    if not nk or nk not in nmap:
                        continue
                    for cand_scid in nmap[nk]:
                        if is_epg_country_compatible(cid, cand_scid, ch_map.get(cand_scid, [])):
                            chosen = (skey, cand_scid)
                            break
                    if chosen is not None:
                        break
                if chosen is not None:
                    break
        if chosen is not None:
            skey, scid = chosen
            source_to_targets.setdefault(skey, {}).setdefault(scid, []).append(cid)
            matched_epg_info[cid] = f"{skey}:{scid}"

    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=24)
    channel_elems: dict[str, ET.Element] = {}
    prog_elems: list[ET.Element] = []
    prog_counts: dict[str, int] = {}

    for src in epg_sources:
        skey = src["key"]
        targets_map = source_to_targets.get(skey)
        raw = feeds_raw.get(skey)
        if not targets_map or not raw:
            continue
        try:
            for event, elem in ET.iterparse(io.BytesIO(raw), events=("end",)):
                if elem.tag == "channel":
                    scid = (elem.attrib.get("id") or "").strip()
                    if scid in targets_map:
                        for target_cid in targets_map[scid]:
                            if target_cid in channel_elems:
                                continue
                            ch_el = ET.Element("channel", {"id": target_cid})
                            ch_meta = unique_channels[target_cid]
                            dn = ET.SubElement(ch_el, "display-name")
                            dn.text = ch_meta["name"]
                            if ch_meta.get("logo"):
                                ET.SubElement(ch_el, "icon", {"src": ch_meta["logo"]})
                            channel_elems[target_cid] = ch_el
                    elem.clear()
                elif elem.tag == "programme":
                    scid = (elem.attrib.get("channel") or "").strip()
                    if scid in targets_map:
                        stop_dt = parse_xmltv_time(elem.attrib.get("stop") or "")
                        if stop_dt is None or stop_dt >= cutoff:
                            for target_cid in targets_map[scid]:
                                prog_attrib = dict(elem.attrib)
                                prog_attrib["channel"] = target_cid
                                p_el = ET.Element("programme", prog_attrib)
                                for child in elem:
                                    # Keep title, sub-title, desc, category for Televizo EPG
                                    if child.tag in ("title", "sub-title", "desc", "category"):
                                        c_copy = ET.SubElement(p_el, child.tag, dict(child.attrib))
                                        c_copy.text = child.text
                                prog_elems.append(p_el)
                                prog_counts[target_cid] = prog_counts.get(target_cid, 0) + 1
                    elem.clear()
        except ET.ParseError as exc:
            print(f"[WARN] EPG parse error in {skey}: {exc}")

    active_channel_ids = [cid for cid in unique_channels if prog_counts.get(cid, 0) > 0 and cid in channel_elems]
    active_set = set(active_channel_ids)
    filtered_matched_map = {cid: v for cid, v in matched_epg_info.items() if cid in active_set}

    root_out = ET.Element("tv", {"generator-info-name": "tvbox-pipeline"})
    for cid in active_channel_ids:
        root_out.append(channel_elems[cid])
    for p_el in prog_elems:
        if p_el.attrib.get("channel") in active_set:
            root_out.append(p_el)

    ET.indent(root_out, space="  ")
    xml_bytes = ET.tostring(root_out, encoding="utf-8", xml_declaration=True)
    with gzip.open(out_gz_path, "wb", compresslevel=9) as gz:
        gz.write(xml_bytes)

    return {
        "total_unique_channels": len(unique_channels),
        "matched_epg_channels": len(active_channel_ids),
        "written_channel_nodes": len(active_channel_ids),
        "written_programmes": sum(prog_counts.get(cid, 0) for cid in active_channel_ids),
        "epg_gz_bytes": out_gz_path.stat().st_size,
        "matched_map": filtered_matched_map,
    }


def write_playlist_m3u(
    entries: list[dict[str, Any]],
    epg_url: str,
    out_path: Path,
) -> None:
    lines = [f'#EXTM3U url-tvg="{epg_url}" x-tvg-url="{epg_url}"']
    for item in entries:
        attrs = [
            f'tvg-id="{item["id"]}"',
            f'tvg-name="{item["display_name"]}"',
        ]
        if item.get("logo"):
            attrs.append(f'tvg-logo="{item["logo"]}"')
        attrs.append(f'group-title="{item["group"]}"')
        lines.append(f'#EXTINF:-1 {" ".join(attrs)},{item["display_name"]}')
        if item.get("user_agent"):
            lines.append(f'#EXTVLCOPT:http-user-agent={item["user_agent"]}')
        if item.get("referrer"):
            lines.append(f'#EXTVLCOPT:http-referrer={item["referrer"]}')
        lines.append(item["url"])
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_status_md(
    out_path: Path,
    mode: str,
    group_order: list[str],
    final_entries: list[dict[str, Any]],
    dropped: list[dict[str, Any]],
    epg_stats: dict[str, Any] | None,
) -> None:
    now_str = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    by_group: dict[str, int] = {g: 0 for g in group_order}
    for e in final_entries:
        by_group[e["group"]] = by_group.get(e["group"], 0) + 1

    lines = [
        "# IPTV Playlist Build Status",
        "",
        f"- **Updated:** {now_str}",
        f"- **Mode:** `{mode}`",
        f"- **Total Playlist Entries:** {len(final_entries)}",
    ]
    if epg_stats:
        tot = max(1, epg_stats["total_unique_channels"])
        pct = round(100.0 * epg_stats["matched_epg_channels"] / tot, 1)
        size_kb = round(epg_stats["epg_gz_bytes"] / 1024, 1)
        lines.extend([
            f"- **EPG Coverage:** {epg_stats['matched_epg_channels']}/{epg_stats['total_unique_channels']} unique channels ({pct}%)",
            f"- **EPG Programmes:** {epg_stats['written_programmes']} (`dist/epg.xml.gz`, {size_kb} KB)",
        ])

    lines.extend(["", "## Channels by Group", "", "| Group | Entries |", "|---|---:|"])
    for g in group_order:
        lines.append(f"| {g} | {by_group.get(g, 0)} |")

    lines.extend(["", "## Live Channel Details", "", "| Group | Channel | TVG-ID | Source | Height | Latency (ms) | EPG |", "|---|---|---|---|---:|---:|---|"])
    epg_map = (epg_stats or {}).get("matched_map") or {}
    for e in final_entries:
        epg_src = epg_map.get(e["id"], "-")
        h_str = f"{e['height']}p" if e.get("height") else "-"
        lat_str = str(e.get("latency_ms", "-"))
        lines.append(f"| {e['group']} | {e['display_name']} | `{e['id']}` | `{e['source']}` | {h_str} | {lat_str} | `{epg_src}` |")

    if dropped:
        lines.extend(["", "## Unavailable / Dropped Curated Channels", "", "| Group | Channel | Reason |", "|---|---|---|"])
        for d in dropped:
            lines.append(f"| {d['group']} | {d['name']} | {d['reason']} |")

    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Build verified IPTV playlist and trimmed XMLTV EPG.")
    parser.add_argument("--mode", choices=["local", "ci"], default="local")
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument("--timeout", type=int, default=8)
    parser.add_argument("--skip-epg", action="store_true")
    parser.add_argument("--epg-only", action="store_true")
    parser.add_argument("--epg-url", default="")
    args = parser.parse_args()

    DIST_DIR.mkdir(parents=True, exist_ok=True)
    sources_cfg = json.loads((CONFIG_DIR / "sources.json").read_text(encoding="utf-8"))
    channels_cfg = json.loads((CONFIG_DIR / "channels.json").read_text(encoding="utf-8"))
    epg_url = args.epg_url or sources_cfg["target_epg_url"]
    exclude_urls = set(channels_cfg.get("exclude_urls", []))
    exclude_domains = [d.lower().lstrip(".") for d in channels_cfg.get("exclude_domains", [])]
    prefer_http_hosts = {h.lower() for h in channels_cfg.get("prefer_http_hosts", [])}

    if args.epg_only:
        playlist_path = DIST_DIR / "playlist.m3u"
        if not playlist_path.exists():
            raise FileNotFoundError(f"Missing {playlist_path} for --epg-only")
        curated_by_id = {ch["id"]: ch for ch in channels_cfg["channels"]}
        final_entries: list[dict[str, Any]] = []
        for entry in parse_m3u(playlist_path.read_text(encoding="utf-8"), "existing_dist", 100):
            if is_excluded_url(entry["url"], exclude_urls, exclude_domains):
                continue
            entry_url = maybe_downgrade_http(entry["url"], prefer_http_hosts)
            cid = entry["tvg_id"]
            cfg = curated_by_id.get(cid, {})
            final_entries.append({
                "id": cid,
                "name": cfg.get("name") or entry["raw_title"],
                "display_name": entry["raw_title"],
                "group": entry["group_title"] or cfg.get("group", "Azərbaycan"),
                "aliases": cfg.get("aliases", [entry["raw_title"], cid]),
                "epg_candidates": cfg.get("epg_candidates", []),
                "disable_epg_fuzzy": bool(cfg.get("disable_epg_fuzzy", False)),
                "logo": entry.get("tvg_logo", ""),
                "user_agent": entry.get("user_agent", ""),
                "referrer": entry.get("referrer", ""),
                "url": entry_url,
                "source": "existing_dist",
                "height": 0,
                "latency_ms": 0,
            })
        epg_stats = build_trimmed_epg(final_entries, sources_cfg["epg_sources"], DIST_DIR / "epg.xml.gz")
        print(
            f"Wrote {DIST_DIR / 'epg.xml.gz'}: "
            f"{epg_stats['matched_epg_channels']}/{epg_stats['total_unique_channels']} channels, "
            f"{epg_stats['written_programmes']} programmes, "
            f"{epg_stats['epg_gz_bytes']} bytes"
        )
        prev_report = {}
        report_path = DIST_DIR / "report.json"
        if report_path.exists():
            prev_report = json.loads(report_path.read_text(encoding="utf-8"))
        prev_report["generated_at_utc"] = dt.datetime.now(dt.timezone.utc).isoformat()
        prev_report["epg"] = epg_stats
        report_path.write_text(json.dumps(prev_report, ensure_ascii=False, indent=2), encoding="utf-8")
        write_status_md(
            DIST_DIR / "STATUS.md",
            mode=prev_report.get("mode", args.mode),
            group_order=channels_cfg["group_order"],
            final_entries=final_entries,
            dropped=prev_report.get("dropped", []),
            epg_stats=epg_stats,
        )
        return 0

    ffmpeg_bin = shutil.which("ffmpeg")
    ffprobe_bin = shutil.which("ffprobe")
    print(f"Mode={args.mode}, ffmpeg={ffmpeg_bin or 'NOT FOUND'}, ffprobe={ffprobe_bin or 'NOT FOUND'}")

    prev_dist = parse_existing_playlist(DIST_DIR / "playlist.m3u") if args.mode == "ci" else {}
    if prev_dist:
        cleaned_prev: dict[str, list[dict[str, Any]]] = {}
        for cid, plist in prev_dist.items():
            kept = []
            for p in plist:
                if is_excluded_url(p["url"], exclude_urls, exclude_domains):
                    continue
                kept.append({**p, "url": maybe_downgrade_http(p["url"], prefer_http_hosts)})
            if kept:
                cleaned_prev[cid] = kept
        prev_dist = cleaned_prev
    prev_total = sum(len(v) for v in prev_dist.values())

    # 1. Download all upstream M3U sources
    all_entries: list[dict[str, Any]] = []
    seen_source_urls: set[tuple[str, str]] = set()
    for src in sources_cfg["m3u_sources"]:
        skey = src["key"]
        try:
            txt = fetch_text_auto(src["url"], timeout=20)
            parsed = parse_m3u(txt, skey, int(src.get("priority", 50)))
            kept = 0
            for item in parsed:
                k = (skey, item["url"])
                if k not in seen_source_urls:
                    seen_source_urls.add(k)
                    all_entries.append(item)
                    kept += 1
            print(f"Fetched {skey:16s}: {kept} entries")
        except Exception as exc:
            print(f"[WARN] Failed {skey}: {exc}")

    # 2. Match upstream entries to curated channels + auto-include AZ channels
    curated_list: list[dict[str, Any]] = channels_cfg["channels"]
    by_id, by_norm = build_alias_index(curated_list)
    curated_candidates: dict[int, list[dict[str, Any]]] = {i: [] for i in range(len(curated_list))}
    extra_az_candidates: dict[str, list[dict[str, Any]]] = {}

    for entry in all_entries:
        if is_excluded_url(entry["url"], exclude_urls, exclude_domains):
            continue
        entry["url"] = maybe_downgrade_http(entry["url"], prefer_http_hosts)
        idx = match_candidate_to_curated(entry, by_id, by_norm)
        if idx is not None:
            curated_candidates[idx].append(entry)
        elif entry["source"] in ("free_tv_az", "iptv_org_az") and not entry.get("not_24_7"):
            cname = clean_display_name(entry["raw_title"] or entry["tvg_name"] or entry["tvg_id"])
            ekey = normalize_key(cname or entry["tvg_id"])
            if ekey:
                extra_az_candidates.setdefault(ekey, []).append(entry)

    for idx, ch in enumerate(curated_list):
        for ex_url in ch.get("extra_urls", []):
            if is_excluded_url(ex_url, exclude_urls, exclude_domains):
                continue
            ex_url = maybe_downgrade_http(ex_url, prefer_http_hosts)
            curated_candidates[idx].append({
                "source": "curated_fallback",
                "source_priority": 70,
                "raw_title": ch["name"],
                "tvg_id": ch["id"],
                "tvg_name": ch["name"],
                "tvg_logo": "",
                "group_title": ch["group"],
                "user_agent": "",
                "referrer": "",
                "not_24_7": False,
                "geo_tagged": bool(ch.get("geo_protected")),
                "url": ex_url,
            })

    # Deduplicate candidate URLs to probe (curated + extra AZ + previous dist in CI mode)
    probe_targets: dict[str, dict[str, Any]] = {}
    for cands in curated_candidates.values():
        for c in cands:
            probe_targets.setdefault(c["url"], c)
    for cands in extra_az_candidates.values():
        for c in cands:
            probe_targets.setdefault(c["url"], c)
    for prev_list in prev_dist.values():
        for prev in prev_list:
            probe_targets.setdefault(prev["url"], prev)

    print(f"Probing {len(probe_targets)} unique candidate stream URLs with {args.workers} workers...")
    probed_by_url: dict[str, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(probe_stream, c, args.timeout, ffmpeg_bin, ffprobe_bin): url for url, c in probe_targets.items()}
        for fut in concurrent.futures.as_completed(futures):
            url = futures[fut]
            try:
                probed_by_url[url] = fut.result()
            except Exception as exc:
                probed_by_url[url] = {**probe_targets[url], "status": "dead", "height": 0, "has_audio": False, "latency_ms": 99999, "reason": str(exc)}

    logos_map = load_logos_map(sources_cfg["logos_api_url"])

    # 3. Assemble final playlist in group order
    used_urls: set[str] = set()
    final_entries: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []

    def resolve_logo(ch_id: str, cands: list[dict[str, Any]]) -> str:
        for c in cands:
            logo_url = (c.get("tvg_logo") or "").strip()
            if logo_url and not urllib.parse.urlsplit(logo_url).path.lower().endswith(".svg"):
                return logo_url
        return logos_map.get(strip_at_suffix(ch_id), "")

    def is_hard_removed(probe_res: dict[str, Any] | None) -> bool:
        if not probe_res:
            return False
        return probe_res.get("reason") in ("http_404", "http_410")

    for idx, ch in enumerate(curated_list):
        cands = curated_candidates[idx]
        probed_list = [probed_by_url[c["url"]] for c in cands if c["url"] in probed_by_url]
        max_streams = int(ch.get("max_streams", 1))
        live_picked = pick_best_streams(probed_list, max_streams, set(used_urls))

        picked: list[dict[str, Any]] = []
        if args.mode == "ci" and ch["id"] in prev_dist:
            prev_list = prev_dist[ch["id"]]
            if ch.get("geo_protected"):
                # Keep previously working geo-protected streams ahead of US-reachable fallbacks unless 404/410
                for prev in prev_list:
                    pr = probed_by_url.get(prev["url"])
                    if pr and pr.get("status") == "live" and pr.get("has_audio", True):
                        if prev["url"] not in used_urls:
                            used_urls.add(prev["url"])
                            picked.append(pr)
                    elif not is_hard_removed(pr) and prev["url"] not in used_urls:
                        used_urls.add(prev["url"])
                        picked.append({
                            **prev,
                            "source": "ci_geo_preserved",
                            "height": 0,
                            "latency_ms": 0,
                            "status": "preserved",
                        })
                    if len(picked) >= max_streams:
                        break
                for lp in live_picked:
                    if len(picked) >= max_streams:
                        break
                    if lp["url"] not in used_urls:
                        used_urls.add(lp["url"])
                        picked.append(lp)
            else:
                for lp in live_picked:
                    if lp["url"] not in used_urls:
                        used_urls.add(lp["url"])
                        picked.append(lp)
                if not picked:
                    should_preserve = ch["group"] in ("Azərbaycan", "İdman", "Rusiya") or any(
                        not is_hard_removed(probed_by_url.get(prev["url"])) for prev in prev_list
                    )
                    if should_preserve:
                        for prev in prev_list:
                            if not is_hard_removed(probed_by_url.get(prev["url"])) and prev["url"] not in used_urls:
                                used_urls.add(prev["url"])
                                picked.append({
                                    **prev,
                                    "source": "ci_geo_preserved",
                                    "height": 0,
                                    "latency_ms": 0,
                                    "status": "preserved",
                                })
                                if len(picked) >= max_streams:
                                    break
        else:
            for lp in live_picked:
                if lp["url"] not in used_urls:
                    used_urls.add(lp["url"])
                    picked.append(lp)

        if not picked:
            reasons = sorted({p.get("reason", "no_match") for p in probed_list}) or ["no_upstream_match"]
            dropped.append({"group": ch["group"], "name": ch["name"], "reason": "; ".join(reasons[:3])})
            continue

        logo = resolve_logo(ch["id"], picked + cands)
        for pos, p in enumerate(picked):
            dname = ch["name"] if pos == 0 else f'{ch["name"]} (Ehtiyat)'
            final_entries.append({
                "id": ch["id"],
                "name": ch["name"],
                "display_name": dname,
                "group": ch["group"],
                "aliases": ch.get("aliases", []),
                "epg_candidates": ch.get("epg_candidates", []),
                "disable_epg_fuzzy": bool(ch.get("disable_epg_fuzzy", False)),
                "logo": logo or resolve_logo(ch["id"], [p]),
                "user_agent": p.get("user_agent", ""),
                "referrer": p.get("referrer", ""),
                "url": p["url"],
                "source": p.get("source", ""),
                "height": p.get("height", 0),
                "latency_ms": p.get("latency_ms", 0),
            })

    # Auto-include extra verified live 24/7 AZ channels
    curated_ids = {ch["id"] for ch in curated_list}
    emitted_ids = {e["id"] for e in final_entries}
    for ekey, cands in sorted(extra_az_candidates.items()):
        probed_list = [probed_by_url[c["url"]] for c in cands if c["url"] in probed_by_url]
        picked = pick_best_streams(probed_list, 1, used_urls)
        if not picked:
            continue
        p = picked[0]
        raw_id = strip_at_suffix(p.get("tvg_id") or "") or f"extra-{ekey}.az"
        dname = clean_display_name(p.get("raw_title") or p.get("tvg_name") or raw_id)
        logo = resolve_logo(raw_id, [p] + cands)
        emitted_ids.add(raw_id)
        final_entries.append({
            "id": raw_id,
            "name": dname,
            "display_name": dname,
            "group": "Azərbaycan",
            "aliases": [dname, raw_id],
            "epg_candidates": [],
            "logo": logo,
            "user_agent": p.get("user_agent", ""),
            "referrer": p.get("referrer", ""),
            "url": p["url"],
            "source": p.get("source", ""),
            "height": p.get("height", 0),
            "latency_ms": p.get("latency_ms", 0),
        })

    if args.mode == "ci" and prev_dist:
        for tid, prev_list in prev_dist.items():
            if tid in curated_ids or tid in emitted_ids:
                continue
            az_prev = [p for p in prev_list if p.get("group_title") == "Azərbaycan"]
            if not az_prev:
                continue
            prev = az_prev[0]
            if not is_hard_removed(probed_by_url.get(prev["url"])) and prev["url"] not in used_urls:
                used_urls.add(prev["url"])
                emitted_ids.add(tid)
                dname = clean_display_name(prev.get("raw_title") or prev.get("tvg_name") or tid)
                final_entries.append({
                    "id": tid,
                    "name": dname,
                    "display_name": dname,
                    "group": "Azərbaycan",
                    "aliases": [dname, tid],
                    "epg_candidates": [],
                    "logo": resolve_logo(tid, [prev]),
                    "user_agent": prev.get("user_agent", ""),
                    "referrer": prev.get("referrer", ""),
                    "url": prev["url"],
                    "source": "ci_geo_preserved",
                    "height": 0,
                    "latency_ms": 0,
                })

    if args.mode == "ci" and prev_total > 0 and len(final_entries) < int(prev_total * 0.7):
        print(f"[ERROR] Catastrophic drop in CI mode: {len(final_entries)} < 70% of previous {prev_total}. Aborting without overwriting dist/.")
        return 1

    # Sort final entries strictly by configured group_order while preserving per-group insertion order
    group_rank = {g: i for i, g in enumerate(channels_cfg["group_order"])}
    final_entries.sort(key=lambda e: group_rank.get(e["group"], 999))

    write_playlist_m3u(final_entries, epg_url=epg_url, out_path=DIST_DIR / "playlist.m3u")
    print(f"Wrote {DIST_DIR / 'playlist.m3u'} ({len(final_entries)} entries)")

    epg_stats: dict[str, Any] | None = None
    if not args.skip_epg:
        epg_stats = build_trimmed_epg(final_entries, sources_cfg["epg_sources"], DIST_DIR / "epg.xml.gz")
        print(
            f"Wrote {DIST_DIR / 'epg.xml.gz'}: "
            f"{epg_stats['matched_epg_channels']}/{epg_stats['total_unique_channels']} channels, "
            f"{epg_stats['written_programmes']} programmes, "
            f"{epg_stats['epg_gz_bytes']} bytes"
        )

    report = {
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "mode": args.mode,
        "total_entries": len(final_entries),
        "dropped_count": len(dropped),
        "dropped": dropped,
        "epg": epg_stats,
    }
    (DIST_DIR / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    write_status_md(
        DIST_DIR / "STATUS.md",
        mode=args.mode,
        group_order=channels_cfg["group_order"],
        final_entries=final_entries,
        dropped=dropped,
        epg_stats=epg_stats,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
