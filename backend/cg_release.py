"""Validate and install standalone CG releases without modifying story snapshots."""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import sqlite3
import stat
import struct
import tempfile
import zipfile
from pathlib import Path

from .cg_search import IMAGE_PATTERN, REVISION_PATTERN
from .runtime import checksum, db_connect, read_info
from .settings import embedding_signature, public_embedding_parameters

_SCHEMA_VERSION = 1
_MAX_MANIFEST_BYTES = 16 * 1024**2
_MAX_ARCHIVE_BYTES = 8 * 1024**3
_MAX_FILES = 60_000
_FILE_LIMITS = {"cg.db": 4 * 1024**3, "image": 12 * 1024**2}
_IMAGE_NAME = re.compile(rf"images/({IMAGE_PATTERN})\.webp")
_TABLE_COLUMNS = {
    "info": {"key", "value"},
    "videos": {"video_id", "filename", "version", "duration_ms"},
    "frames": {"id", "video_id", "time_ms", "image_key", "description", "people", "caption", "story_target"},
    "actions": {"id", "frame_id", "start_ms", "end_ms", "description", "people"},
    "frame_fts": {"terms"},
    "action_fts": {"terms"},
}


def _revision(identifier: str, *, allow_empty: bool = False) -> str:
    if allow_empty and identifier == "":
        return identifier
    if not isinstance(identifier, str) or not re.fullmatch(REVISION_PATTERN, identifier):
        raise ValueError("CG 版本标识无效")
    return identifier


def _read_small_json(path: Path) -> dict:
    if path.is_symlink() or path.stat().st_size > _MAX_MANIFEST_BYTES:
        raise ValueError("CG 清单文件无效")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("CG 清单格式无效")
    return value


def _file_limit(name: str) -> int:
    if name == "cg.db":
        return _FILE_LIMITS["cg.db"]
    if _IMAGE_NAME.fullmatch(name):
        return _FILE_LIMITS["image"]
    raise ValueError("CG 包含未允许的文件")


