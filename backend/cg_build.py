"""Build a self-contained, local CG candidate. Never write to an active story snapshot."""
from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import struct
import tempfile

import sqlite_vec

from .cg_labels import digest, read, validate_labels
from .cg_context import caption_groups, playback_contexts
from .data import normalize_text, search_tokens
from .embeddings import embed
from .runtime import consume_embedding_call, db_connect, read_info
from .settings import Settings, atomic_json, embedding_signature

SCHEMA = """
CREATE TABLE info(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE videos(video_id TEXT PRIMARY KEY,filename TEXT NOT NULL,version TEXT NOT NULL,duration_ms INTEGER NOT NULL);
CREATE TABLE frames(id INTEGER PRIMARY KEY,video_id TEXT NOT NULL REFERENCES videos, time_ms INTEGER NOT NULL,
    image_key TEXT NOT NULL UNIQUE,description TEXT NOT NULL,people TEXT NOT NULL,caption TEXT NOT NULL,story_target TEXT);
CREATE TABLE actions(id INTEGER PRIMARY KEY,frame_id INTEGER NOT NULL REFERENCES frames,
    start_ms INTEGER NOT NULL,end_ms INTEGER NOT NULL,description TEXT NOT NULL,people TEXT NOT NULL);
CREATE INDEX frames_video_time ON frames(video_id,time_ms);
CREATE INDEX actions_frame ON actions(frame_id);
CREATE VIRTUAL TABLE frame_fts USING fts5(terms,tokenize='unicode61');
CREATE VIRTUAL TABLE action_fts USING fts5(terms,tokenize='unicode61');
"""


def story(root: Path) -> tuple[str, Path]:
    snapshot = read(root / "current.json")["snapshot"]
    if not re.fullmatch("[a-f0-9]{24}", snapshot):
        raise ValueError("无效剧情快照")
    path = root / "snapshots" / snapshot / "story.db"
    if not path.is_file():
        raise ValueError("快照不存在")
    return snapshot, path


def inventory(path: Path) -> list[dict]:
    items = read(path)
    seen = set()
    for video in items:
        vid, filename = video["video_id"], video["filename"]
        if not re.fullmatch("[a-f0-9]{64}", vid) or vid in seen or not filename or re.search(r"[/\\:]", filename):
            raise ValueError("素材清单含无效编号、文件名或重复内容")
        seen.add(vid)
    if not seen:
        raise ValueError("没有待处理的 CG")
    return items


def _subtitle(text):
    return re.sub(r"[\W_]+", "", normalize_text(text)).lower()


def _name(stem):
    stem = re.sub(r"^\d+-", "", stem)
    stem = re.sub(r"-\d{3,4}p.*$", "", stem, flags=re.I)
    stem = re.sub(r"\(\d+\)$", "", stem)
    return re.sub(r"_[fm]$", "", stem, flags=re.I).lower()


