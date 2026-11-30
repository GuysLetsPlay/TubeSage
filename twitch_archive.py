"""Twitch archive discovery and scheduled six-hour VOD downloads."""
from __future__ import annotations

import json
import functools
import os
import queue
import re
import shutil
import socket
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from subprocess import TimeoutExpired
from datetime import date, datetime, time as clock_time
import math
from pathlib import Path

import psutil
from PySide6.QtCore import QThread, Signal

import ytdlp_manager as mgr

SEGMENT_SECONDS = 6 * 60 * 60
CHECKPOINT_SECONDS = 15 * 60
CONCURRENT_CHECKPOINTS = 6
CONCURRENT_FRAGMENTS = 6
WHOLE_VOD_MAX_SECONDS = 24 * 60 * 60
YOUTUBE_TITLE_LIMIT = 100


def clean_filename_component(value: str) -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value or "VOD")
    return re.sub(r"\s+", " ", value).strip(" .") or "VOD"


def safe_name(value: str) -> str:
    return clean_filename_component(value)[:100] or "VOD"


def segment_title_stem(vod: dict, segment: int) -> str:
    """Build a YouTube-ready filename title, preserving both ID markers."""
    prefix = f"E{segment + 1} - "
    numeric_vod_id = str(vod.get("id", "")).removeprefix("v")
    id_label = "Import ID" if vod.get("source") == "local" else "VOD ID"
    suffix = f" {id_label} {clean_filename_component(numeric_vod_id)}"
    if vod.get("stream_id"):
        suffix += f" Stream ID {clean_filename_component(str(vod['stream_id']))}"
    title = clean_filename_component(str(vod.get("title", "VOD")))
    available = YOUTUBE_TITLE_LIMIT - len(prefix) - len(suffix)
    if len(title) > available:
        keep = max(0, available - 3)
        front = (keep + 1) // 2
        back = keep - front
        title = title[:front] + "..." + (title[-back:] if back else "")
    return f"{prefix}{title}{suffix}"


