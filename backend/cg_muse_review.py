"""Local hints and review flags for externally annotated CG frames.

The hints are not evidence that a character appears. Review flags never change labels.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3


def _read(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def candidates(work: Path, video: dict, context: dict, extra: list[str]) -> list[str]:
    """Return locally available reference names, ranked by source specificity."""
    catalog_path = work / "refs" / "catalog.json"
    if not catalog_path.is_file():
        return []
    catalog = _read(catalog_path)
    available = {item["name"].replace("·", "•"): item for item in catalog}
    available = {name: item for name, item in available.items() if any(
        (work / "refs" / image.get("file", "")).is_file() and image.get("sha256")
        for image in item.get("images", {}).values())}
    result: list[str] = []

    def add(name):
        name = str(name).replace("·", "•")
        # The base name in early-story context has an available original-form
        # reference. It remains a candidate rather than an identity assertion.
        if name == "三月七" and name not in available:
            name = "三月七•存护"
        if name in available and name not in result and len(result) < 10:
            result.append(name)

    context = context or {}
    for name in [*(extra or []), *(context.get("names") or [])]:
        add(name)

    link_file = work / "links.json"
    link_data = _read(link_file) if link_file.exists() else {}
    link = link_data.get("videos", {}).get(video["video_id"], {})
    for name in link.get("names", []):
        add(name)

    def text_hints(text):
        # Single-character names and generic form prefixes are too ambiguous here.
        for name in available:
            if len(name) >= 2 and "•" not in name and name in text:
                add(name)

    frame_file = work / "frames" / video["video_id"] / "frames.json"
    if frame_file.exists():
        for cue in _read(frame_file).get("captions", []):
            text_hints(cue.get("text", ""))

    # Read nearby dialogue only when the saved playback link identifies a script
    # in the currently selected story snapshot. Nearby context is a hint only.
    root = next((p for p in work.parents if (p / "current.json").is_file()
                 and (p / "snapshots").is_dir()), None)
    script = link.get("playback_script") or ""
    match = re.fullmatch(r"(.*/Act/Act)(\d+)(\.json)", script)
    if root and match and (link.get("context") or {}).get("snapshot") == link_data.get("snapshot"):
        current = _read(root / "current.json").get("snapshot", "")
        if re.fullmatch(r"[a-f0-9]{24}", current) and current == link_data.get("snapshot"):
            db = root / "snapshots" / current / "story.db"
            if db.is_file():
                with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
                    rows = []
                    for delta in range(0, 5):
                        for offset in ((0,) if delta == 0 else (-delta, delta)):
                            number = str(int(match[2]) + offset).zfill(len(match[2]))
                            nearby = match[1] + number + match[3]
                            rows.extend(con.execute("SELECT speaker,text FROM lines WHERE script=? ORDER BY sequence,position LIMIT 150", (nearby,)))
                    for speaker, text in rows:
                        add(speaker)
                        text_hints(text)
    return result


def review(frames: list[dict], batches: list[dict], candidates: list[str]) -> list[dict]:
    """Flag ambiguous cases for visual review, without inferring identities."""
    order = {item["frame_id"]: i for i, item in enumerate(frames)}
    shots = {item["frame_id"]: item.get("shot_id") for item in frames}
    observations = defaultdict(list)
    confirmed = set(candidates)
    actions = []
    for batch in batches:
        for identity in batch.get("identities", []):
            if identity.get("name"):
                confirmed.add(identity["name"])
        for row in batch.get("frames", []):
            if row.get("frame_id") in order:
                observations[row["frame_id"]].append(row)
                confirmed.update(row.get("people", []))
        actions.extend(batch.get("actions", []))
    flags = []
    ambiguous = re.compile(r"(?:身份(?:无法确认|不明|不确定)|不明人物|(?:浅发|白发|银发|灰发|蓝发|红发|粉发|短发|长发|浅色服装|白色服装)[^，。；]{0,12}(?:人物|角色|男子|女子|少年|少女|男人|女人|人))")
    grouped = {}
    def flag_shot(fid, reason, missing):
        key = (shots[fid] or fid, reason)
        if key not in grouped:
            grouped[key] = dict(frame_id=fid, reason=reason, evidence=[], candidates=[])
            flags.append(grouped[key])
        row = grouped[key]
        row["evidence"].append(fid)
        row["candidates"] = sorted(set(row["candidates"]) | set(missing))
    for fid in order:
        rows = observations.get(fid, [])
        if not rows:
            flags.append({"frame_id": fid, "reason": "未收到该帧的标注"})
            continue
        if len({tuple(sorted(set(row.get("people", [])))) for row in rows}) > 1:
            flags.append({"frame_id": fid, "reason": "重叠批次人物名单不一致，需逐图核对"})
        if any(ambiguous.search(row.get("description", "")) for row in rows):
            missing = sorted(confirmed - set().union(*(set(row.get("people", [])) for row in rows)))
            flag_shot(fid, "同镜头有未确认人物，请对照前后帧复核，无法确认则保持空缺", missing)
        if any("开拓者" in row["people"] and not {"星", "穹"}.intersection(row["people"]) for row in rows):
            flag_shot(fid, "开拓者未区分星和穹，请核对形象", ["星", "穹"])
    for (shot, reason), flag in grouped.items():
        flag["shot_frames"] = [fid for fid in order if (shots[fid] or fid) == shot]
    for index, action in enumerate(actions):
        ids = action.get("evidence", [])
        if not ids or any(fid not in order for fid in ids):
            continue
        if (len({shots[fid] for fid in ids}) > 1 and not action.get("people")
                and not re.search("烟花|烟火|列车|舱门|无人机|飞船|飞行器|机械装置|小船", action["description"])):
            flags.append({"frame_id": action.get("anchor", ids[0]), "reason": "跨镜头动作缺少已识别人物，请核对主体和物件是否连续"})
        for prior in actions[:index]:
            other = set(prior.get("evidence", []))
            common = set(ids) & other
            if (len(common) >= 2 and len(common) / min(len(set(ids)), len(other)) >= .5
                    and (action["anchor"] == prior["anchor"] or set(ids) <= other or other <= set(ids))
                    and set(action["people"]) == set(prior["people"])):
                flags.append({"frame_id": action.get("anchor", ids[0]), "reason": "动作证据与另一条大量重叠，请核对是否重复或需要合并"})
                break
    return flags