def link(root: Path, work: Path, videos: list[dict], source: Path) -> dict:
    """Find a verified playback context, then optionally align individual subtitle cues."""
    paths = defaultdict(set)
    for item in read(source / "ExcelOutput" / "VideoConfig.json"):
        if item.get("VideoPath"):
            paths[_name(Path(item["VideoPath"]).stem)].add(str(item["VideoID"]))
    snapshot, db = story(root)

    def target(row, location):
        return dict(snapshot=snapshot, mission_name=row["name"], mission_id=row["mission_id"],
                    line_id=row["id"], script=row["script"], location=location)

    with db_connect(db, readonly=True) as con:
        cues = caption_groups(con)
        selected = {v["video_id"]: paths[_name(Path(v["filename"]).stem)] for v in videos}
        wanted = {next(iter(ids)) for ids in selected.values() if len(ids) == 1}
        neighbors = playback_contexts(con, source, wanted - cues.keys())
        results = {}
        for video in videos:
            vid = video["video_id"]
            ids = selected[vid]
            record = {"names": [], "mission": "", "targets": []}
            results[vid] = record
            if len(ids) != 1:
                continue
            video_id = next(iter(ids))
            rows = cues.get(video_id, [])
            if rows:
                first = rows[0][1]
                side, script = "caption_sequence", first["script"]
            elif video_id in neighbors:
                first, side, script = neighbors[video_id]
            else:
                continue
            record.update(context=target(first, "context"), playback_script=script,
                          video_config_id=video_id, source=side)
            record["mission"] = first["name"]
            record["names"] = [r[0] for r in con.execute("""SELECT speaker FROM lines
                WHERE mission_id=? AND speaker!='' GROUP BY speaker
                ORDER BY max(script=?) DESC, count(*) DESC, speaker LIMIT 12""",
                (first["mission_id"], first["script"]))]
            metadata = work / "frames" / vid / "frames.json"
            if not rows or not metadata.exists():
                continue
            meta = read(metadata)
            if meta["video_id"] != vid:
                raise ValueError("关联来源与视频清单不一致")
            captions = meta["captions"]
            if len(captions) != len(rows) or not captions:
                continue
            if any(i != key or not _subtitle(c["text"]) or _subtitle(c["text"]) != _subtitle(row["text"])
                   for i, (c, (key, row)) in enumerate(zip(captions, rows))):
                continue
            # Short isolated interjections cannot establish alignment on their own.
            if len(captions) == 1 and len(_subtitle(captions[0]["text"])) < 6:
                continue
            record["targets"] = [target(r, "caption") for _, r in rows]
            record["cue_hash"] = digest(json.dumps(captions, sort_keys=True).encode())
    path = work / "links.json"
    previous = read(path) if path.exists() else {}
    prior = previous.get("videos", {}) if previous.get("snapshot") == snapshot else {}
    atomic_json(path, {"snapshot": snapshot, "videos": {**prior, **results}})
    return {"ok": True, "snapshot": snapshot, "verified": sum(bool(r["targets"]) for r in results.values()),
            "with_context": sum("context" in r for r in results.values()),
            "unresolved": [v["filename"] for v in videos if "context" not in results[v["video_id"]]],
            "total": len(videos)}


def _text(item):
    names = []
    for person in item["people"]:
        label = person.replace("·", "•").strip()
        if label in ("星", "穹"):
            names.append("开拓者")
        if label == "千冶•刃":
            names.append("刃")
        elif "•" in label and label != "阮•梅":
            names.append(label.split("•")[0])
        names.append(label)
    people = " ".join(dict.fromkeys(names))
    return item["description"].strip(), people


def _visual_aliases(description: str) -> list[str]:
    """Add conservative visual synonyms only to the search documents.

    A generic mechanical device is insufficient evidence of a drone.  Require
    the specific combination of visible features seen in the annotated clip.
    """
    aliases = []
    if ("黑金" in description and "机械" in description
            and re.search(r"悬浮|飞行|飞翔|飞远|疾飞|盘旋|红色.{0,3}(?:光眼|圆形光眼)", description)
            and re.search(r"面板|机械臂|多臂|翼|机械装置", description)):
        aliases.extend(("无人机", "机械飞行器"))
    if re.search(r"(?:紫色|紫白|白紫|紫蓝).{0,8}(?:铠甲生物|装甲生物|铠甲怪物)", description):
        aliases.extend(("怪物", "装甲怪物"))
    if "金属舱门" in description:
        aliases.extend(("金属大门", "舱门"))
    return aliases


def _search_document(description: str, people: str) -> str:
    return " ".join(filter(None, (people, description, " ".join(_visual_aliases(description)))))