def format_timestamp(seconds: int) -> str:
    hours, remainder = divmod(max(0, seconds), 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def vod_folder(root: str, vod: dict) -> Path:
    return Path(root) / f"{safe_name(vod.get('title', 'VOD'))} [{vod.get('id', '')}]"


def segment_files(folder: Path, vod: dict, segment: int) -> list[Path]:
    """Return existing final or partial files for one segment, including legacy names."""
    vod_id = str(vod.get("id", ""))
    prefixes = (f"E{segment + 1} - ", f"Episode {segment + 1} - ")
    numeric_id = vod_id.removeprefix("v")
    id_label = "Import ID" if vod.get("source") == "local" else "VOD ID"
    markers = (f"[{vod_id}]", f"[{id_label} {numeric_id}]",
               f"{id_label} {numeric_id}")
    try:
        return [path for path in folder.iterdir()
                if path.is_file() and path.name.startswith(prefixes)
                and any(marker in path.name for marker in markers)]
    except OSError:
        return []


def checkpoint_workspace(folder: Path, segment: int) -> Path:
    return folder / ".tubesage-checkpoints" / f"segment-{segment + 1:03d}"


def checkpoint_duration(path: Path) -> float | None:
    """Return the readable media duration, or None for an empty/broken MP4 shell."""
    try:
        stat = path.stat()
    except OSError:
        return None
    return _checkpoint_duration_cached(str(path), stat.st_size, stat.st_mtime_ns)


@functools.lru_cache(maxsize=4096)
def _checkpoint_duration_cached(path: str, size: int, mtime_ns: int) -> float | None:
    ffprobe = mgr.ffmpeg_bin().with_name("ffprobe.exe")
    if not ffprobe.is_file() or size < 1024:
        return None
    try:
        result = subprocess.run(
            [str(ffprobe), "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=45, creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode:
            return None
        duration = float(result.stdout.strip())
        return duration if math.isfinite(duration) and duration > 0 else None
    except (OSError, subprocess.SubprocessError, TypeError, ValueError):
        return None


def checkpoint_is_complete(path: Path, expected_seconds: int) -> bool:
    duration = checkpoint_duration(path)
    return (duration is not None
            and expected_seconds - 3 <= duration <= expected_seconds + 30)


def segment_file_is_complete(path: Path, vod: dict, segment: int) -> bool:
    spans = segment_spans(vod)
    if not 0 <= segment < len(spans):
        return False
    expected = spans[segment][1] - spans[segment][0]
    duration = checkpoint_duration(path)
    return (duration is not None
            and expected - 30 <= duration <= expected + 60)


def video_frame_step(path: Path) -> float:
    """Estimate one video frame in the stream time base for timestamp repair."""
    ffprobe = mgr.ffmpeg_bin().with_name("ffprobe.exe")
    result = subprocess.run(
        [str(ffprobe), "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=avg_frame_rate,time_base", "-of", "json", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=45, creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        raise RuntimeError(result.stderr.strip()[-1000:] or "ffprobe could not read video timing.")
    streams = json.loads(result.stdout).get("streams", [])
    if not streams:
        raise RuntimeError("The checkpoint has no readable video stream.")
    numerator, denominator = map(int, streams[0]["avg_frame_rate"].split("/"))
    tb_num, tb_den = map(int, streams[0]["time_base"].split("/"))
    if min(numerator, denominator, tb_num, tb_den) <= 0:
        raise RuntimeError("The checkpoint video frame rate or time base is invalid.")
    return (tb_den * denominator) / (tb_num * numerator)


def completed_checkpoints(folder: Path, segment: int,
                          vod: dict | None = None) -> int:
    workspace = checkpoint_workspace(folder, segment)
    try:
        if vod is None:
            return sum(1 for path in workspace.glob("checkpoint-*.mp4")
                       if path.is_file() and path.stat().st_size >= 1024)
        start, finish = segment_spans(vod)[segment]
        count = segment_checkpoint_count(vod, segment)
        valid = 0
        for index in range(count):
            expected = min(CHECKPOINT_SECONDS,
                           finish - start - index * CHECKPOINT_SECONDS)
            path = workspace / f"checkpoint-{index:03d}.mp4"
            if expected > 0 and checkpoint_is_complete(path, expected):
                valid += 1
        return valid
    except OSError:
        return 0


def segment_checkpoint_count(vod: dict, segment: int) -> int:
    spans = segment_spans(vod)
    if segment < 0 or segment >= len(spans):
        return 1
    start, finish = spans[segment]
    return max(1, math.ceil((finish - start) / CHECKPOINT_SECONDS))


def segment_spans(vod: dict) -> list[tuple[int, int]]:
    """Return the persisted episode boundaries, defaulting to six-hour spans."""
    duration = max(1, int(vod.get("duration") or SEGMENT_SECONDS))
    lengths = vod.get("segment_lengths")
    if isinstance(lengths, list) and lengths:
        result = []
        start = 0
        for raw_length in lengths:
            try:
                length = int(raw_length)
            except (TypeError, ValueError):
                break
            if length <= 0 or start >= duration:
                break
            finish = min(duration, start + length)
            result.append((start, finish))
            start = finish
        if start < duration:
            while start < duration:
                finish = min(duration, start + SEGMENT_SECONDS)
                result.append((start, finish))
                start = finish
        if result:
            return result
    return [(start, min(duration, start + SEGMENT_SECONDS))
            for start in range(0, duration, SEGMENT_SECONDS)] or [(0, duration)]


def set_segment_spans(vod: dict, spans: list[tuple[int, int]]) -> None:
    vod["segment_lengths"] = [max(1, finish - start) for start, finish in spans]


def normalize_segment_names(folder: Path, vod: dict) -> None:
    """Normalize existing files to the 100-character segment naming format.

    Partial files are renamed as well, using the same basename yt-dlp will use
    on resume. Callers must ensure yt-dlp is not currently writing this VOD.
    """
    for segment in range(len(segment_spans(vod))):
        for path in segment_files(folder, vod, segment):
            suffix = ""
            base = path.name
            for ending in (".part", ".ytdl"):
                if base.endswith(ending):
                    suffix = ending + suffix
                    base = base[:-len(ending)]
            media_ext = Path(base).suffix
            if not media_ext:
                continue
            target = path.with_name(f"{segment_title_stem(vod, segment)}{media_ext}{suffix}")
            if target == path:
                continue
            if target.exists():
                continue
            try:
                path.rename(target)
            except OSError:
                pass


def migrate_legacy_segment_names(folder: Path, vod: dict) -> None:
    """Rename old Episode N outputs so yt-dlp can resume under the E<N> template."""
    vod_id = str(vod.get("id", ""))
    try:
        paths = list(folder.iterdir())
    except OSError:
        return
    for path in paths:
        if not path.is_file():
            continue
        marker = re.escape(f"[{vod_id}]")
        if not re.search(marker, path.name):
            continue
        match = re.match(r"^(?:Episode |E)(\d+) - (.+)$", path.name)
        if not match:
            continue
        suffix = f"VOD ID {vod_id.removeprefix('v')}"
        body = re.sub(marker + r"(?=\.)", suffix, match.group(2))
        target = path.with_name(f"E{match.group(1)} - {body}")
        if not target.exists():
            try:
                path.rename(target)
            except OSError:
                pass


def parse_date(raw: str) -> date | None:
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(raw).date()
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(raw, str) and raw.isdigit() and len(raw) >= 10:
        try:
            return datetime.fromtimestamp(int(raw)).date()
        except (OverflowError, OSError, ValueError):
            return None
    try:
        return datetime.strptime(raw, "%Y%m%d").date()
    except (TypeError, ValueError):
        try:
            return date.fromisoformat(raw[:10])
        except (TypeError, ValueError):
            return None


class VodSearchWorker(QThread):
    found = Signal(list)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, streamer: str, start_date: str, end_date: str = "", parent=None):
        super().__init__(parent)
        self.streamer = streamer.strip().lstrip("@").lower()
        self.start_date = date.fromisoformat(start_date)
        self.end_date = date.fromisoformat(end_date) if end_date else None
        self._cancel = False
        self._proc: subprocess.Popen | None = None

    def cancel(self):
        self._cancel = True
        if self._proc and self._proc.poll() is None:
            try:
                self._proc.kill()
            except OSError:
                pass

    def run(self):
        if not re.fullmatch(r"[A-Za-z0-9_]{1,25}", self.streamer):
            self.failed.emit("Enter a Twitch channel login, such as trimax.")
            return
        if self.end_date and self.end_date < self.start_date:
            self.failed.emit("The end date must be on or after the start date.")
            return
        exe = mgr.ytdlp_path()
        if not exe.exists():
            self.failed.emit("yt-dlp is not installed yet. Finish setup in TubeSage first.")
            return
        url = f"https://www.twitch.tv/{self.streamer}/videos?filter=archives&sort=time"
        date_span = ((self.end_date or date.today()) - self.start_date).days + 1
        playlist_limit = min(1000, max(100, math.ceil(date_span * 4)))
        self.progress.emit(f"Checking Twitch archives for {self.streamer}…")
        # Do not use --flat-playlist here. Twitch's flat entries omit upload_date,
        # so filtering them by date drops every VOD. Expanding playlist entries
        # makes yt-dlp resolve the dates and durations needed by the archive UI.
        args = [str(exe), "--dump-single-json", "--yes-playlist",
                "--playlist-end", str(playlist_limit), "--no-warnings", url]
        try:
            self._proc = subprocess.Popen(args, stdout=subprocess.PIPE,
                                          stderr=subprocess.STDOUT, text=True,
                                          encoding="utf-8", errors="replace",
                                          creationflags=subprocess.CREATE_NO_WINDOW)
            while True:
                try:
                    output, _ = self._proc.communicate(timeout=0.2)
                    break
                except TimeoutExpired:
                    if self._cancel:
                        self._proc.kill()
            proc = type("Result", (), {"returncode": self._proc.returncode,
                                        "stdout": output or "", "stderr": ""})()
            self._proc = None
        except Exception as exc:
            self.failed.emit(f"Twitch search failed: {exc}")
            return
        if proc.returncode:
            self.failed.emit((proc.stderr or proc.stdout).strip()[-2500:]
                             or "Twitch did not return an archive list.")
            return
        if self._cancel:
            return
        try:
            result = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            self.failed.emit(f"Could not read Twitch's VOD list: {exc}")
            return
        entries = result.get("entries") or [result]
        output = []
        for entry in entries:
            if not entry or not entry.get("id"):
                continue
            uploaded = parse_date(entry.get("upload_date") or entry.get("release_timestamp")
                                   or entry.get("timestamp"))
            if uploaded is None or uploaded < self.start_date:
                continue
            if self.end_date and uploaded > self.end_date:
                continue
            vid = str(entry["id"])
            output.append({
                "id": vid,
                "title": entry.get("title") or f"Twitch VOD {vid}",
                "streamer": self.streamer,
                "date": uploaded.isoformat(),
                "duration": int(entry.get("duration") or 0),
                "url": entry.get("webpage_url") or f"https://www.twitch.tv/videos/{vid}",
                "status": "found",
                "segments_done": [],
                "error": "",
                "selected": False,
            })
            if entry.get("live_status") == "is_live":
                output[-1]["status"] = "live"
        output.sort(key=lambda item: (item["date"], item["id"]))
        self.found.emit(output)


class ArchiveDiagnosticsWorker(QThread):
    report_ready = Signal(str)
    progress = Signal(str)

    def __init__(self, vods: list[dict], output_root: str,
                 archive_paused: bool, active_segment: dict | None = None,
                 speed_limit_kbs: int = 0, download_window: tuple[str, str] = ("", ""),
                 parent=None):
        super().__init__(parent)
        self.vods = vods
        self.output_root = Path(output_root)
        self.archive_paused = archive_paused
        self.active_segment = active_segment or {}
        self.speed_limit_kbs = max(0, int(speed_limit_kbs))
        self.download_window = download_window

    def run(self):
        lines = [
            "TubeSage archive health report",
            f"Archive downloads paused: {'yes' if self.archive_paused else 'no'}",
            (f"Saved active episode: {self.active_segment.get('vod_id')} / "
             f"E{int(self.active_segment.get('segment', -1)) + 1}"
             if self.active_segment else "Saved active episode: none"),
            "",
        ]
        try:
            download_processes = [
                {"name": process.name(), "cmdline": process.cmdline()}
                for process in psutil.Process(os.getpid()).children(recursive=True)
                if process.name().lower() in ("yt-dlp.exe", "ffmpeg.exe")]
            process_count = len(download_processes)
            process_limits = []
            for process in download_processes:
                command = process.get("cmdline") or []
                for index, value in enumerate(command[:-1]):
                    if value == "--limit-rate":
                        try:
                            process_limits.append(int(command[index + 1]))
                        except (TypeError, ValueError):
                            pass
                        break
        except (OSError, RuntimeError, psutil.Error):
            process_count = 0
            process_limits = []
        lines.append(f"Visible yt-dlp/FFmpeg processes: {process_count}")
        configured_limit = (f"{self.speed_limit_kbs:,} KB/s"
                            if self.speed_limit_kbs else "unlimited")
        lines.append(f"Configured download speed limit: {configured_limit}")
        if process_limits:
            lines.append(
                f"Observed yt-dlp checkpoint limits total: "
                f"{sum(process_limits):,} bytes/s across {len(process_limits)} process(es)")
        if all(self.download_window):
            lines.append(f"Scheduled download window: {self.download_window[0]}–{self.download_window[1]}")
        lines.append("")
        total_valid = total_invalid = total_missing = total_partial = 0
        for vod in self.vods:
            if self.isInterruptionRequested():
                break
            folder = vod_folder(str(self.output_root), vod)
            spans = segment_spans(vod)
            lines.append(
                f"{vod.get('title', 'VOD')} [{vod.get('id')}] — "
                f"{vod.get('status', 'unknown')}" +
                (f"; error: {vod['error']}" if vod.get("error") else ""))
            current_segment = vod.get("current_segment")
            if str(self.active_segment.get("vod_id")) == str(vod.get("id")):
                current_segment = self.active_segment.get("segment", current_segment)
            for segment, (start, finish) in enumerate(spans):
                workspace = checkpoint_workspace(folder, segment)
                expected_count = segment_checkpoint_count(vod, segment)
                valid = invalid = missing = 0
                for index in range(expected_count):
                    path = workspace / f"checkpoint-{index:03d}.mp4"
                    expected = min(CHECKPOINT_SECONDS,
                                   finish - start - index * CHECKPOINT_SECONDS)
                    if not path.exists():
                        missing += 1
                    elif checkpoint_is_complete(path, expected):
                        valid += 1
                    else:
                        invalid += 1
                        duration = checkpoint_duration(path)
                        detail = ("unreadable or no media" if duration is None
                                  else f"only {duration / 60:.1f} min")
                        lines.append(
                            f"  E{segment + 1} checkpoint {index + 1}: INVALID "
                            f"({path.stat().st_size:,} bytes; {detail})")
                files = [path for path in segment_files(folder, vod, segment)
                         if not path.name.endswith((".part", ".ytdl"))]
                final_note = ""
                if files:
                    duration = checkpoint_duration(files[0])
                    expected_duration = finish - start
                    final_note = (f"; final file {files[0].name} "
                                  + (f"({duration / 3600:.2f} h)"
                                     if duration is not None else "(unreadable)"))
                    if duration is None or duration < expected_duration - 3:
                        lines.append(
                            f"  E{segment + 1}: FINAL FILE NEEDS CHECK "
                            f"(expected about {expected_duration / 3600:.2f} h){final_note}")
                partials = [path for path in workspace.glob("*.part") if path.is_file()]
                relevant = (valid or invalid or partials or files
                            or segment == current_segment)
                if relevant:
                    total_valid += valid
                    total_invalid += invalid
                    total_missing += missing
                    total_partial += len(partials)
                    lines.append(
                        f"  E{segment + 1}: checkpoints {valid}/{expected_count} valid, "
                        f"{invalid} invalid, {missing} missing{final_note}")
                    for path in partials:
                        lines.append(
                            f"    partial {path.name}: {path.stat().st_size:,} bytes")
            lines.append("")
            self.progress.emit(f"Checked {vod.get('title', 'VOD')}")
        lines.extend([
            "Summary",
            f"Valid checkpoints: {total_valid}",
            f"Invalid checkpoint files: {total_invalid}",
            f"Missing checkpoints: {total_missing}",
            f"Interrupted partial files: {total_partial}",
            "",
            "This check only reads files; it does not delete or alter downloads.",
        ])
        self.report_ready.emit("\n".join(lines))


class LocalVodImportWorker(QThread):
    imported = Signal(object)
    failed = Signal(str, str)
    progress = Signal(str)

    def __init__(self, files: list[str], output_root: str, max_gb: float, parent=None):
        super().__init__(parent)
        self.files = [Path(value) for value in files]
        self.output_root = Path(output_root)
        self.max_bytes = max(0, int(max_gb * 1024**3))

    def _probe_duration(self, source: Path) -> int:
        ffprobe = mgr.ffmpeg_bin().with_name("ffprobe.exe")
        if not ffprobe.is_file():
            raise RuntimeError("ffprobe.exe is missing. Reinstall ffmpeg in Settings.")
        result = subprocess.run(
            [str(ffprobe), "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(source)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode:
            raise RuntimeError(result.stderr.strip()[-1500:]
                               or "ffprobe could not read this video file.")
        try:
            duration = int(math.ceil(float(result.stdout.strip())))
        except (TypeError, ValueError) as exc:
            raise RuntimeError("The video file has no readable duration.") from exc
        if duration <= 0:
            raise RuntimeError("The video file has no readable duration.")
        return duration

    def _import_file(self, source: Path) -> dict:
        if not source.is_file():
            raise RuntimeError("The selected file no longer exists.")
        self.output_root.mkdir(parents=True, exist_ok=True)
        source_size = source.stat().st_size
        current_size = directory_size(self.output_root)
        if self.max_bytes and current_size + source_size > self.max_bytes:
            raise RuntimeError(
                "The archive storage allowance needs room for approximately "
                "one more copy of this file while it is split. Increase the "
                "allowance or free archive space, then import again.")
        if shutil.disk_usage(self.output_root).free < source_size:
            raise RuntimeError("There is not enough free disk space for the split episodes.")

        duration = self._probe_duration(source)
        identifier = f"local-{uuid.uuid4().hex[:12]}"
        title = safe_name(source.stem)
        vod = {
            "id": identifier,
            "title": title,
            "streamer": "Local import",
            "date": datetime.fromtimestamp(source.stat().st_mtime).date().isoformat(),
            "duration": duration,
            "url": "",
            "stream_id": "",
            "status": "downloaded",
            "selected": False,
            "segments_done": [],
            "segments_uploaded": [],
            "source": "local",
            "source_path": str(source.resolve()),
            "source_deleted": False,
        }
        folder = vod_folder(str(self.output_root), vod)
        folder.mkdir(parents=True, exist_ok=False)
        count = max(1, math.ceil(duration / SEGMENT_SECONDS))
        try:
            for segment in range(count):
                start = segment * SEGMENT_SECONDS
                segment_duration = min(SEGMENT_SECONDS, duration - start)
                target = folder / f"{segment_title_stem(vod, segment)}.mp4"
                staging = folder / f".importing-episode-{segment + 1:03d}.mp4"
                self.progress.emit(
                    f"Splitting {source.name}: Episode {segment + 1} of {count}")
                result = subprocess.run(
                    [str(mgr.ffmpeg_bin()), "-y", "-hide_banner", "-ss",
                     format_timestamp(start), "-i", str(source), "-t",
                     str(segment_duration), "-map", "0:v?", "-map", "0:a?",
                     "-c", "copy", "-avoid_negative_ts", "make_zero",
                     "-movflags", "+faststart", str(staging)],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=3 * 60 * 60,
                    creationflags=subprocess.CREATE_NO_WINDOW)
                if result.returncode or not staging.is_file() or not staging.stat().st_size:
                    detail = result.stderr.strip()[-1500:]
                    raise RuntimeError(detail or f"Could not create Episode {segment + 1}.")
                staging.replace(target)
                vod["segments_done"].append(segment)
        except Exception:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        return vod

    def run(self):
        for source in self.files:
            self.progress.emit(f"Preparing local VOD: {source.name}")
            try:
                self.imported.emit(self._import_file(source))
            except Exception as exc:
                self.failed.emit(str(source), str(exc))


def schedule_open(start: str, end: str, now: datetime | None = None) -> bool:
    now = now or datetime.now()
    try:
        begins = clock_time.fromisoformat(start)
        finishes = clock_time.fromisoformat(end)
    except (TypeError, ValueError):
        return True
    current = now.time().replace(tzinfo=None)
    if begins == finishes:
        return True
    if begins < finishes:
        return begins <= current < finishes
    return current >= begins or current < finishes


def directory_size(path: Path) -> int:
    total = 0
    try:
        for item in path.rglob("*"):
            if item.is_file():
                try:
                    total += item.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def stop_process_tree(process: subprocess.Popen | None) -> None:
    if not process or process.poll() is not None:
        return
    try:
        subprocess.run(
            ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        pass
    if process.poll() is None:
        try:
            process.kill()
        except OSError:
            pass


class _RateLimitedConnectProxy:
    """Throttle aggregate HTTPS bytes for FFmpeg external HLS downloads."""

    def __init__(self, bytes_per_second: int):
        self._rate = max(1, int(bytes_per_second))
        # Keep the burst proportional to the configured rate. A fixed 16 KiB
        # minimum effectively allowed a 1 KB/s limit to burst for many seconds.
        self._burst = max(1, min(self._rate // 10, 256 * 1024))
        self._tokens = float(self._burst)
        self._last_refill = time.monotonic()
        self._rate_lock = threading.Lock()
        self._connections_lock = threading.Lock()
        self._connections: set[socket.socket] = set()
        self._stopping = threading.Event()
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(32)
        self._listener.settimeout(0.5)
        self.url = f"http://127.0.0.1:{self._listener.getsockname()[1]}"
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def set_rate(self, bytes_per_second: int):
        with self._rate_lock:
            self._rate = max(1, int(bytes_per_second))
            self._burst = max(1, min(self._rate // 10, 256 * 1024))
            self._tokens = min(self._tokens, float(self._burst))

    def _burst_size(self) -> int:
        with self._rate_lock:
            return self._burst

    def _take_tokens(self, amount: int):
        remaining = amount
        while remaining > 0 and not self._stopping.is_set():
            with self._rate_lock:
                now = time.monotonic()
                self._tokens = min(
                    float(self._burst),
                    self._tokens + (now - self._last_refill) * self._rate)
                self._last_refill = now
                granted = min(remaining, int(self._tokens))
                if granted:
                    self._tokens -= granted
                    remaining -= granted
                delay = min(0.1, max(0.001, (remaining - self._tokens) / self._rate))
            if remaining:
                self._stopping.wait(delay)

    @staticmethod
    def _close(sock: socket.socket | None):
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def _handle(self, client: socket.socket):
        upstream = None
        try:
            client.settimeout(10)
            request = bytearray()
            while b"\r\n\r\n" not in request and len(request) < 16 * 1024:
                chunk = client.recv(4096)
                if not chunk:
                    return
                request.extend(chunk)
            first_line = bytes(request).split(b"\r\n", 1)[0].decode(
                "ascii", errors="replace")
            match = re.fullmatch(r"CONNECT\s+(\[[^\]]+\]|[^:\s]+):(\d+)\s+HTTP/\d(?:\.\d)?",
                                 first_line, flags=re.IGNORECASE)
            if not match:
                client.sendall(b"HTTP/1.1 501 Unsupported proxy request\r\nConnection: close\r\n\r\n")
                return
            host = match.group(1).strip("[]")
            port = int(match.group(2))
            upstream = socket.create_connection((host, port), timeout=15)
            client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            client.settimeout(None)
            upstream.settimeout(None)
            directions = ((client, upstream, False), (upstream, client, True))

            def relay(source: socket.socket, target: socket.socket, limited: bool):
                try:
                    while not self._stopping.is_set():
                        data = source.recv(64 * 1024)
                        if not data:
                            break
                        if limited:
                            offset = 0
                            while offset < len(data) and not self._stopping.is_set():
                                size = min(len(data) - offset, self._burst_size())
                                self._take_tokens(size)
                                target.sendall(data[offset:offset + size])
                                offset += size
                        else:
                            target.sendall(data)
                except OSError:
                    pass
                finally:
                    try:
                        target.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass

            relays = [threading.Thread(target=relay, args=direction, daemon=True)
                      for direction in directions]
            for thread in relays:
                thread.start()
            for thread in relays:
                thread.join()
        except (OSError, ValueError):
            pass
        finally:
            self._close(upstream)
            self._close(client)
            with self._connections_lock:
                self._connections.discard(client)
                if upstream:
                    self._connections.discard(upstream)

    def _serve(self):
        while not self._stopping.is_set():
            try:
                client, _address = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._connections_lock:
                self._connections.add(client)
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def close(self):
        self._stopping.set()
        self._close(self._listener)
        with self._connections_lock:
            connections = list(self._connections)
        for connection in connections:
            self._close(connection)
        self._thread.join(timeout=2)


class ArchiveDownloadWorker(QThread):
    changed = Signal(str, str, str)  # VOD id, state, message
    segment_started = Signal(str, int, int)  # VOD id, zero-based segment, total segments
    segment_done = Signal(str, int)
    progress = Signal(str)
    download_speed = Signal(str)
    checkpoint_started = Signal(str, int, int)
    checkpoint_progress = Signal(str, int, int, float)
    stopped = Signal()
    segment_rebased = Signal(str, object)  # VOD id, updated segment plan and status

    def __init__(self, vods: list[dict], output_root: str, start_time: str,
                 end_time: str, max_gb: float, speed_limit_kbs: int = 0,
                 window_finish: str = "finish_segment", parent=None,
                 finish_only: tuple[str, int] | None = None):
        super().__init__(parent)
        self.vods = vods
        self.output_root = Path(output_root)
        self.start_time = start_time
        self.end_time = end_time
        self.max_bytes = max(0, int(max_gb * 1024**3))
        self.speed_limit_kbs = max(0, int(speed_limit_kbs))
        self.window_finish = window_finish
        self.finish_only = finish_only
        self.finish_completed = False
        self._resume_after_finish = False
        self._next_download_speed_limit_kbs: int | None = None
        self._speed_limit_lock = threading.Lock()
        self._cancel = False
        self._pause_requested = False
        self._processes: set[subprocess.Popen] = set()
        self._process_lock = threading.Lock()
        self._rate_proxy_lock = threading.Lock()
        self._rate_proxy: _RateLimitedConnectProxy | None = None
        self._rate_lock = threading.Lock()
        # Rate is measured from changing bytes anywhere in each active
        # checkpoint workspace. yt-dlp's .part file can be only a tiny
        # metadata marker when FFmpeg writes the media output directly.
        self._rate_samples: dict[str, tuple[float, int, float]] = {}
        self._rate_users: dict[str, int] = {}
        self._process_output_sizes: dict[int, tuple[float, int]] = {}
        self._process_rates: dict[int, tuple[float, float]] = {}
        self._adapter_rate_lock = threading.Lock()
        self._adapter_receive_bytes: dict[str, int] = {}
        self._adapter_sample_time = 0.0
        self._adapter_receive_rate = 0.0
        self._window_closed = threading.Event()
        self._storage_full = threading.Event()
        self._segment_failed = threading.Event()
        self._segment_active = threading.Event()
        self._assembling_segment = threading.Event()
        self._finish_requested = threading.Event()
        self._current_vod: dict | None = None
        self._current_segment = -1

    def set_speed_limit_for_next_download(self, speed_limit_kbs: int) -> None:
        """Stage a limit for the next episode or whole-VOD transfer."""
        with self._speed_limit_lock:
            self._next_download_speed_limit_kbs = max(0, int(speed_limit_kbs))

    def _apply_staged_speed_limit(self) -> None:
        with self._speed_limit_lock:
            if self._next_download_speed_limit_kbs is None:
                return
            self.speed_limit_kbs = self._next_download_speed_limit_kbs
            self._next_download_speed_limit_kbs = None

    def _http_proxy_for_limit(self) -> str | None:
        if self.speed_limit_kbs <= 0:
            return None
        with self._rate_proxy_lock:
            if self._rate_proxy is None:
                self._rate_proxy = _RateLimitedConnectProxy(
                    self.speed_limit_kbs * 1000)
            else:
                self._rate_proxy.set_rate(self.speed_limit_kbs * 1000)
            return self._rate_proxy.url

    def _close_rate_proxy(self):
        with self._rate_proxy_lock:
            proxy, self._rate_proxy = self._rate_proxy, None
        if proxy:
            proxy.close()

    def cancel(self):
        self._cancel = True
        self._stop_processes()

    def pause(self):
        if self._finish_requested.is_set():
            self._resume_after_finish = False
        self._pause_requested = True
        self._stop_processes()

    def finish_current_episode(self) -> bool:
        """Stop current checkpoint jobs and finalize their contiguous completed prefix."""
        if (not self._segment_active.is_set() or self._assembling_segment.is_set()
                or self._cancel or self._finish_requested.is_set()):
            return False
        self._resume_after_finish = not self._pause_requested
        if self._current_vod:
            folder = vod_folder(str(self.output_root), self._current_vod)
            uploaded = {int(i) for i in self._current_vod.get("segments_uploaded", [])}
            future_final = [index for index in range(
                self._current_segment + 1, len(segment_spans(self._current_vod)))
                if index in uploaded or any(
                    path.is_file() and not path.name.endswith((".part", ".ytdl"))
                    and segment_file_is_complete(path, self._current_vod, index)
                    for path in segment_files(folder, self._current_vod, index))]
            if future_final:
                self.progress.emit(
                    "Cannot insert an episode because later episodes are already finalized or uploaded: "
                    + ", ".join(f"E{i + 1}" for i in future_final))
                return False
        self._finish_requested.set()
        self._stop_processes()
        return True

    def _finish_saved_episode(self, vod: dict, segment: int) -> str:
        folder = vod_folder(str(self.output_root), vod)
        spans = segment_spans(vod)
        if not 0 <= segment < len(spans):
            return "The saved episode number is no longer available."
        future_final = [index for index in range(segment + 1, len(spans))
                        if index in {int(i) for i in vod.get("segments_uploaded", [])}
                        or any(path.is_file() and not path.name.endswith((".part", ".ytdl"))
                               and segment_file_is_complete(path, vod, index)
                               for path in segment_files(folder, vod, index))]
        if future_final:
            return ("Cannot insert a short episode because later episodes are already finalized or uploaded: "
                    + ", ".join(f"E{i + 1}" for i in future_final))
        start, finish = spans[segment]
        workspace = checkpoint_workspace(folder, segment)
        count = segment_checkpoint_count(vod, segment)
        chunks = [workspace / f"checkpoint-{index:03d}.mp4" for index in range(count)]
        valid_prefix = 0
        for index, path in enumerate(chunks):
            expected = min(CHECKPOINT_SECONDS, finish - start - index * CHECKPOINT_SECONDS)
            if expected > 0 and checkpoint_is_complete(path, expected):
                valid_prefix += 1
            elif path.exists() and path.suffix == ".mp4":
                # Interrupted FFmpeg often leaves an empty MP4 container; it is
                # safe to discard because it contains no complete checkpoint.
                path.unlink(missing_ok=True)
        if not valid_prefix:
            return ("No complete 15-minute checkpoint is available yet. Resume the download, "
                    "then use Finish Early after at least one checkpoint completes.")
        chunks = chunks[:valid_prefix]
        prefix_seconds = sum(min(
            CHECKPOINT_SECONDS, finish - start - index * CHECKPOINT_SECONDS)
            for index in range(valid_prefix))
        assembled, error, _window_closed = self._assemble_segment(
            vod, segment, chunks, folder, workspace, prefix_seconds)
        if not assembled:
            return error or f"Could not assemble E{segment + 1}."
        cutoff = start + prefix_seconds
        error = self._rebase_after_early_finish(
            vod, folder, spans, segment, cutoff)
        if error:
            return error
        self.segment_rebased.emit(str(vod["id"]), {
            "segment_lengths": list(vod["segment_lengths"]),
            "segments_done": list(vod.get("segments_done", [])) + [segment],
            "segments_uploaded": list(vod.get("segments_uploaded", [])),
            "current_segment": segment + 1,
            "cutoff": cutoff,
        })
        self.segment_done.emit(str(vod["id"]), segment)
        self.changed.emit(str(vod["id"]), "paused", "Finished a short episode from saved checkpoints")
        self.finish_completed = True
        return ""

    def _stop_processes(self) -> None:
        with self._process_lock:
            processes = list(self._processes)
        if not processes:
            return
        with ThreadPoolExecutor(max_workers=len(processes)) as pool:
            list(pool.map(stop_process_tree, processes))

    @staticmethod
    def _workspace_bytes(workspace: Path) -> int:
        try:
            return sum(path.stat().st_size for path in workspace.iterdir()
                       if path.is_file())
        except OSError:
            return 0

    def _begin_rate_tracking(self, workspace: Path) -> str:
        key = str(workspace)
        now = time.monotonic()
        with self._rate_lock:
            users = self._rate_users.get(key, 0)
            if users == 0:
                self._rate_samples[key] = (now, self._workspace_bytes(workspace), 0.0)
            self._rate_users[key] = users + 1
        return key

    def _sample_output_rate(self, key: str, workspace: Path,
                            now: float) -> float:
        with self._rate_lock:
            previous = self._rate_samples.get(key)
            if previous is None:
                self._rate_samples[key] = (now, self._workspace_bytes(workspace), 0.0)
                rate = 0.0
            else:
                previous_time, previous_bytes, previous_rate = previous
                elapsed = now - previous_time
                if elapsed >= 0.75:
                    current_bytes = self._workspace_bytes(workspace)
                    rate = max(0.0, (current_bytes - previous_bytes)
                               / elapsed / (1024 ** 2))
                    self._rate_samples[key] = (now, current_bytes, rate)
                else:
                    rate = previous_rate
            active_rates = [sample[2] for workspace_key, sample
                            in self._rate_samples.items()
                            if self._rate_users.get(workspace_key, 0) > 0]
            return sum(active_rates)

    def _end_rate_tracking(self, key: str) -> None:
        with self._rate_lock:
            users = self._rate_users.get(key, 0) - 1
            if users <= 0:
                self._rate_users.pop(key, None)
                self._rate_samples.pop(key, None)
            else:
                self._rate_users[key] = users

    @staticmethod
    def _parse_rate_mib(value: str, unit: str) -> float:
        scale = {
            "B": 1, "kB": 1000, "KiB": 1024,
            "MB": 1000 ** 2, "MiB": 1024 ** 2,
            "GB": 1000 ** 3, "GiB": 1024 ** 3,
        }.get(unit, 0)
        return float(value) * scale / (1024 ** 2) if scale else 0.0

    def _record_process_rate(self, process_id: int, rate_mib: float,
                             now: float) -> float:
        with self._rate_lock:
            self._process_rates[process_id] = (now, max(0.0, rate_mib))
            return sum(rate for stamp, rate in self._process_rates.values()
                       if now - stamp <= 4.0)

    def _progress_line_rate(self, process_id: int, line: str,
                            now: float) -> float | None:
        # yt-dlp's native progress line includes its measured transfer rate.
        rate_match = re.search(
            r"\bat\s+([\d.]+)\s*(KiB|MiB|GiB|kB|MB|GB|B)/s\b", line)
        if rate_match:
            rate = self._parse_rate_mib(*rate_match.groups())
            return self._record_process_rate(process_id, rate, now)

        # FFmpeg reports cumulative muxed bytes in its stats lines even when
        # its temporary output file is buffered or not yet visible on disk.
        size_match = re.search(
            r"\b(?:size|Lsize)=\s*([\d.]+)\s*(KiB|kB|MiB|MB|GiB|GB|B)\b", line)
        if not size_match:
            return None
        size_bytes = int(self._parse_rate_mib(*size_match.groups()) * (1024 ** 2))
        with self._rate_lock:
            previous = self._process_output_sizes.get(process_id)
            self._process_output_sizes[process_id] = (now, size_bytes)
            if previous is None:
                return None
            previous_time, previous_bytes = previous
            elapsed = now - previous_time
            if elapsed < 0.25:
                return None
            rate = max(0, size_bytes - previous_bytes) / elapsed / (1024 ** 2)
            self._process_rates[process_id] = (now, rate)
            return sum(value for stamp, value in self._process_rates.values()
                       if now - stamp <= 4.0)

    def _current_process_rate(self, now: float) -> float:
        with self._rate_lock:
            return sum(rate for stamp, rate in self._process_rates.values()
                       if now - stamp <= 4.0)

    def _sample_adapter_receive_rate(self, now: float) -> float:
        """Read OS network-interface counters when downloader progress is absent.

        FFmpeg may receive HLS data without promptly growing its output file or
        reporting output progress. Use the busiest interface rather than
        summing all interfaces, which can double-count VPN and virtual traffic.
        """
        with self._adapter_rate_lock:
            if now - self._adapter_sample_time < 0.75:
                return self._adapter_receive_rate
            try:
                current = {
                    name: int(stats.bytes_recv)
                    for name, stats in
                    (psutil.net_io_counters(pernic=True) or {}).items()
                }
            except (OSError, RuntimeError, psutil.Error):
                return self._adapter_receive_rate
            elapsed = now - self._adapter_sample_time
            rates = []
            if elapsed > 0 and self._adapter_sample_time:
                for name, received in current.items():
                    previous = self._adapter_receive_bytes.get(name)
                    if previous is not None and received >= previous:
                        rates.append((received - previous) / elapsed / (1024 ** 2))
            self._adapter_receive_bytes = current
            self._adapter_sample_time = now
            self._adapter_receive_rate = max(rates, default=0.0)
            return self._adapter_receive_rate

    @staticmethod
    def _estimated_checkpoint_bytes_per_second(workspace: Path) -> float:
        """Estimate media density from completed checkpoints in this VOD."""
        checkpoints_root = workspace.parent
        sizes = []
        try:
            for path in checkpoints_root.glob("segment-*/checkpoint-*.mp4"):
                if (path.parent == workspace and path.name.endswith(".part")):
                    continue
                if path.is_file():
                    size = path.stat().st_size
                    if size > 0:
                        sizes.append(size)
        except OSError:
            return 0.0
        if not sizes:
            return 0.0
        return sum(sizes) / (len(sizes) * CHECKPOINT_SECONDS)

    def _wait_for_window(self) -> bool:
        while (not self._cancel and not self._pause_requested
               and not schedule_open(self.start_time, self.end_time)):
            self.progress.emit(f"Download window closed; resumes at {self.start_time}.")
            for _ in range(20):
                if self._cancel or self._pause_requested:
                    return False
                time.sleep(3)
        return not self._cancel and not self._pause_requested

    def _window_should_stop_active_work(self) -> bool:
        return (not schedule_open(self.start_time, self.end_time)
                and self.window_finish != "finish_segment")

    def _run_process(self, args: list[str], cwd: Path | None = None,
                     tracked_file: Path | None = None,
                     checkpoint_context: tuple[str, int, int, int] | None = None,
                     whole_vod_context: tuple[str, int] | None = None):
        """Run yt-dlp/ffmpeg and stop promptly at a window boundary."""
        failed = ""
        window_closed = False
        process: subprocess.Popen | None = None
        reader: threading.Thread | None = None
        rate_key = None
        try:
            process = subprocess.Popen(
                args, cwd=str(cwd) if cwd else None, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW)
            with self._process_lock:
                self._processes.add(process)
            rate_workspace = tracked_file.parent if tracked_file else None
            if rate_workspace:
                rate_key = self._begin_rate_tracking(rate_workspace)
            output_lines: queue.Queue[str] = queue.Queue()

            def read_output():
                pending = bytearray()
                if process.stdout is None:
                    return
                while True:
                    try:
                        data = os.read(process.stdout.fileno(), 4096)
                    except (OSError, ValueError):
                        break
                    if not data:
                        break
                    for byte in data:
                        if byte in (10, 13):
                            if pending:
                                output_lines.put(pending.decode("utf-8", errors="replace"))
                                pending.clear()
                        else:
                            pending.append(byte)
                if pending:
                    output_lines.put(pending.decode("utf-8", errors="replace"))

            reader = threading.Thread(target=read_output, daemon=True)
            reader.start()
            if (self._cancel or self._pause_requested or self._finish_requested.is_set()
                    or self._segment_failed.is_set()
                    or self._window_closed.is_set() or self._storage_full.is_set()):
                stop_process_tree(process)
            last_size_check = time.monotonic()
            last_rate_check = time.monotonic()
            last_checkpoint_estimate = time.monotonic()
            estimated_checkpoint_seconds = 0.0
            while (process.poll() is None and not self._cancel
                   and not self._pause_requested and not self._segment_failed.is_set()
                   and not self._window_closed.is_set() and not self._storage_full.is_set()):
                now = time.monotonic()
                if (self.max_bytes and now - last_size_check >= 30
                        and directory_size(self.output_root) >= self.max_bytes):
                    self._storage_full.set()
                    self._stop_processes()
                    failed = "Storage allowance reached"
                    break
                if now - last_size_check >= 30:
                    last_size_check = now
                if self._window_should_stop_active_work():
                    self._window_closed.set()
                    self._stop_processes()
                    window_closed = True
                    break
                try:
                    line = output_lines.get(timeout=0.25)
                except queue.Empty:
                    line = ""
                if line and line.strip():
                    clean = line.strip()
                    progress_rate = self._progress_line_rate(
                        process.pid, clean, time.monotonic())
                    if progress_rate is not None:
                        sample_time = time.monotonic()
                        output_rate = (self._sample_output_rate(
                            rate_key, rate_workspace, sample_time)
                            if rate_key and rate_workspace else 0.0)
                        adapter_rate = self._sample_adapter_receive_rate(sample_time)
                        self.download_speed.emit(
                            f"{max(progress_rate, output_rate, adapter_rate):.2f} MiB/s")
                    fps = re.search(r"\bfps=\s*([\d.]+)", clean)
                    ffmpeg_speed = re.search(r"\bspeed=\s*([^\s]+)", clean)
                    media_time = re.search(
                        r"\btime=\s*(\d{1,2}):(\d{2}):(\d{2}(?:\.\d+)?)", clean)
                    if checkpoint_context and media_time:
                        hours, minutes, seconds = media_time.groups()
                        elapsed = min(
                            checkpoint_context[3],
                            int(hours) * 3600 + int(minutes) * 60 + float(seconds))
                        self.checkpoint_progress.emit(
                            checkpoint_context[0], checkpoint_context[1],
                            checkpoint_context[2], elapsed)
                    if whole_vod_context:
                        percent = re.search(r"\[download\]\s+([\d.]+)%", clean)
                        if percent:
                            downloaded_seconds = min(
                                whole_vod_context[1],
                                whole_vod_context[1] * float(percent.group(1)) / 100)
                            segment = min(
                                max(0, math.ceil(whole_vod_context[1] / SEGMENT_SECONDS) - 1),
                                int(downloaded_seconds // SEGMENT_SECONDS))
                            segment_seconds = min(
                                SEGMENT_SECONDS,
                                max(0, downloaded_seconds - segment * SEGMENT_SECONDS))
                            self.checkpoint_progress.emit(
                                whole_vod_context[0], segment, 10_000,
                                segment_seconds)
                    if fps:
                        detail = f"FFmpeg processing: {fps.group(1)} FPS"
                        if ffmpeg_speed:
                            detail += f" ({ffmpeg_speed.group(1)} media speed)"
                        self.progress.emit(detail)
                    else:
                        self.progress.emit(clean[-220:])
                now = time.monotonic()
                if rate_key and rate_workspace and now - last_rate_check >= 1.0:
                    rate_mib = self._sample_output_rate(rate_key, rate_workspace, now)
                    adapter_rate = self._sample_adapter_receive_rate(now)
                    self.download_speed.emit(
                        f"{max(rate_mib, self._current_process_rate(now), adapter_rate):.2f} MiB/s")
                    if checkpoint_context and rate_workspace:
                        media_bytes_per_second = self._estimated_checkpoint_bytes_per_second(
                            rate_workspace)
                        with self._rate_lock:
                            active_checkpoints = max(1, self._rate_users.get(rate_key, 1))
                        elapsed = max(0.0, now - last_checkpoint_estimate)
                        last_checkpoint_estimate = now
                        if media_bytes_per_second > 0 and adapter_rate > 0:
                            estimated_checkpoint_seconds = min(
                                max(0.0, checkpoint_context[3] - 1),
                                estimated_checkpoint_seconds +
                                elapsed * adapter_rate * (1024 ** 2) /
                                active_checkpoints / media_bytes_per_second)
                            self.checkpoint_progress.emit(
                                checkpoint_context[0], checkpoint_context[1],
                                checkpoint_context[2], estimated_checkpoint_seconds)
                    last_rate_check = now
            code = process.wait()
            if self._window_closed.is_set():
                window_closed = True
            if self._storage_full.is_set():
                failed = "Storage allowance reached"
            return code, failed, window_closed
        except Exception as exc:
            if process and process.poll() is None:
                stop_process_tree(process)
            return 1, str(exc), window_closed
        finally:
            if process:
                if reader:
                    reader.join(timeout=1)
                if process.stdout:
                    try:
                        process.stdout.close()
                    except OSError:
                        pass
                if rate_key:
                    self._end_rate_tracking(rate_key)
                with self._process_lock:
                    self._processes.discard(process)
                with self._rate_lock:
                    self._process_output_sizes.pop(process.pid, None)
                    self._process_rates.pop(process.pid, None)

    def _download_checkpoint(self, exe: Path, vod: dict, segment: int,
                             checkpoint: int, start: int, finish: int,
                             workspace: Path, speed_limit_kbs: int = 0):
        if (self._cancel or self._pause_requested or self._finish_requested.is_set()
                or self._window_closed.is_set()
                or self._storage_full.is_set()
                or self._segment_failed.is_set()):
            return 1, "", self._window_closed.is_set()
        if self._window_should_stop_active_work():
            self._window_closed.set()
            self._stop_processes()
            return 1, "", True
        output = workspace / f"checkpoint-{checkpoint:03d}.mp4"
        if output.is_file() and output.stat().st_size:
            return 0, "", False
        output.unlink(missing_ok=True)
        # The interrupted ffmpeg output is not a resumable MP4; preserve earlier
        # checkpoints and redo only this short time slice.
        for suffix in (".mp4.part", ".mp4.ytdl", ".part", ".ytdl"):
            (workspace / f"checkpoint-{checkpoint:03d}{suffix}").unlink(missing_ok=True)
        template = str(workspace / f"checkpoint-{checkpoint:03d}.%(ext)s")
        args = [str(exe), "--newline", "--continue", "--no-playlist",
                "--download-sections", f"*{format_timestamp(start)}-{format_timestamp(finish)}",
                "--no-force-keyframes-at-cuts", "--remux-video", "mp4",
                "--downloader-args",
                f"ffmpeg_i:-http_multiple 1" + (
                    f" -http_proxy {self._http_proxy_for_limit()}"
                    if speed_limit_kbs else ""),
                "-f", "bv*+ba/b", "-o", template,
                *mgr.ensure_ffmpeg_flag(), *mgr.ensure_js_flag(), vod["url"]]
        if speed_limit_kbs:
            args[1:1] = ["--limit-rate", str(speed_limit_kbs * 1000)]
        self.progress.emit(f"{vod['title']} — E{segment + 1}, checkpoint {checkpoint + 1}")
        self.checkpoint_started.emit(str(vod["id"]), segment, checkpoint)
        return self._run_process(
            args, tracked_file=output.with_name(output.name + ".part"),
            checkpoint_context=(str(vod["id"]), segment, checkpoint, finish - start))

    def _assemble_segment(self, vod: dict, segment: int, chunks: list[Path],
                          folder: Path, workspace: Path,
                          expected_seconds: int | None = None):
        concat_list = workspace / "concat.txt"
        concat_list.write_text("".join(f"file '{chunk.name}'\n" for chunk in chunks),
                               encoding="utf-8")
        staging = workspace / "assembled.mp4"
        staging.unlink(missing_ok=True)
        if expected_seconds is None:
            start, finish = segment_spans(vod)[segment]
            expected_seconds = finish - start
        try:
            frame_step = max(1, round(video_frame_step(chunks[0])))
        except (OSError, RuntimeError, ValueError, KeyError, ZeroDivisionError) as exc:
            return False, f"Could not read checkpoint video timing: {exc}", False
        args = [str(mgr.ffmpeg_bin()), "-y", "-hide_banner", "-f", "concat",
                "-safe", "1", "-i", concat_list.name, "-map", "0", "-c", "copy",
                # FFmpeg's range-cut files can carry Twitch's original HLS
                # timestamps through each checkpoint. Concatenating those
                # files verbatim inserts large timestamp gaps into the video
                # track even though the audio and downloaded media are six
                # hours long. Rebuild presentation timestamps from each
                # packet's duration while retaining H.264 composition offsets.
                # Reset each video packet to a constant frame step while retaining
                # its composition offset. Use the source time base and average frame
                # rate; multiplying by packet duration accumulated timing errors.
                "-bsf:v", f"setts=pts=N*{frame_step}+PTS-DTS:dts=N*{frame_step}",
                "-movflags", "+faststart", staging.name]
        code, failed, window_closed = self._run_process(args, cwd=workspace)
        if self._cancel or self._pause_requested or window_closed:
            staging.unlink(missing_ok=True)
            return False, failed, window_closed
        if code:
            return False, failed or f"Could not assemble E{segment + 1} (ffmpeg exit {code}).", False
        duration = checkpoint_duration(staging)
        if (duration is None
                or not expected_seconds - 3 <= duration <= expected_seconds + 30):
            staging.unlink(missing_ok=True)
            return (False, failed or
                    f"FFmpeg produced an unreadable or incomplete E{segment + 1} file "
                    f"({duration if duration is not None else 'no duration'} seconds; "
                    f"expected about {expected_seconds}).", False)
        target = folder / f"{segment_title_stem(vod, segment)}.mp4"
        if target.exists():
            staging.unlink(missing_ok=True)
            return False, f"Completed output already exists: {target.name}", False
        staging.replace(target)
        concat_list.unlink(missing_ok=True)
        for chunk in chunks:
            chunk.unlink(missing_ok=True)
        (workspace / "legacy-uncheckpointed.mp4.part").unlink(missing_ok=True)
        try:
            workspace.rmdir()
            workspace.parent.rmdir()
        except OSError:
            pass
        return True, "", False

    def _preserve_legacy_partial(self, folder: Path, vod: dict, segment: int,
                                 workspace: Path) -> None:
        """Keep an old monolithic partial; it cannot be safely split/resumed."""
        legacy = workspace / "legacy-uncheckpointed.mp4.part"
        if legacy.exists():
            return
        for path in segment_files(folder, vod, segment):
            if path.name.endswith((".part", ".ytdl")):
                try:
                    path.rename(legacy)
                    self.progress.emit(
                        f"Saved the old E{segment + 1} partial; checkpointed progress starts now.")
                    return
                except OSError:
                    return

    def _download_whole_vod(self, exe: Path, vod: dict, folder: Path,
                            duration: int, count: int):
        """Download a short VOD resumably, then split it into six-hour files."""
        vod_key = str(vod.get("id", "")).removeprefix("v")
        prefix = f"whole-vod-{vod_key}"
        output = folder / f"{prefix}.mp4"
        if not output.is_file() or not output.stat().st_size:
            if not self._wait_for_window():
                return "", False
            self._apply_staged_speed_limit()
            for segment in range(count):
                if segment not in vod.get("segments_done", []) and segment not in vod.get("segments_uploaded", []):
                    self.segment_started.emit(str(vod["id"]), segment, count)
                    break
            self.progress.emit(
                f"{vod['title']} — downloading full VOD with "
                f"{CONCURRENT_FRAGMENTS} concurrent HLS fragments; yt-dlp resumes saved fragments.")
            args = [str(exe), "--newline", "--continue", "--no-playlist",
                    "--concurrent-fragments",
                    str(1 if self.speed_limit_kbs else CONCURRENT_FRAGMENTS),
                    "--remux-video", "mp4", "-f", "bv*+ba/b",
                    "-o", str(folder / f"{prefix}.%(ext)s"),
                    *mgr.ensure_ffmpeg_flag(), *mgr.ensure_js_flag(), vod["url"]]
            if self.speed_limit_kbs:
                args[1:1] = ["--limit-rate", str(self.speed_limit_kbs * 1000)]
            code, failed, window_closed = self._run_process(
                args, tracked_file=output.with_name(output.name + ".part"),
                whole_vod_context=(str(vod["id"]), duration))
            if self._cancel or self._pause_requested or window_closed:
                return "", window_closed
            if failed or code:
                return failed or f"yt-dlp stopped downloading the complete VOD (exit {code})", False
            if not output.is_file() or not output.stat().st_size:
                return "Whole-VOD download finished without a usable MP4 file", False

        current_size = directory_size(self.output_root)
        source_size = output.stat().st_size
        if self.max_bytes and current_size + source_size > self.max_bytes:
            return ("Whole-VOD mode needs temporary room for the source and split "
                    "episodes. Increase the storage allowance to continue."), False

        for segment in range(count):
            if segment in vod.get("segments_done", []) or segment in vod.get("segments_uploaded", []):
                continue
            if not self._wait_for_window():
                return "", self._window_closed.is_set()
            self.segment_started.emit(str(vod["id"]), segment, count)
            start = segment * SEGMENT_SECONDS
            segment_duration = min(SEGMENT_SECONDS, duration - start)
            target = folder / f"{segment_title_stem(vod, segment)}.mp4"
            if target.is_file() and target.stat().st_size:
                vod.setdefault("segments_done", []).append(segment)
                self.segment_done.emit(str(vod["id"]), segment)
                continue
            staging = folder / f".tubesage-episode-{segment + 1:03d}.mp4"
            staging.unlink(missing_ok=True)
            self.progress.emit(
                f"{vod['title']} — splitting full VOD into E{segment + 1}/{count}")
            args = [str(mgr.ffmpeg_bin()), "-y", "-hide_banner", "-ss",
                    format_timestamp(start), "-i", str(output), "-t",
                    str(segment_duration), "-map", "0", "-c", "copy",
                    "-avoid_negative_ts", "make_zero", "-movflags", "+faststart",
                    str(staging)]
            code, failed, window_closed = self._run_process(args)
            if self._cancel or self._pause_requested or window_closed:
                staging.unlink(missing_ok=True)
                return "", window_closed
            if failed or code or not staging.is_file() or not staging.stat().st_size:
                staging.unlink(missing_ok=True)
                return failed or f"Could not split E{segment + 1} from the full VOD (ffmpeg exit {code})", False
            if target.exists():
                staging.unlink(missing_ok=True)
                return f"Completed output already exists: {target.name}", False
            staging.replace(target)
            vod.setdefault("segments_done", []).append(segment)
            self.segment_done.emit(str(vod["id"]), segment)

        output.unlink(missing_ok=True)
        for partial in folder.glob(f"{prefix}.*"):
            if partial.is_file() and partial.name.endswith((".part", ".ytdl")):
                partial.unlink(missing_ok=True)
        return "", False

    def _rebase_after_early_finish(self, vod: dict, folder: Path,
                                   old_spans: list[tuple[int, int]], segment: int,
                                   cutoff: int) -> str:
        """Insert the short episode and shift only resumable checkpoint media."""
        uploaded = {int(i) for i in vod.get("segments_uploaded", [])}
        done = {int(i) for i in vod.get("segments_done", [])}
        future_final = [index for index in range(segment + 1, len(old_spans))
                        if index in uploaded or any(
                            path.is_file() and not path.name.endswith((".part", ".ytdl"))
                            and segment_file_is_complete(path, vod, index)
                            for path in segment_files(folder, vod, index))]
        if future_final:
            return ("Cannot insert an episode while later episodes are already finalized or uploaded: "
                    + ", ".join(f"E{i + 1}" for i in future_final))

        duration = int(vod.get("duration") or cutoff)
        spans = list(old_spans[:segment]) + [(old_spans[segment][0], cutoff)]
        cursor = cutoff
        while cursor < duration:
            end = min(duration, cursor + SEGMENT_SECONDS)
            spans.append((cursor, end))
            cursor = end

        # Preserve completed checkpoint files from the old current/later spans by
        # mapping their source timestamps into the new episode/checkpoint indexes.
        saved: list[tuple[int, Path]] = []
        for old_index in range(segment, len(old_spans)):
            old_start, old_finish = old_spans[old_index]
            workspace = checkpoint_workspace(folder, old_index)
            for path in workspace.glob("checkpoint-*.mp4"):
                match = re.fullmatch(r"checkpoint-(\d+)\.mp4", path.name)
                if not match or not path.is_file():
                    continue
                checkpoint = int(match.group(1))
                checkpoint_start = old_start + checkpoint * CHECKPOINT_SECONDS
                expected = min(CHECKPOINT_SECONDS, old_finish - checkpoint_start)
                if expected <= 0 or not checkpoint_is_complete(path, expected):
                    path.unlink(missing_ok=True)
                    continue
                absolute = checkpoint_start
                if absolute >= cutoff:
                    saved.append((absolute, path))
        temporary = checkpoint_workspace(folder, segment).parent / "rebase-staging"
        shutil.rmtree(temporary, ignore_errors=True)
        temporary.mkdir(parents=True, exist_ok=True)
        staged: list[tuple[int, Path, Path]] = []
        for number, (absolute, path) in enumerate(saved):
            target = temporary / f"checkpoint-{number:06d}.mp4"
            try:
                path.replace(target)
                staged.append((absolute, target, path))
            except OSError as exc:
                for _, staged_path, original_path in staged:
                    original_path.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        staged_path.replace(original_path)
                    except OSError:
                        pass
                shutil.rmtree(temporary, ignore_errors=True)
                return f"Could not safely rebase checkpoint files: {exc}"
        saved = [(absolute, path) for absolute, path, _ in staged]
        for old_index in range(segment, len(old_spans)):
            shutil.rmtree(checkpoint_workspace(folder, old_index), ignore_errors=True)
        for absolute, path in saved:
            if not path.exists():
                continue
            new_index = next((i for i, (start, end) in enumerate(spans)
                              if start <= absolute < end), None)
            if new_index is None:
                path.unlink(missing_ok=True)
                continue
            start, _ = spans[new_index]
            checkpoint = (absolute - start) // CHECKPOINT_SECONDS
            target_dir = checkpoint_workspace(folder, new_index)
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / f"checkpoint-{checkpoint:03d}.mp4"
            if target.exists():
                path.unlink(missing_ok=True)
            else:
                path.replace(target)

        # Remove now-stale episode names beyond the inserted short episode.
        for old_index in range(segment + 1, len(old_spans)):
            for path in segment_files(folder, vod, old_index):
                if path.is_file() and path.name.endswith((".part", ".ytdl")):
                    path.unlink(missing_ok=True)
        vod["segments_done"] = sorted(i for i in done if i < segment)
        vod["segments_uploaded"] = sorted(i for i in uploaded if i < segment)
        set_segment_spans(vod, spans)
        vod["current_segment"] = segment + 1
        shutil.rmtree(temporary, ignore_errors=True)
        return ""

    def run(self):
        exe = mgr.ytdlp_path()
        if not exe.exists():
            self.progress.emit("yt-dlp is not installed. Install it in Settings.")
            self.stopped.emit()
            return
        if not mgr.ffmpeg_available():
            self.progress.emit("Install ffmpeg in Settings to download VOD segments.")
            self.stopped.emit()
            return
        self.output_root.mkdir(parents=True, exist_ok=True)
        if self.finish_only:
            vod_id, segment = self.finish_only
            vod = next((item for item in self.vods
                        if str(item.get("id")) == str(vod_id)), None)
            if not vod:
                self.changed.emit(str(vod_id), "error", "The selected VOD could not be found.")
            else:
                self._current_vod = vod
                self._current_segment = int(segment)
                error = self._finish_saved_episode(vod, int(segment))
                if error:
                    self.changed.emit(str(vod_id), "error", error)
                    self.progress.emit(error)
            self._close_rate_proxy()
            self.stopped.emit()
            return
        for vod in self.vods:
            if self._cancel or self._pause_requested:
                break
            if not vod.get("selected", True):
                continue
            if self.max_bytes and directory_size(self.output_root) >= self.max_bytes:
                for candidate in self.vods:
                    self.changed.emit(candidate["id"], "storage-full", "Storage allowance reached")
                self.progress.emit("Storage allowance reached. Increase it or free space to continue.")
                break
            folder = vod_folder(str(self.output_root), vod)
            folder.mkdir(parents=True, exist_ok=True)
            duration = int(vod.get("duration") or SEGMENT_SECONDS)
            spans = segment_spans(vod)
            count = len(spans)
            has_segment_work = any(
                segment_files(folder, vod, segment)
                or any(path.is_file() and path.stat().st_size
                       for path in checkpoint_workspace(folder, segment).glob("checkpoint-*.mp4"))
                for segment in range(count))
            whole_vod_mode = (duration <= WHOLE_VOD_MAX_SECONDS and not has_segment_work
                              and not vod.get("segment_lengths")
                              and self.window_finish != "finish_segment")
            failed = ""
            window_closed = False
            if whole_vod_mode:
                self.changed.emit(
                    vod["id"], "downloading",
                    "Downloading the complete VOD, then splitting into six-hour episodes")
                failed, window_closed = self._download_whole_vod(
                    exe, vod, folder, duration, count)
            else:
                self.changed.emit(vod["id"], "downloading", "Downloading six-hour segments")
            segment_order = (list(range(count))
                             if not whole_vod_mode else [])
            priority_segment = vod.get("priority_segment")
            if (isinstance(priority_segment, int)
                    and priority_segment in segment_order):
                segment_order.remove(priority_segment)
                segment_order.insert(0, priority_segment)
            for segment in segment_order:
                if not vod.get("selected", True):
                    break
                if self._cancel or not self._wait_for_window():
                    break
                if segment in vod.get("segments_done", []) or segment in vod.get("segments_uploaded", []):
                    continue
                self._apply_staged_speed_limit()
                if self.max_bytes and directory_size(self.output_root) >= self.max_bytes:
                    failed = "Storage allowance reached"
                    break
                start, finish = spans[segment]
                final_output = folder / f"{segment_title_stem(vod, segment)}.mp4"
                workspace = checkpoint_workspace(folder, segment)
                if (final_output.is_file()
                        and segment_file_is_complete(final_output, vod, segment)):
                    if segment not in vod.setdefault("segments_done", []):
                        vod["segments_done"].append(segment)
                    self.segment_done.emit(str(vod["id"]), segment)
                    continue
                if final_output.exists():
                    workspace.mkdir(parents=True, exist_ok=True)
                    invalid_final = workspace / f"invalid-final-{uuid.uuid4().hex[:8]}.mp4"
                    try:
                        final_output.replace(invalid_final)
                        self.progress.emit(
                            f"Preserved an incomplete E{segment + 1} output in "
                            f"{invalid_final.name}; resuming from validated checkpoints.")
                    except OSError as exc:
                        failed = f"Could not preserve the incomplete E{segment + 1} file: {exc}"
                        break
                workspace.mkdir(parents=True, exist_ok=True)
                self._preserve_legacy_partial(folder, vod, segment, workspace)
                checkpoint_count = segment_checkpoint_count(vod, segment)
                chunks = [workspace / f"checkpoint-{index:03d}.mp4"
                          for index in range(checkpoint_count)]
                self.progress.emit(f"{vod['title']} - segment {segment + 1}/{count}")
                self.segment_started.emit(str(vod["id"]), segment, count)
                self._current_vod = vod
                self._current_segment = segment
                window_closed = False
                segment_assembled = False
                self._segment_failed.clear()
                self._segment_active.set()
                jobs = []
                for checkpoint, chunk_path in enumerate(chunks):
                    expected = min(CHECKPOINT_SECONDS,
                                   finish - start - checkpoint * CHECKPOINT_SECONDS)
                    if not checkpoint_is_complete(chunk_path, expected):
                        if chunk_path.exists() and chunk_path.suffix == ".mp4":
                            chunk_path.unlink(missing_ok=True)
                        jobs.append((checkpoint, chunk_path))
                self.progress.emit(
                    f"Downloading up to {CONCURRENT_CHECKPOINTS} checkpoints at once.")
                if jobs:
                    concurrency = min(CONCURRENT_CHECKPOINTS, len(jobs))
                    if self.speed_limit_kbs:
                        concurrency = min(concurrency, max(1, self.speed_limit_kbs))
                    if self.speed_limit_kbs:
                        per_checkpoint_base, extra_kbs = divmod(
                            self.speed_limit_kbs, concurrency)
                    else:
                        per_checkpoint_base, extra_kbs = 0, 0
                    with ThreadPoolExecutor(max_workers=concurrency) as pool:
                        futures = {}
                        for checkpoint, chunk_path in jobs:
                            chunk_start = start + checkpoint * CHECKPOINT_SECONDS
                            chunk_finish = min(finish, chunk_start + CHECKPOINT_SECONDS)
                            # Distribute every configured KB/s across the active
                            # jobs; floor division alone silently lost the remainder.
                            per_checkpoint_limit = (
                                per_checkpoint_base + int(len(futures) < extra_kbs)
                                if self.speed_limit_kbs else 0)
                            future = pool.submit(
                                self._download_checkpoint, exe, vod, segment, checkpoint,
                                chunk_start, chunk_finish, workspace, per_checkpoint_limit)
                            futures[future] = checkpoint
                        for future in as_completed(futures):
                            checkpoint = futures[future]
                            try:
                                code, checkpoint_error, was_window_closed = future.result()
                            except Exception as exc:
                                code, checkpoint_error, was_window_closed = 1, str(exc), False
                            window_closed = (window_closed or was_window_closed
                                             or self._window_closed.is_set())
                            if checkpoint_error == "Storage allowance reached":
                                failed = checkpoint_error
                            elif code and not (self._cancel or self._pause_requested
                                               or window_closed or self._finish_requested.is_set()):
                                failed = checkpoint_error or (
                                    f"yt-dlp stopped at E{segment + 1} checkpoint "
                                    f"{checkpoint + 1} (exit {code})")
                            if failed:
                                self._segment_failed.set()
                                self._stop_processes()
                            if self.max_bytes and directory_size(self.output_root) >= self.max_bytes:
                                self._storage_full.set()
                                failed = "Storage allowance reached"
                                self._segment_failed.set()
                                self._stop_processes()
                            if (self._cancel or self._pause_requested or window_closed
                                    or self._finish_requested.is_set()):
                                self._stop_processes()
                if (self._storage_full.is_set()
                        and not failed):
                    failed = "Storage allowance reached"
                finishing_short = self._finish_requested.is_set()
                assembled_chunks = chunks
                if finishing_short:
                    contiguous = 0
                    for checkpoint, path in enumerate(chunks):
                        expected = min(CHECKPOINT_SECONDS,
                                       finish - start - checkpoint * CHECKPOINT_SECONDS)
                        if not checkpoint_is_complete(path, expected):
                            break
                        contiguous += 1
                    assembled_chunks = chunks[:contiguous]
                    if not assembled_chunks:
                        failed = "No complete 15-minute checkpoint was available to finish this episode."
                    # The flag has already stopped the download workers. Clear it
                    # before starting ffmpeg to join the safe checkpoint prefix.
                    self._finish_requested.clear()
                    # Pause may already have stopped the network workers. Once all
                    # futures return, let FFmpeg assemble only their complete prefix.
                    self._pause_requested = False
                if (not failed and not self._cancel
                        and (finishing_short or not self._pause_requested)
                        and (finishing_short or not window_closed)
                        and all(path.is_file() and path.stat().st_size > 0
                                for path in assembled_chunks)):
                    self._assembling_segment.set()
                    assembled_seconds = sum(min(
                        CHECKPOINT_SECONDS, finish - start - index * CHECKPOINT_SECONDS)
                        for index in range(len(assembled_chunks))) if finishing_short else None
                    assembled, assemble_error, window_closed = self._assemble_segment(
                        vod, segment, assembled_chunks, folder, workspace,
                        assembled_seconds)
                    self._assembling_segment.clear()
                    segment_assembled = assembled
                    if not assembled and assemble_error:
                        failed = assemble_error
                self._segment_active.clear()
                if finishing_short and segment_assembled:
                    cutoff = start + min(finish - start,
                                         len(assembled_chunks) * CHECKPOINT_SECONDS)
                    failed = self._rebase_after_early_finish(
                        vod, folder, spans, segment, cutoff)
                    if not failed:
                        self.segment_rebased.emit(str(vod["id"]), {
                            "segment_lengths": list(vod["segment_lengths"]),
                            "segments_done": list(vod["segments_done"]) + [segment],
                            "segments_uploaded": list(vod.get("segments_uploaded", [])),
                            "current_segment": segment + 1,
                            "cutoff": cutoff,
                        })
                        vod.setdefault("segments_done", []).append(segment)
                        self.segment_done.emit(str(vod["id"]), segment)
                        self.finish_completed = True
                        self._pause_requested = not self._resume_after_finish
                        break
                if self._cancel or self._pause_requested:
                    break
                if window_closed or not schedule_open(self.start_time, self.end_time):
                    break
                if failed == "Storage allowance reached":
                    for candidate in self.vods:
                        self.changed.emit(candidate["id"], "storage-full", "Storage allowance reached")
                    break
                if failed:
                    break
                if not segment_assembled:
                    break
                vod.setdefault("segments_done", []).append(segment)
                self.segment_done.emit(str(vod["id"]), segment)
            if self.finish_completed:
                break
            if self._cancel:
                self.changed.emit(vod["id"], "paused", "Paused; incomplete checkpoint will resume")
                break
            if self._pause_requested:
                self.changed.emit(vod["id"], "paused", "Paused by you; resume to continue")
                break
            if window_closed:
                self.changed.emit(vod["id"], "paused", "Download window closed; checkpoint will resume")
                break
            if failed:
                state = "storage-full" if failed == "Storage allowance reached" else "error"
                self.changed.emit(vod["id"], state, failed)
                break
            elif len(set(vod.get("segments_done", []))) >= len(segment_spans(vod)):
                if all(index in vod.get("segments_uploaded", [])
                       for index in range(len(segment_spans(vod)))):
                    self.changed.emit(vod["id"], "done", "All segments uploaded")
                else:
                    self.changed.emit(vod["id"], "downloaded", "Ready for manual YouTube Studio upload")
            else:
                self.changed.emit(vod["id"], "paused", "Download window closed; checkpoint will resume")
        self._segment_active.clear()
        self._close_rate_proxy()
        self.stopped.emit()
