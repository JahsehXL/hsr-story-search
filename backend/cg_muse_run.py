"""Collect a bounded Muse run from local ZIPs or temporary Dropbox download links."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import getpass
import hashlib
import json
from pathlib import Path
import re
import tempfile
from urllib.parse import urlsplit
from zipfile import BadZipFile
from zlib import error as CompressionError

import httpx

from . import cg_labels, cg_muse, cg_muse_review
from .cg_muse import collect_one
from .cg_labels import read
from .settings import atomic_json


def checked_link(url):
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme != "https" or not host.endswith((".dropbox.com", ".dropboxusercontent.com")):
        raise ValueError("需要 Dropbox 官方下载地址")
    return url


def receive(work, exchange, run, key, size, checksum, url):
    if not re.fullmatch(r"muse-[a-f0-9]{24}", key) or key not in {j["task_id"] for j in read(run / "jobs.json")}:
        raise ValueError("任务不在本次名单中")
    if not 0 < size <= 16_000_000:
        raise ValueError("文件大小异常")
    target = exchange / "outbox" / (key + "-results.zip")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink():
        raise ValueError("目标不可为链接")
    if target.exists():
        data = target.read_bytes()
    else:
        data = bytearray()
        with httpx.stream("GET", checked_link(url), timeout=45) as response:
            response.raise_for_status()
            for part in response.iter_bytes():
                data.extend(part)
                if len(data) > size:
                    raise ValueError("响应超长")
    blocks = (hashlib.sha256(data[n:n+4194304]).digest() for n in range(0, len(data), 4194304))
    if len(data) != size or hashlib.sha256(b"".join(blocks)).hexdigest() != checksum:
        raise ValueError("Dropbox 内容摘要或文件长度不匹配")
    with tempfile.TemporaryDirectory(dir=run) as tmp:
        test = Path(tmp) / target.name
        test.write_bytes(data)
        collect_one(work, test, work / "muse" / key)
        if not target.exists():
            with target.open("xb") as stream:
                stream.write(data)


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _input_stamp(work, state, local, job):
    """Cheap change detector. Successful reports also hash the result and artifacts."""
    media = work / "frames" / job["video_id"]
    paths = [local, state / "job.json", media / "frames.json"]
    for frame in job["frames"]:
        name = frame["frame_id"]
        if not re.fullmatch(r"f[0-9]{4,}", name):
            raise ValueError("帧编号无效")
        paths.append(media / (name + ".jpg"))
    out = []
    for path in paths:
        if path.is_symlink():
            raise ValueError("素材不可为链接")
        st = path.stat()
        out.append([st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino])
    return out


def _validator_stamp():
    # A changed validator or review rule must run again against the original ZIP.
    paths = [Path(__file__), Path(cg_muse.__file__), Path(cg_labels.__file__),
             Path(cg_muse_review.__file__)]
    return hashlib.sha256(b"".join(path.read_bytes() for path in paths)).hexdigest()


def _validated_row(work, state, local, job, row, validator):
    local_job = read(state / "job.json")
    if local_job["video_id"] != job["video_id"] or len(local_job["frames"]) != job["frames"]:
        raise ValueError("本地任务与清单不一致")
    stamp = _input_stamp(work, state, local, local_job)
    cache_path = state / "report-cache.json"
    try:
        cache = read(cache_path)
        if (cache["stamp"] == stamp and cache["validator"] == validator
                and cache["job_video"] == job["video_id"] and cache["job_frames"] == job["frames"]
                and cache["result_sha256"] == _digest(local)):
            version = cache["version"]
            if not re.fullmatch(r"[a-f0-9]{64}", version):
                raise ValueError("缓存版本无效")
            dest = state / version
            paths = [dest / "raw.json", dest / "candidate.json", dest / "review.json", state / "received.json"]
            if all(p.is_file() and not p.is_symlink() and _digest(p) == expected
                   for p, expected in zip(paths, cache["artifacts"], strict=True)):
                return {**row, **cache["row"]}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    result = collect_one(work, local, state)
    dest = Path(result["path"])
    raw = read(dest / "raw.json")
    candidate = read(dest / "candidate.json")
    flags = read(dest / "review.json")
    merged, expected_flags = cg_muse.merge(local_job["frames"], list(local_job["tasks"].values()), raw)
    expected = dict(merged, video_id=local_job["video_id"], model="muse",
                    frame_signature=cg_labels.digest(json.dumps(local_job["frames"], sort_keys=True).encode()))
    if candidate != expected or flags != expected_flags:
        raise ValueError("已保存的候选或复核文件与原始结果不一致")
    if candidate["video_id"] != job["video_id"] or len(candidate["frames"]) != job["frames"]:
        raise ValueError("视频编号或帧数不一致")
    if _input_stamp(work, state, local, local_job) != stamp:
        raise ValueError("素材在验证期间发生变化")
    summary = dict(status="pending_review", frames=len(candidate["frames"]),
                   actions=len(candidate["actions"]), flags=result["flags"], path=str(dest))
    paths = [dest / "raw.json", dest / "candidate.json", dest / "review.json", state / "received.json"]
    if any(path.is_symlink() for path in paths):
        raise ValueError("校验结果不可为链接")
    atomic_json(cache_path, dict(stamp=stamp, validator=validator, job_video=job["video_id"],
                job_frames=job["frames"], result_sha256=_digest(local), version=dest.name,
                artifacts=[_digest(p) for p in paths], row=summary))
    return {**row, **summary}


def report(work, exchange, run, pending_stats=False):
    jobs = read(run / "jobs.json")
    items = []
    validator = _validator_stamp()
    for job in jobs:
        row = dict(task_id=job.get("task_id", ""), filename=job.get("filename", ""), status="waiting")
        try:
            key = job["task_id"]
            if not re.fullmatch(r"muse-[a-f0-9]{24}", key):
                raise ValueError("任务编号无效")
            state = work / "muse" / key
            local = exchange / "outbox" / (key + "-results.zip")
            if local.exists() or local.is_symlink():
                row = _validated_row(work, state, local, job, row, validator)
        except (ValueError, KeyError, TypeError, AttributeError, OSError, BadZipFile,
                CompressionError, RecursionError, NotImplementedError) as error:
            row.update(status="invalid", reason=str(error)[:160])
        items.append(row)
    result = dict(updated=datetime.now(timezone.utc).isoformat(), total=len(items),
                  received=sum(i["status"] == "pending_review" for i in items), items=items)
    if pending_stats:
        result["pending_review"] = dict(
            jobs=sum(i["status"] == "pending_review" for i in items),
            frames=sum(i.get("frames", 0) for i in items if i["status"] == "pending_review"),
            actions=sum(i.get("actions", 0) for i in items if i["status"] == "pending_review"),
            flags=sum(i.get("flags", 0) for i in items if i["status"] == "pending_review"),
            waiting=sum(i["status"] == "waiting" for i in items),
            invalid=sum(i["status"] == "invalid" for i in items),
        )
    atomic_json(run / "report.json", result)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("run", type=Path)
    parser.add_argument("--receive", nargs=3, metavar=("TASK", "SIZE", "HASH"))
    parser.add_argument("--pending-stats", action="store_true", help="Include pending review totals")
    args = parser.parse_args()
    root = args.run.parent.parent
    exchange = root / "muse-exchange"
    if args.receive:
        key, length, checksum = args.receive
        try:
            receive(root, exchange, args.run, key, int(length), checksum, getpass.getpass("Dropbox: "))
        except httpx.HTTPError:
            parser.exit(2, "Dropbox 下载失败，请刷新单次链接。")
    print(json.dumps(report(root, exchange, args.run, pending_stats=args.pending_stats), ensure_ascii=False))