def _manifest(value: dict) -> dict[str, dict]:
    if not isinstance(value, dict) or set(value) != {"schema_version", "revision", "files"}:
        raise ValueError("CG 清单格式无效")
    if type(value["schema_version"]) is not int or value["schema_version"] != _SCHEMA_VERSION:
        raise ValueError("CG 清单版本不受支持")
    _revision(value["revision"])
    files = value["files"]
    if not isinstance(files, dict) or len(files) > _MAX_FILES or "cg.db" not in files:
        raise ValueError("CG 清单缺少数据库或超过文件数量上限")
    for name, item in files.items():
        limit = _file_limit(name)
        if (
            not isinstance(item, dict) or set(item) != {"sha256", "size"}
            or type(item["size"]) is not int or not 0 < item["size"] <= limit
            or not isinstance(item["sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", item["sha256"])
        ):
            raise ValueError("CG 清单中的大小或哈希无效")
    if sum(item["size"] for item in files.values()) > _MAX_ARCHIVE_BYTES:
        raise ValueError("CG 包解压后超过 8 GiB")
    return files


def _payload(directory: Path) -> dict[str, Path]:
    if not directory.is_dir() or directory.is_symlink():
        raise ValueError("CG 候选目录无效")
    files = {}
    for entry in directory.iterdir():
        if entry.name == "images":
            if not entry.is_dir() or entry.resolve() != entry:
                raise ValueError("CG 截图目录无效")
            for image in entry.iterdir():
                name = "images/" + image.name
                _file_limit(name)
                if not image.is_file() or image.resolve() != image:
                    raise ValueError("CG 截图文件无效")
                files[name] = image
        elif entry.name in {"cg.db", "manifest.json"}:
            if not entry.is_file() or entry.resolve() != entry:
                raise ValueError("CG 数据文件无效")
            if entry.name == "cg.db":
                files[entry.name] = entry
        else:
            raise ValueError("CG 候选目录包含未允许的文件")
    if "cg.db" not in files or len(files) > _MAX_FILES:
        raise ValueError("CG 候选缺少数据库或超过文件数量上限")
    return files


def _webp_header(path: Path, size: int) -> bool:
    with path.open("rb") as stream:
        header = stream.read(20)
    return (
        len(header) == 20 and header[:4] == b"RIFF" and header[8:12] == b"WEBP"
        and header[12:16] in {b"VP8 ", b"VP8L", b"VP8X"}
        and int.from_bytes(header[4:8], "little") == size - 8
        and 0 < int.from_bytes(header[16:20], "little") <= size - 20
    )


def _check_vectors(conn: sqlite3.Connection, tables: dict, embedding: dict, stats: dict) -> None:
    dimension = embedding.get("dimension")
    signature = embedding.get("signature")
    identity = embedding.get("identity")
    requested = embedding.get("request_dimensions", dimension)
    if (
        type(dimension) is not int or not 1 <= dimension <= 32768
        or type(requested) is not int or requested not in {0, dimension}
        or not isinstance(signature, str) or not re.fullmatch(r"[a-f0-9]{64}", signature)
        or not isinstance(identity, dict) or embedding != public_embedding_parameters(embedding)
        or identity.get("model") != embedding.get("model") or embedding_signature(identity, dimension) != signature
    ):
        raise ValueError("CG 向量配置与签名不一致")
    unpack = struct.Struct(f"<{dimension}f").unpack
    for kind in ("frame", "action"):
        name = kind + "_vectors"
        count = stats[kind + "_count"]
        if not count and name not in tables:
            continue
        sql = tables.get(name) or ""
        if not re.search(r"\busing\s+vec0\b", sql, re.IGNORECASE) or not re.search(
            rf"embedding\s+float\[\s*{dimension}\s*\]\s+distance_metric\s*=\s*cosine\b", sql, re.IGNORECASE
        ):
            raise ValueError("CG 向量表维度或距离度量不一致")
        rows = conn.execute(
            f"SELECT d.id AS source_id FROM {name} v LEFT JOIN {kind}s d ON d.id=v.id"
        )
        found = 0
        for row in rows:
            if row["source_id"] is None:
                raise ValueError("CG 向量引用了缺失记录")
            found += 1
        if found != count:
            raise ValueError("CG 向量数量与构建清单不一致")
        for (blob,) in conn.execute(f"SELECT embedding FROM {name}"):
            vector = unpack(blob)
            if not any(vector) or not all(map(math.isfinite, vector)):
                raise ValueError("CG 向量含零向量或非有限数值")


def _audit_database(database: Path, expected_images: set[str], revision: str) -> dict:
    with db_connect(database, readonly=True) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("CG 数据库完整性校验失败")
        tables = dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE type='table'"))
        for table, columns in _TABLE_COLUMNS.items():
            if table not in tables or not columns.issubset({row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}):
                raise ValueError(f"CG 数据库缺少必要字段或表 {table}")
        metadata = {key: json.loads(value) for key, value in conn.execute("SELECT key,value FROM info")}
        if not set(metadata) <= {"stats", "embedding", "snapshot", "schema_version", "revision"}:
            raise ValueError("CG 数据库包含未识别的公开元数据")
        if metadata.get("schema_version", _SCHEMA_VERSION) != _SCHEMA_VERSION:
            raise ValueError("CG 数据库版本无效")
        if metadata.get("revision", revision) != revision:
            raise ValueError("CG 数据库版本与清单不一致")
        stats = metadata.get("stats")
        if not isinstance(stats, dict) or not set(stats) <= {"video_count", "frame_count", "action_count", "linked_count"}:
            raise ValueError("CG 数据计数无效")
        snapshot = metadata.get("snapshot", "")
        _revision(snapshot, allow_empty=True)
        for kind in ("video", "frame", "action"):
            total = stats.get(kind + "_count")
            table = kind + "s"
            if type(total) is not int or total != conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]:
                raise ValueError("CG 数据计数与数据库不一致")
            if kind == "video":
                continue
            fts = kind + "_fts"
            if not re.search(r"\busing\s+fts5\b", tables[fts], re.IGNORECASE):
                raise ValueError("CG 关键词表不受支持")
            fts_count, matches = conn.execute(
                f"SELECT COUNT(*), COUNT(d.id) FROM {fts} f LEFT JOIN {table} d ON d.id=f.rowid"
            ).fetchone()
            if fts_count != total or matches != total:
                raise ValueError("CG 关键词索引缺少记录")
        if not stats["frame_count"] or not stats["video_count"]:
            raise ValueError("CG 包没有可搜索的画面")
        for identifier, filename, duration in conn.execute("SELECT video_id,filename,duration_ms FROM videos"):
            if not isinstance(identifier, str) or not re.fullmatch(r"[a-f0-9]{64}", identifier):
                raise ValueError("CG 视频编号无效")
            if not isinstance(filename, str) or not filename or re.search(r"[/\\:\x00-\x1f]", filename) or filename in {".", ".."}:
                raise ValueError("CG 包含不受支持的原文件名")
            if type(duration) is not int or duration < 1:
                raise ValueError("CG 视频时长无效")
        used_images = set()
        link_count = 0
        for row in conn.execute(
            "SELECT f.time_ms,f.image_key,f.description,f.story_target,v.duration_ms "
            "FROM frames f LEFT JOIN videos v ON v.video_id=f.video_id"
        ):
            time_ms, key, description, link, duration = row
            if duration is None or type(time_ms) is not int or not 0 <= time_ms <= duration:
                raise ValueError("CG 截图时间点超出原片")
            if not isinstance(key, str) or key not in expected_images:
                raise ValueError("CG 截图缺失或编号不一致")
            if not isinstance(description, str) or not description.strip():
                raise ValueError("CG 画面缺少中文描述")
            used_images.add(key)
            if link is not None:
                link_count += 1
                target = json.loads(link)
                if (not isinstance(target, dict) or not snapshot or target.get("snapshot") != snapshot
                        or not set(target) <= {"snapshot", "line_id", "mission_id", "script", "mission_name", "location"}
                        or target.get("location", "caption") not in ("caption", "context")
                        or any(not isinstance(target.get(field), str) or not target[field]
                               for field in ("mission_id", "line_id", "script"))):
                    raise ValueError("CG 剧情定位参数不完整")
        if used_images != expected_images:
            raise ValueError("CG 包包含未被引用的截图")
        if type(stats.get("linked_count", link_count)) is not int or stats.get("linked_count", link_count) != link_count:
            raise ValueError("CG 剧情链接数量与清单不一致")
        for start, end, time_ms, duration, description in conn.execute(
            "SELECT a.start_ms,a.end_ms,f.time_ms,v.duration_ms,a.description FROM actions a "
            "LEFT JOIN frames f ON f.id=a.frame_id LEFT JOIN videos v ON v.video_id=f.video_id"
        ):
            if (duration is None or type(start) is not int or type(end) is not int
                    or not 0 <= start <= time_ms <= end <= duration):
                raise ValueError("CG 动作范围和代表截图不一致")
            if not isinstance(description, str) or not description.strip():
                raise ValueError("CG 动作缺少中文描述")
        embedding = metadata.get("embedding", {})
        if not isinstance(embedding, dict):
            raise ValueError("CG 向量配置无效")
        if embedding:
            _check_vectors(conn, tables, embedding, stats)
        elif any(name in tables for name in ("frame_vectors", "action_vectors")):
            raise ValueError("CG 向量缺少模型配置")
    return {**stats, "snapshot": snapshot, "semantic_ready": bool(embedding)}