def _fill(con, out, work, video, links, snapshot, documents):
    vid = video["video_id"]
    media = work / "frames" / vid
    meta = read(media / "frames.json")
    frames, captions = meta["frames"], meta["captions"]
    labels = read(work / "labels" / vid / "labels.json")
    if not frames or labels["video_id"] != vid or meta["video_id"] != vid or (
            labels["frame_signature"] != digest(json.dumps(frames, sort_keys=True).encode())):
        raise ValueError("帧或标注版本已变更，请重新核验")
    validate_labels(labels, frames)
    con.execute("INSERT INTO videos VALUES(?,?,?,?)", (vid, video["filename"], video["version"], video["duration_ms"]))
    targets = links.get("targets", [])
    context = links.get("context")
    frame_targets = links.get("frame_targets", {})
    if not isinstance(frame_targets, dict):
        raise ValueError("逐帧剧情关联格式无效")
    if context and context.get("snapshot") != snapshot:
        context = None
    if (len(targets) != len(captions) or links.get("cue_hash") != digest(json.dumps(captions, sort_keys=True).encode())
            or any(t["snapshot"] != snapshot for t in targets)):
        targets = []
    ids, times = {}, {}
    for frame, row in zip(frames, labels["frames"]):
        fid, ms = frame["frame_id"], frame["time_ms"]
        if (not re.fullmatch("f[0-9]{4,}", fid) or fid in ids or not 0 <= ms < video["duration_ms"]
                or (times and ms <= next(reversed(times.values())))):
            raise ValueError("帧时间或编号无效")
        times[fid] = ms
        image = media / (fid + ".webp")
        image_key = digest(f"{vid}/{fid}/{ms}".encode())[:32]
        shutil.copyfile(image, out / "images" / (image_key + ".webp"))
        description, people = _text(row)
        matches = [i for i, c in enumerate(captions) if c["start_ms"] <= ms < c["end_ms"]]
        caption = " ".join(captions[i]["text"] for i in matches)
        destination = context
        if targets and len(matches) == 1:
            destination = targets[matches[0]]
        elif targets and context:
            nearest = min(range(len(captions)), key=lambda i: max(
                captions[i]["start_ms"] - ms, ms - captions[i]["end_ms"], 0))
            destination = {**targets[nearest], "location": "context"}
        if destination is None and fid in frame_targets:
            entry = frame_targets[fid]
            proposed = entry.get("target") if isinstance(entry, dict) else None
            if (isinstance(proposed, dict) and proposed.get("snapshot") == snapshot
                    and proposed.get("location") == "context"
                    and entry.get("image_sha256") == digest(image.read_bytes())
                    and all(isinstance(proposed.get(key), str) and proposed[key]
                            for key in ("line_id", "mission_id", "script"))):
                destination = proposed
        target = json.dumps(destination, ensure_ascii=False) if destination else None
        idx = con.execute("INSERT INTO frames VALUES(NULL,?,?,?,?,?,?,?)",
                          (vid, ms, image_key, description, people, caption, target)).lastrowid
        ids[fid] = idx
        text = _search_document(description, people)
        documents["frame"].append((idx, text))
        con.execute("INSERT INTO frame_fts(rowid,terms) VALUES(?,?)", (idx, search_tokens(text + " " + caption)))
    for event in labels["actions"]:
        description, people = _text(event)
        start, end = (times[event["evidence"][k]] for k in (0, -1))
        idx = con.execute("INSERT INTO actions VALUES(NULL,?,?,?,?,?)",
                          (ids[event["anchor"]], start, end, description, people)).lastrowid
        text = _search_document(description, people)
        documents["action"].append((idx, text))
        con.execute("INSERT INTO action_fts(rowid,terms) VALUES(?,?)", (idx, search_tokens(text)))


def encode(root, texts, config, key, *, query=False):
    return embed(texts, config, key, query=query, consume=lambda: consume_embedding_call(
        root / "api-usage.json", config["limits"]["daily_api_calls"]))


