"""Resolve a video playback event to an existing line in the same mission."""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import re

from .mission_order import _MissionOrderBuilder, _SourceReader


def _video_ids(node):
    if isinstance(node, list):
        for child in node:
            yield from _video_ids(child)
    elif isinstance(node, dict):
        if node.get("$type") == "RPG.GameCore.PlayVideo":
            value = node.get("VideoID")
            if isinstance(value, dict):
                value = value.get("Value")
            if str(value).isdigit():
                yield str(value)
        for child in node.values():
            yield from _video_ids(child)


def _neighbor(events, index, lines):
    """Look in the same ordinary/optional event stream, never across another CG."""
    paths, sentences = defaultdict(list), defaultdict(list)
    for line in lines:
        paths[line["script"]].append(line)
        base = line["script"].split("::", 1)[0]
        if base != line["script"]:
            paths[base].append(line)
        sentences[line["sentence_id"]].append(line)
    for step in (-1, 1):
        # Prefer the last line of setup. The following dialogue can be used for a cold open.
        for distance in range(1, 9):
            pos = index + step * distance
            if not 0 <= pos < len(events):
                break
            kind, value = events[pos]
            if kind == "video":
                break
            if kind == "sid":
                rows = sentences[value]
                if len(rows) == 1:
                    return rows[0], "before" if step < 0 else "after"
            elif kind == "perf_path" and paths[value]:
                return paths[value][-1 if step < 0 else 0], "before" if step < 0 else "after"
    return None


def playback_contexts(con, source: Path, wanted: set[str]):
    """Follow the same performance and sub-mission graph used by the story reader."""
    if not wanted or not (source / "ExcelOutput/PerformanceVideo.json").is_file():
        return {}
    story_missions = {row[0] for row in con.execute("SELECT id FROM missions")}
    candidates = defaultdict(dict)
    with _SourceReader(source) as reader:
        graph = _MissionOrderBuilder(reader)
        videos = {}
        for (kind, _), path in graph.perf_map.items():
            if kind != "PlayVideo" or not path:
                continue
            ids = set(_video_ids(reader.read_json(path)))
            videos[path] = next(iter(ids)) if len(ids) == 1 else None
        requested = {path for path, vid in videos.items() if vid in wanted}
        if not requested:
            return {}
        # A script's parent directory may be a different mission from its actual caller.
        # Exclude other story missions during raid recursion so each mission owns its own videos.
        for mission in sorted(graph.mission_infos):
            for group in graph._collect_mission_events(mission, story_missions - {mission}):
                if not any(k == "perf_path" and v in requested for k, v in group):
                    continue
                events = [("video", v) if k == "perf_path" and v in videos else (k, v)
                          for k, v in group if k in ("perf_path", "sid")]
                lines = list(con.execute("""SELECT l.id,l.mission_id,l.script,l.sentence_id,m.name
                    FROM lines l JOIN missions m ON m.id=l.mission_id
                    WHERE l.mission_id=? AND l.kind='dialogue' AND l.script!='unlinked'
                    ORDER BY l.script,l.sequence,l.position,l.id""", (mission,)))
                for index, (kind, path) in enumerate(events):
                    if kind != "video" or path not in requested:
                        continue
                    vid = videos[path]
                    neighbor = _neighbor(events, index, lines)
                    if neighbor:
                        line, side = neighbor
                        candidates[vid][mission, path, line["id"]] = (line, side, path)
                    else:
                        candidates[vid][mission, path, None] = None
    return {vid: next(iter(rows.values())) for vid, rows in candidates.items()
            if len(rows) == 1 and None not in rows.values()}


def caption_groups(con):
    groups = defaultdict(lambda: defaultdict(list))
    for row in con.execute("""SELECT l.id,l.mission_id,l.script,l.sequence,l.sentence_id,l.text,m.name
            FROM lines l JOIN missions m ON l.mission_id=m.id
            WHERE l.kind='caption' AND l.mission_id!='unlinked' AND l.script!='unlinked'"""):
        match = re.fullmatch(r"caption:(\d+):(\d+)", row["sentence_id"])
        if match:
            key = (row["mission_id"], row["script"], row["sequence"])
            groups[match[1]][key].append((int(match[2]), row))
    ranked = set()
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='script_order'").fetchone():
        ranked = {tuple(row) for row in con.execute(
            "SELECT mission_id,script FROM script_order WHERE source='mission_graph'")}
    result = {}
    for vid, choices in groups.items():
        # A replay may have a duplicate subtitle track but no actual mission trigger.
        if len(choices) > 1:
            choices = {key: rows for key, rows in choices.items() if key[:2] in ranked}
        if len(choices) == 1:
            rows = sorted(next(iter(choices.values())), key=lambda pair: pair[0])
            if len({n for n, _ in rows}) == len(rows):
                result[vid] = rows
    return result