def audit(directory: Path) -> dict:
    directory = Path(directory).absolute()
    try:
        manifest = _read_small_json(directory / "manifest.json")
        files = _manifest(manifest)
        actual = _payload(directory)
        if set(files) != set(actual):
            raise ValueError("CG 候选文件与清单不一致")
        images = set()
        for name, item in files.items():
            path = actual[name]
            if path.stat().st_size != item["size"] or checksum(path) != item["sha256"]:
                raise ValueError(f"CG 候选文件的校验值不匹配 {name}")
            image = _IMAGE_NAME.fullmatch(name)
            if image:
                if not _webp_header(path, item["size"]):
                    raise ValueError(f"CG 截图格式无效 {name}")
                images.add(image.group(1))
        data = _audit_database(actual["cg.db"], images, manifest["revision"])
        return {"ok": True, "revision": manifest["revision"], "size": sum(x["size"] for x in files.values()), **data}
    except (OSError, sqlite3.DatabaseError, KeyError, TypeError, struct.error) as exc:
        raise ValueError("无法读取或校验 CG 候选目录") from exc


def seal(directory: Path, revision: str) -> dict:
    directory = Path(directory).absolute()
    _revision(revision)
    path = directory / "manifest.json"
    if path.exists():
        report = audit(directory)
        if report["revision"] != revision:
            raise ValueError("CG 候选已使用其他版本号封存")
        return report
    files = {}
    for name, source in _payload(directory).items():
        size = source.stat().st_size
        if not 0 < size <= _file_limit(name):
            raise ValueError(f"CG 文件大小超过限制 {name}")
        files[name] = {"sha256": checksum(source), "size": size}
    manifest = {"schema_version": _SCHEMA_VERSION, "revision": revision, "files": files}
    _manifest(manifest)
    _audit_database(directory / "cg.db", {m.group(1) for name in files if (m := _IMAGE_NAME.fullmatch(name))}, revision)
    with path.open("x", encoding="utf-8") as stream:
        json.dump(manifest, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    try:
        return audit(directory)
    except Exception:
        path.unlink()
        raise


def package(directory: Path, output: Path) -> dict:
    directory, output = Path(directory).absolute(), Path(output).absolute()
    if output.is_relative_to(directory):
        raise ValueError("请在候选目录外保存 CG ZIP")
    report = audit(directory)
    manifest = _read_small_json(directory / "manifest.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("xb") as stream:
        try:
            with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as bundle:
                bundle.write(directory / "manifest.json", "manifest.json")
                for name in sorted(manifest["files"]):
                    mode = zipfile.ZIP_STORED if _IMAGE_NAME.fullmatch(name) else zipfile.ZIP_DEFLATED
                    bundle.write(directory / name, name, compress_type=mode)
        except Exception:
            stream.close()
            output.unlink(missing_ok=True)
            raise
    return {**report, "archive_size": output.stat().st_size}


def install(root: Path, archive: Path) -> dict:
    """Install a validated release into an immutable revision directory."""
    root, archive = Path(root).resolve(), Path(archive)
    releases = root / "cg" / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    if releases.resolve() != releases:
        raise ValueError("CG 安装位置无效")
    try:
        if archive.stat().st_size > _MAX_ARCHIVE_BYTES + _MAX_MANIFEST_BYTES:
            raise ValueError("CG ZIP 超过大小限制")
        with zipfile.ZipFile(archive) as bundle:
            members = bundle.infolist()
            if len(members) > _MAX_FILES + 1 or len({m.filename for m in members}) != len(members):
                raise ValueError("CG ZIP 含重复条目或文件过多")
            by_name = {item.filename: item for item in members}
            if "manifest.json" not in by_name:
                raise ValueError("CG ZIP 缺少清单")
            for member in members:
                name = member.filename
                limit = _MAX_MANIFEST_BYTES if name == "manifest.json" else _file_limit(name)
                mode = stat.S_IFMT(member.external_attr >> 16)
                if member.is_dir() or mode not in {0, stat.S_IFREG} or not 0 < member.file_size <= limit:
                    raise ValueError("CG ZIP 条目不是允许的普通文件")
            manifest = json.loads(bundle.read("manifest.json"))
            files = _manifest(manifest)
            if set(by_name) != set(files) | {"manifest.json"}:
                raise ValueError("CG ZIP 内容与清单不一致")
            if any(by_name[name].file_size != item["size"] for name, item in files.items()):
                raise ValueError("CG ZIP 声明的文件大小与清单不一致")
            destination = releases / manifest["revision"]
            with tempfile.TemporaryDirectory(prefix=".cg-import-", dir=releases) as temp:
                candidate = Path(temp) / "candidate"
                (candidate / "images").mkdir(parents=True)
                for name, member in by_name.items():
                    path = candidate / name
                    with bundle.open(member) as source, path.open("xb") as output:
                        shutil.copyfileobj(source, output, length=1024**2)
                report = audit(candidate)
                if destination.exists():
                    if destination.resolve() != destination or _read_small_json(destination / "manifest.json") != manifest:
                        raise ValueError("已安装同一版本号的其他 CG 数据包")
                    audit(destination)
                    return {**report, "already_installed": True}
                candidate.rename(destination)
        return {**report, "already_installed": False}
    except (OSError, zipfile.BadZipFile, RuntimeError, KeyError, TypeError) as exc:
        raise ValueError("无法安装 CG ZIP") from exc


def _compatible_story(root: Path, database: Path) -> None:
    embedding = read_info(database, "embedding", {})
    if not embedding:
        return
    try:
        state = _read_small_json(root / "current.json")
        snapshot = _revision(state["snapshot"])
        story_path = root / "snapshots" / snapshot / "story.db"
        if not story_path.is_file() or story_path.resolve() != story_path:
            raise ValueError("缺少当前剧情快照")
        story = read_info(story_path, "embedding", {})
        if not all(story.get(key) == embedding.get(key) for key in (
            "signature", "model", "identity", "dimension", "request_dimensions",
        )):
            raise ValueError("CG 与当前剧情索引的模型配置不一致")
    except (OSError, sqlite3.DatabaseError, KeyError, TypeError) as exc:
        raise ValueError("请先准备匹配的剧情向量索引") from exc


def _pointer(root: Path) -> dict:
    try:
        state = _read_small_json(root / "cg" / "current.json")
    except FileNotFoundError:
        state = {"revision": "", "previous": ""}
    return {key: _revision(state.get(key, ""), allow_empty=True) for key in ("revision", "previous")}


def _write_pointer(root: Path, revision: str, previous: str) -> None:
    directory = root / "cg"
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({"revision": revision, "previous": previous}, stream)
            stream.write("\n")
        temporary.replace(directory / "current.json")
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def activate(root: Path, revision: str) -> dict:
    root, revision = Path(root).resolve(), _revision(revision)
    destination = root / "cg" / "releases" / revision
    if destination.resolve() != destination:
        raise ValueError("CG 安装位置无效")
    report = audit(destination)
    if report["revision"] != revision:
        raise ValueError("CG 版本与安装目录不一致")
    _compatible_story(root, destination / "cg.db")
    state = _pointer(root)
    previous = state["previous"]
    if state["revision"] != revision:
        previous = state["revision"]
        _write_pointer(root, revision, previous)
    return {**report, "previous": previous}


def rollback(root: Path) -> dict:
    root = Path(root).resolve()
    state = _pointer(root)
    if state["previous"]:
        return activate(root, state["previous"])
    if not state["revision"]:
        raise ValueError("没有可回退的 CG 版本")
    _write_pointer(root, "", state["revision"])
    return {"ok": True, "revision": "", "previous": state["revision"]}