def _vectors(con, work, root, story_db, documents):
    meta = read_info(story_db, "embedding", {})
    dimension = int(meta.get("dimension", 0))
    settings = Settings(root)
    config = settings.public()
    if not 0 < dimension <= 32768 or embedding_signature(config, dimension) != meta.get("signature"):
        raise ValueError("CG 建库模型与剧情向量签名不匹配")
    namespace = meta["signature"]
    key = settings.key()
    calls = 0
    batch_size = min(32, max(1, config["embedding"]["batch_size"]))
    workers = min(4, max(1, int(config["embedding"].get("concurrency", 1))))
    cache = sqlite3.connect(work / "text-vectors.sqlite")
    try:
        cache.execute("CREATE TABLE IF NOT EXISTS vectors(hash TEXT PRIMARY KEY,vector BLOB NOT NULL)")
        all_missing = {}
        kind_hashes = {}
        for kind, items in documents.items():
            hashes = [digest((namespace + text).encode()) for _, text in items]
            kind_hashes[kind] = hashes
            for h, (_, text) in zip(hashes, items):
                if h not in all_missing and not cache.execute("SELECT 1 FROM vectors WHERE hash=?", (h,)).fetchone():
                    all_missing[h] = text
        if all_missing:
            if not key:
                raise ValueError("需要维护端语义密钥才能生成未缓存的描述向量")
            missing_pairs = list(all_missing.items())
            chunks = [missing_pairs[offset:offset + batch_size] for offset in range(0, len(missing_pairs), batch_size)]

            def run_chunk(chunk):
                texts = [text for _, text in chunk]
                vectors = encode(root, texts, config, key)
                if len(vectors) != len(chunk) or any(len(v) != dimension for v in vectors):
                    raise ValueError("文档向量维度不一致")
                return [(h, sqlite_vec.serialize_float32(vector)) for (h, _), vector in zip(chunk, vectors)]

            if workers > 1 and len(chunks) > 1:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    for rows in pool.map(run_chunk, chunks):
                        calls += 1
                        cache.executemany("INSERT OR REPLACE INTO vectors VALUES(?,?)", rows)
                        cache.commit()
            else:
                for chunk in chunks:
                    rows = run_chunk(chunk)
                    calls += 1
                    cache.executemany("INSERT OR REPLACE INTO vectors VALUES(?,?)", rows)
                    cache.commit()

        for kind, items in documents.items():
            table = kind + "_vectors"
            con.execute(f"CREATE VIRTUAL TABLE {table} USING vec0(id INTEGER PRIMARY KEY, embedding float[{dimension}] distance_metric=cosine)")
            for (idx, _), h in zip(items, kind_hashes[kind]):
                blob = cache.execute("SELECT vector FROM vectors WHERE hash=?", (h,)).fetchone()[0]
                if len(blob) != dimension * 4:
                    raise ValueError("缓存向量维度错误")
                nums = struct.unpack(f"<{dimension}f", blob)
                if not any(nums) or not all(map(math.isfinite, nums)):
                    raise ValueError("缓存向量无效")
                con.execute(f"INSERT INTO {table} VALUES(?,?)", (idx, blob))
    finally:
        cache.close()
    keep = ("model", "dimension", "signature", "signature_version", "identity", "request_dimensions")
    return {**{k: meta.get(k) for k in keep}, "count": sum(map(len, documents.values()))}, calls


def build(root: Path, work: Path, videos: list[dict], output: Path, *, lexical=False):
    from .cg_release import seal

    if output.exists():
        raise ValueError("请使用全新的 CG 候选目录")
    snapshot, database = story(root)
    links = read(work / "links.json")["videos"] if (work / "links.json").is_file() else {}
    revision = secrets.token_hex(12)
    output.parent.mkdir(parents=True, exist_ok=True)
    documents = {"frame": [], "action": []}
    calls = 0
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        candidate = Path(tmp) / "candidate"
        (candidate / "images").mkdir(parents=True)
        with db_connect(candidate / "cg.db") as con:
            con.executescript(SCHEMA)
            for video in videos:
                _fill(con, candidate, work, video, links.get(video["video_id"], {}), snapshot, documents)
            stats = {"video_count": len(videos), "frame_count": len(documents["frame"]),
                     "action_count": len(documents["action"]),
                     "linked_count": con.execute("SELECT count(*) FROM frames WHERE story_target IS NOT NULL").fetchone()[0]}
            info = {"stats": stats, "snapshot": snapshot, "revision": revision, "schema_version": 1}
            if not lexical:
                info["embedding"], calls = _vectors(con, work, root, database, documents)
            con.executemany("INSERT INTO info VALUES(?,?)", [(k, json.dumps(v)) for k, v in info.items()])
        result = seal(candidate, revision)
        candidate.rename(output)
    return {**result, "stats": stats, "embedding_batches": calls}

