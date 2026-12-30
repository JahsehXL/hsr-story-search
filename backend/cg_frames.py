"""Read local cutscene media and prepare timestamped stills for offline indexing."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from fractions import Fraction
from tempfile import TemporaryDirectory
from uuid import uuid4

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".webm", ".mov", ".avi", ".m4v"}
_VERSION = re.compile(r"^(\d+\.\d+)(?:$|[_ -])")
_SCAN_VERSION = 1


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _run(arguments: list[str]) -> subprocess.CompletedProcess:
    result = subprocess.run(arguments, capture_output=True, stdin=subprocess.DEVNULL, timeout=900,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").splitlines()[-4:]
        raise ValueError(f"{arguments[0]} failed: " + "\n".join(detail))
    return result


def _probe(path: Path) -> dict:
    result = _run(["ffprobe", "-v", "error", "-show_entries",
                   "format=format_name,duration,start_time:stream=index,codec_type,codec_name,width,height,start_time,duration:"
                   "stream_disposition=attached_pic,forced,hearing_impaired:stream_tags=language,title",
                   "-of", "json", str(path)])
    metadata = json.loads(result.stdout)
    video = next((stream for stream in metadata.get("streams", [])
                  if stream.get("codec_type") == "video" and not stream.get("disposition", {}).get("attached_pic")), None)
    if video is None:
        raise ValueError("No video stream")
    format_info = metadata.get("format", {})
    start_ms = round(float(format_info.get("start_time") or 0) * 1000)
    duration_ms = round(float(format_info.get("duration") or video.get("duration") or 0) * 1000)
    if "matroska" in format_info.get("format_name", "").split(",") and format_info.get("duration"):
        # Matroska's segment duration includes its leading timestamp offset.
        duration_ms -= max(0, start_ms)
    if duration_ms < 1:
        raise ValueError("Video duration unavailable")
    return {
        "duration_ms": duration_ms,
        "start_ms": start_ms,
        "width": video.get("width"),
        "height": video.get("height"),
        "video_stream": video["index"],
        "subtitle_streams": [stream for stream in metadata.get("streams", []) if stream.get("codec_type") == "subtitle"],
    }


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def scan(source: Path, work: Path) -> list[dict]:
    """Inventory video files, keeping each original source behind a content ID."""
    source = source.resolve(strict=True)
    if not source.is_dir():
        raise ValueError("CG source must be a directory")
    cache_path = work / "scan-cache.json"
    previous = _read_json(cache_path, {})
    if (not isinstance(previous, dict) or previous.get("source") != str(source)
            or previous.get("version") != _SCAN_VERSION):
        previous = {}
    entries = previous.get("entries", {})
    if not isinstance(entries, dict):
        entries = {}
    files = sorted((p for p in source.rglob("*") if p.suffix.lower() in VIDEO_EXTENSIONS
                    and p.is_file() and p.resolve().is_relative_to(source)),
                   key=lambda p: p.relative_to(source).as_posix().casefold())

    def inspect(path: Path) -> tuple[dict, dict]:
        relative_path = path.relative_to(source).as_posix()
        version_match = _VERSION.match(relative_path.split("/", 1)[0])
        original = {"relative_path": relative_path, "filename": path.name,
                    "version": version_match.group(1) if version_match else ""}
        try:
            stat = path.stat()
            identity = [stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]
            cached = entries.get(relative_path, {})
            if cached.get("identity") == identity:
                return original, cached
            return original, {**_probe(path), "video_id": _sha256(path), "identity": identity}
        except (OSError, subprocess.TimeoutExpired, ValueError) as error:
            return original, {"error": str(error)}

    inventory: dict[str, dict] = {}
    errors = []
    updated = {}
    with ThreadPoolExecutor(max_workers=4) as executor:
        for original, file_info in executor.map(inspect, files):
            if "error" in file_info:
                errors.append({**original, **file_info})
                continue
            updated[original["relative_path"]] = file_info
            video_id = file_info["video_id"]
            record = inventory.setdefault(video_id, {**original, **{k: v for k, v in file_info.items()
                                          if k != "identity"}, "size": file_info["identity"][0], "sources": []})
            record["sources"].append(original)
    result = list(inventory.values())
    _write_json(cache_path, {"source": str(source), "version": _SCAN_VERSION, "entries": updated})
    _write_json(work / "scan-errors.json", errors)
    _write_json(work / "scan.json", result)
    return result

_EXTRACTION_VERSION = 1
_SAMPLE_WIDTH = 96
_SAMPLE_HEIGHT = 54
_SAMPLE_BYTES = _SAMPLE_WIDTH * _SAMPLE_HEIGHT
_CUT_SCORE = 0.32
_SAMPLE_PERIOD = 0.22
_SUPPLEMENT_MS = 2000
_SHOWINFO_PATTERN = re.compile(rb"\bn:\s*(\d+)\s+pts:\s*(-?\d+)\s+pts_time:")
_SCENE_SCORE_PATTERN = re.compile(rb"lavfi\.scene_score=([0-9.]+)")
_TIME_BASE_PATTERN = re.compile(rb"config in time_base:\s*(\d+/\d+)")
_FRAME_ID_PATTERN = re.compile(r"f\d{4,}")
_TIMELINE_PTS_PATTERN = re.compile(r"(\d{1,}):(\d{2}):(\d{2})[,.](\d{3})")
_TIMELINE_SRT_PATTERN = re.compile(r"^([\d:,\.]+)\s+-->\s+([\d:,\.]+)")
_SUBTITLE_TAG = re.compile(r"</?\s*(?:font|b|i|u|s|span)\b[^>]*>|\{\\[^}]*\}", re.IGNORECASE)
_SIMPLIFIED_MARKERS = set("这们个说谁让对为从与会见长时风东万门开声画发后")
_TRADITIONAL_MARKERS = set("這們個說誰讓對為從與會見長時風東萬門開聲畫發後")
_TEXT_SUBTITLES = {"subrip", "ass", "ssa", "mov_text", "webvtt", "text", "srt"}


@dataclass(frozen=True)
class _Candidate:
    pts: int
    time_ms: int
    score: float
    mean: float
    spread: int
    fingerprint: int

    @property
    def flat(self) -> bool:
        return self.spread <= 5 and (self.mean <= 23 or self.mean >= 235)


def _frame_fingerprint(data: bytes) -> tuple[float, int, int]:
    # Average each cell of an 8-by-9 grid. Use its horizontal contrast as a
    # 64-bit fingerprint. Cell averages resist changes in small noisy details.
    grid = []
    for top in range(0, 48, 6):
        row = []
        for left in range(0, 90, 10):
            cell = sum(sum(data[y * _SAMPLE_WIDTH + left:y * _SAMPLE_WIDTH + left + 10])
                       for y in range(top, top + 6))
            row.append(cell)
        grid.append(row)
    fingerprint = 0
    for row in grid:
        for left, right in zip(row, row[1:]):
            fingerprint = (fingerprint << 1) | (left > right)
    # Percentile-like spread from coarse cell averages avoids hot pixels.
    averages = sorted(cell // 60 for row in grid for cell in row)
    return sum(data) / len(data), averages[-4] - averages[3], fingerprint


def _video_input(path: Path) -> list[str]:
    return ["ffmpeg", "-hide_banner", "-nostdin", "-copyts", "-start_at_zero",
            "-threads", "3", "-i", str(path)]


def _analysis_samples(path: Path, stream: int) -> list[_Candidate]:
    filters = (f"scale={_SAMPLE_WIDTH}:{_SAMPLE_HEIGHT}:flags=area,format=gray,"
               f"select='isnan(prev_selected_t)+gte(scene,{_CUT_SCORE})+gte(t-prev_selected_t,{_SAMPLE_PERIOD})',"
               "metadata=mode=print:key=lavfi.scene_score,showinfo")
    probe = _run([*_video_input(path), "-map", f"0:{stream}", "-an", "-sn", "-filter_threads", "2",
                  "-vf", filters, "-fps_mode", "passthrough", "-threads", "1", "-f", "rawvideo", "-"])
    clock = _TIME_BASE_PATTERN.search(probe.stderr)
    positions = _SHOWINFO_PATTERN.findall(probe.stderr)
    scores = _SCENE_SCORE_PATTERN.findall(probe.stderr)
    if not clock or not positions or len(positions) != len(scores) or len(probe.stdout) != len(positions) * _SAMPLE_BYTES:
        raise ValueError("Could not align analysis samples with decoded frame timestamps")
    time_base = Fraction(clock[1].decode("ascii"))
    result = []
    for i, ((_, raw_pts), raw_score) in enumerate(zip(positions, scores)):
        pts = int(raw_pts)
        time_ms = round(1000 * pts * time_base)
        if time_ms < 0 or (result and time_ms <= result[-1].time_ms):
            continue
        start = i * _SAMPLE_BYTES
        mean, spread, fingerprint = _frame_fingerprint(probe.stdout[start:start + _SAMPLE_BYTES])
        result.append(_Candidate(pts, time_ms, float(raw_score), mean, spread, fingerprint))
    return result


def _similar(first: _Candidate, second: _Candidate) -> bool:
    return ((first.fingerprint ^ second.fingerprint).bit_count() <= 5
            and abs(first.mean - second.mean) < 9 and abs(first.spread - second.spread) < 20)


def _select_frames(samples: list[_Candidate]) -> list[tuple[int, _Candidate]]:
    shots: list[list[_Candidate]] = []
    for sample in samples:
        if not shots or sample.score >= _CUT_SCORE:
            shots.append([])
        shots[-1].append(sample)
    result = []
    for shot_id, shot in enumerate(shots, 1):
        visible = [candidate for candidate in shot if not candidate.flat]
        if not visible:
            # Keep a representative of a long dark scene even if all sampled
            # frames appear flat, but avoid indexing flashes between shots.
            if len(shot) > 1:
                result.append((shot_id, max(shot, key=lambda item: item.spread)))
            continue
        selected = [visible[0]]
        for candidate in visible[1:]:
            elapsed = candidate.time_ms - selected[-1].time_ms
            changed = not _similar(candidate, selected[-1])
            if changed and (elapsed >= _SUPPLEMENT_MS or
                            (elapsed >= 550 and (candidate.fingerprint ^ selected[-1].fingerprint).bit_count() >= 16)):
                selected.append(candidate)
        if len(visible) > 1 and not _similar(visible[-1], selected[-1]):
            selected.append(visible[-1])
        result.extend((shot_id, candidate) for candidate in selected)
    return result


def _render_images(path: Path, stream: int, chosen: list[tuple[int, _Candidate]], output: Path) -> None:
    """Extract the exact frames selected in the analysis pass, without seeking."""
    selector = "+".join(f"eq(pts,{candidate.pts})" for _, candidate in chosen)
    graph = (f"[0:{stream}]select='{selector}',showinfo,"
             "scale=960:960:force_original_aspect_ratio=decrease:force_divisible_by=2,split[detail][small];"
             "[small]scale=480:480:force_original_aspect_ratio=decrease:force_divisible_by=2[thumb]")
    script = output / "extract.ffgraph"
    script.write_text(graph, encoding="ascii")
    result = _run([*_video_input(path), "-filter_complex_threads", "2", "-filter_complex_script", str(script),
                   "-map", "[detail]", "-c:v", "mjpeg", "-q:v", "3", "-threads", "2", "-fps_mode", "passthrough",
                   "-start_number", "1", str(output / "f%04d.jpg"),
                   "-map", "[thumb]", "-c:v", "libwebp", "-quality", "78", "-threads", "2", "-fps_mode", "passthrough",
                   "-start_number", "1", str(output / "f%04d.webp")])
    expected_pts = [candidate.pts for _, candidate in chosen]
    actual_pts = [int(pts) for _, pts in _SHOWINFO_PATTERN.findall(result.stderr)]
    if actual_pts != expected_pts:
        raise ValueError("Extracted images do not match the selected frame timestamps")
    if len(list(output.glob("f*.jpg"))) != len(chosen) or len(list(output.glob("f*.webp"))) != len(chosen):
        raise ValueError("One or more selected CG images could not be encoded")


def _subtitles_priority(stream: dict) -> int:
    if stream.get("codec_name") not in _TEXT_SUBTITLES:
        return 0
    tags = stream.get("tags", {})
    language = tags.get("language", "").casefold().replace("_", "-")
    title = tags.get("title", "").casefold()
    if (language in {"zh-hant", "zh-tw", "zh-hk", "zht", "yue"} or any(
            marker in title for marker in ("繁體", "繁体", "繁中", "traditional", "chinese traditional", "cht"))):
        return 0
    if (language in {"zh-hans", "zh-cn", "zh-sg", "chs"} or any(
            marker in title for marker in ("简体", "簡體", "简中", "简体中文", "simplified", "chs"))):
        return 3
    if language in {"chi", "zho", "zh", "cmn"} or "chinese" in title or "中文" in title:
        return 2
    if not language or language == "und":
        return 1
    return 0


def _srt_time(raw: str) -> int:
    match = _TIMELINE_PTS_PATTERN.fullmatch(raw)
    if not match:
        raise ValueError(f"Invalid subtitle timestamp: {raw}")
    hours, minutes, seconds, milliseconds = map(int, match.groups())
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + milliseconds


def _parse_subrip(text: str, duration_ms: int) -> list[dict]:
    result = []
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n").lstrip("\ufeff").strip()):
        lines = block.splitlines()
        for position, line in enumerate(lines[:2]):
            timeline = _TIMELINE_SRT_PATTERN.match(line.strip())
            if timeline:
                start, end = map(_srt_time, timeline.groups())
                cue = _SUBTITLE_TAG.sub("", "\n".join(lines[position + 1:])).strip()
                if cue and 0 <= start < duration_ms and end > start:
                    result.append({"start_ms": start, "end_ms": min(end, duration_ms), "text": cue})
                break
    return result


def _captions(path: Path, video: dict) -> tuple[list[dict], str]:
    streams = sorted(video.get("subtitle_streams", []), key=lambda stream: (
        -_subtitles_priority(stream), bool(stream.get("disposition", {}).get("forced")),
        bool(stream.get("disposition", {}).get("hearing_impaired")), stream["index"]))
    fallback = []
    for stream in streams:
        priority = _subtitles_priority(stream)
        if not priority:
            break
        try:
            data = _run([*_video_input(path), "-v", "error", "-map", f"0:{stream['index']}", "-f", "srt", "-"]).stdout
            captions = _parse_subrip(data.decode("utf-8-sig"), video["duration_ms"])
        except (ValueError, OSError, subprocess.TimeoutExpired):
            continue
        if not captions:
            continue
        if priority == 3:
            return captions, "explicit"
        text = "".join(cue["text"] for cue in captions)
        simplified = sum(character in _SIMPLIFIED_MARKERS for character in text)
        traditional = sum(character in _TRADITIONAL_MARKERS for character in text)
        if simplified > traditional:
            return captions, "inferred"
        if priority == 2 and traditional == 0 and not fallback:
            fallback = captions
    # A Chinese track with shared glyphs can contain no script-specific characters.
    return (fallback, "generic_chinese") if fallback else ([], "unavailable")


def _cached_extraction(output: Path, video_id: str) -> dict | None:
    previous = _read_json(output / "frames.json", None)
    if not isinstance(previous, dict) or previous.get("video_id") != video_id:
        return None
    if previous.get("extraction_version") != _EXTRACTION_VERSION or not previous.get("frames"):
        return None
    for frame in previous["frames"]:
        frame_id = frame.get("frame_id", "")
        if not _FRAME_ID_PATTERN.fullmatch(frame_id):
            return None
        if not all((output / (frame_id + suffix)).is_file() and (output / (frame_id + suffix)).stat().st_size
                   for suffix in (".jpg", ".webp")):
            return None
    return previous


def extract(source: Path, work: Path, video: dict) -> dict:
    """Select scene-aware frames and save JPEGs, thumbnails and subtitle cues."""
    video_id = video["video_id"]
    if not re.fullmatch(r"[0-9a-f]{64}", video_id):
        raise ValueError("Invalid CG content identifier")
    source = source.resolve(strict=True)
    path = (source / video["relative_path"]).resolve(strict=True)
    if not path.is_file() or not path.is_relative_to(source):
        raise ValueError("CG video path must be a file inside the source directory")
    output = work / "frames" / video_id
    # Compare the source with the scan before reusing output for the content ID.
    stat = path.stat()
    cache = _read_json(work / "scan-cache.json", {})
    entries = cache.get("entries", {}) if isinstance(cache, dict) and cache.get("source") == str(source) else {}
    entry = entries.get(video["relative_path"], {}) if isinstance(entries, dict) else {}
    identity = [stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]
    if (entry.get("identity") != identity or entry.get("video_id") != video_id) and _sha256(path) != video_id:
        raise ValueError("CG source content has changed. Run the scan again.")
    previous = _cached_extraction(output, video_id)
    if previous is not None:
        return previous
    candidates = [frame for frame in _analysis_samples(path, int(video["video_stream"]))
                  if frame.time_ms < video["duration_ms"]]
    if not candidates:
        raise ValueError("No timestamped CG frames found within video duration")
    chosen = _select_frames(candidates) or [(1, candidates[0])]
    frame_rows = [{"frame_id": f"f{index:04d}", "shot_id": f"s{shot_id:04d}",
                   "time_ms": candidate.time_ms}
                  for index, (shot_id, candidate) in enumerate(chosen, 1)]
    captions, caption_status = _captions(path, video)
    result = {"video_id": video_id, "extraction_version": _EXTRACTION_VERSION,
              "frames": frame_rows, "captions": captions, "caption_status": caption_status}
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output) as staging:
        temporary = Path(staging)
        _render_images(path, int(video["video_stream"]), chosen, temporary)
        for frame in frame_rows:
            for suffix in (".jpg", ".webp"):
                filename = frame["frame_id"] + suffix
                (temporary / filename).replace(output / filename)
        _write_json(output / "frames.json", result)
    return result

def audit_frames(work: Path, videos: list[dict]) -> dict:
    """Check offline artifacts before committing time or subscription quota to annotation."""
    errors = []
    frames = cues = with_subs = size = 0
    for video in videos:
        folder = work / "frames" / video["video_id"]
        try:
            meta = _cached_extraction(folder, video["video_id"])
            if not meta:
                raise ValueError("抽帧缓存缺失或已过期")
            previous = -1
            for number, frame in enumerate(meta["frames"], 1):
                ms, fid = frame["time_ms"], frame["frame_id"]
                if (type(ms) is not int or not previous < ms < video["duration_ms"]
                        or fid != f"f{number:04d}" or not re.fullmatch(r"s\d{4,}", frame["shot_id"])):
                    raise ValueError(f"{fid} 编号或时间无效")
                previous = ms
                with (folder / (fid + ".jpg")).open("rb") as image:
                    if image.read(2) != b"\xff\xd8":
                        raise ValueError(f"{fid} JPEG 文件头无效")
                    image.seek(-2, 2)
                    if image.read(2) != b"\xff\xd9":
                        raise ValueError(f"{fid} JPEG 文件不完整")
                    size += image.tell()
                with (folder / (fid + ".webp")).open("rb") as image:
                    header = image.read(12)
                    length = image.seek(0, 2)
                    if (header[:4] != b"RIFF" or header[8:12] != b"WEBP"
                            or int.from_bytes(header[4:8], "little") + 8 != length):
                        raise ValueError(f"{fid} WebP 文件不完整")
                    size += length
            if any(not (0 <= c["start_ms"] < c["end_ms"] <= video["duration_ms"] and c["text"].strip())
                   for c in meta["captions"]):
                raise ValueError("字幕时间或内容无效")
            frames += len(meta["frames"])
            cues += len(meta["captions"])
            with_subs += bool(meta["captions"])
        except (ValueError, KeyError, TypeError, OSError) as error:
            errors.append({"filename": video["filename"], "error": str(error)})
    return {"ok": not errors, "checked": len(videos), "verified": len(videos) - len(errors),
            "frame_pairs": frames, "image_bytes": size, "with_captions": with_subs,
            "captions": cues, "errors": errors}
