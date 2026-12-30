"""CG subcommands for scripts/data_tools.py, kept out of the web request lifecycle."""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import subprocess
import sys
import time

from . import cg_build, cg_frames, cg_labels
from .cg_labels import read
from .settings import Settings


def register(commands):
    group = commands.add_parser("cg", help="Offline CG maintenance and local release checks")
    group.add_argument("--data", type=Path, default=Path("data"), help="Instance data directory")
    group.add_argument("--work", type=Path, help="Private scratch space (default: DATA/cg/work)")
    group.add_argument("--inventory", type=Path, help="Selected scan rows as JSON (default: WORK/scan.json)")
    subs = group.add_subparsers(dest="stage", required=True)
    for name in ("muse-pack", "muse-collect", "muse-status"):
        sub = subs.add_parser(name, help="Exchange Muse ZIPs through a dedicated folder")
        sub.add_argument("--exchange", type=Path, help="Defaults to a private local folder")
        if name == "muse-status":
            sub.add_argument("--cloud-list", type=Path, help="Complete Dropbox inbox/outbox listing as JSON")
        elif name == "muse-pack":
            sub.add_argument("--context", type=Path)
            sub.add_argument("--limit", type=int, default=1)
            sub.add_argument("--video-id", help="Select one specific video, including labeled controls")
            sub.add_argument("--extra", action="append", default=[], help="Additional candidate character")
        else:
            sub.add_argument("--watch-seconds", type=int, default=0, help="Poll the outbox locally for this duration")
    subs.add_parser("audit-frames", help="Verify extracted timestamps, image pairs and captions locally")
    for name in ("scan", "extract", "link"):
        sub = subs.add_parser(name)
        sub.add_argument("--source", type=Path, required=True,
                         help="Game data root with ExcelOutput" if name == "link" else "Video library root")
        if name == "extract":
            sub.add_argument("--workers", type=int, choices=range(1, 9), default=1)
    refs = subs.add_parser("references", help="Cache official artwork for offline annotation")
    refs.add_argument("--catalog", type=Path, help="Official character page JSON response")
    describe = subs.add_parser("describe", help="Run Antigravity tasks for the selected frames")
    describe.add_argument("--model", default=cg_labels.MODEL, choices=[
        "gemini-4-neon-" + level for level in ("low", "medium", "high", "xhigh")])
    describe.add_argument("--batch-size", type=int, default=6)
    describe.add_argument("--workers", type=int, choices=range(1, 17), default=1)
    describe.add_argument("--skip-labeled", action="store_true", help="Keep videos whose labels.json already matches frames.json")
    describe.add_argument("--context", type=Path, help="Optional hand-checked names and mission labels keyed by video ID")
    describe.add_argument("--cached-only", action="store_true")
    index = subs.add_parser("index", help="Build an independent, inactive CG candidate")
    index.add_argument("--output", required=True, type=Path)
    index.add_argument("--lexical", action="store_true", help="Skip all embedding requests")
    for name in ("audit", "package", "evaluate"):
        sub = subs.add_parser(name)
        sub.add_argument("--candidate", type=Path, required=True)
        if name == "package":
            sub.add_argument("--output", type=Path, required=True)
        if name == "evaluate":
            sub.add_argument("--queries", type=Path, required=True)
            sub.add_argument("--lexical", action="store_true")
    subs.add_parser("install").add_argument("--archive", required=True, type=Path)
    subs.add_parser("activate").add_argument("--revision", required=True)
    subs.add_parser("rollback")


def _check_reader(story_db: Path, targets: dict) -> set[str]:
    """Check actual reader pages, allowing its verified aliases for mirrored scripts."""
    from .data import get_mission

    failed = set()
    by_line = {t["line_id"]: t["mission_id"] for t in targets.values()}
    for line, mission in by_line.items():
        try:
            page = get_mission(story_db, mission, line_id=line)
        except KeyError:
            failed.add(line)
            continue
        if page["anchor_missing"] or not any(r["id"] == page["anchor_line_id"] for r in page["lines"]):
            failed.add(line)
    return failed


def _clip_metrics(rows, case, frame_times):
    """Use actual keyframe boundaries when a blind set includes padded strict windows."""
    start, end = case["start_ms"], case["end_ms"]
    if case.get("keys"):
        try:
            times = [frame_times[case["video_id"], key] for key in case["keys"]]
        except KeyError as exc:
            raise ValueError("验收图片与目标视频不匹配") from exc
        start, end = min(times), max(times)
    for rank, row in enumerate(rows[:20], 1):
        if row["video_id"] == case["video_id"]:
            distance = min(max(0, start - h["time_ms"], h["time_ms"] - end) for h in row["hits"])
            return {"video_rank": rank, "distance_ms": distance,
                    "near5": rank <= 5 and distance <= 10000,
                    "near10": rank <= 10 and distance <= 10000}
    return {"video_rank": None, "distance_ms": None, "near5": False, "near10": False}


def evaluate(root: Path, candidate: Path, queries: Path, lexical=False) -> dict:
    from .cg_release import audit
    from .cg_search import load_release, search, compatible_embeddings, _story_targets
    from .runtime import read_info, db_connect
    from .settings import embedding_signature

    audit(candidate)
    db = candidate / "cg.db"
    release = load_release(db, read_info(db, "revision"))
    snapshot, story_db = cg_build.story(root)
    with db_connect(db, readonly=True) as connection:
        linked = connection.execute("SELECT id AS frame_id,video_id,story_target FROM frames WHERE story_target IS NOT NULL").fetchall()
        frame_times = {(v, k): t for v, k, t in connection.execute("SELECT video_id,image_key,time_ms FROM frames")}
    verified = _story_targets(story_db, snapshot, linked)
    missing = _check_reader(story_db, verified)
    verified = {fid: target for fid, target in verified.items() if target["line_id"] not in missing}
    failed_links = [r["frame_id"] for r in linked if r["frame_id"] not in verified]
    cases = read(queries)
    if not cases:
        raise ValueError("验收集为空")
    vectors = [None] * len(cases)
    if not lexical:
        settings = Settings(root)
        config = settings.public()
        if (not compatible_embeddings(release, story_db, {"index_ready": True})
                or embedding_signature(config, release.embedding["dimension"]) != release.embedding["signature"]):
            raise ValueError("验收库与剧情库向量不兼容")
        vectors = []
        # Use the same query prefix and encoder as an actual user query.
        for start in range(0, len(cases), 16):
            batch = [c["query"] for c in cases[start:start + 16]]
            vectors.extend(cg_build.encode(root, batch, config, settings.key(), query=True))
        if any(len(v) != release.embedding["dimension"] for v in vectors):
            raise ValueError("验收向量维度与索引不符")
    report = []
    totals, hits = Counter(), Counter()
    for case, vector in zip(cases, vectors):
        started = time.monotonic()
        rows, _ = search(release, case["query"], vector, story_db, snapshot)
        elapsed = round((time.monotonic() - started) * 1000)
        found = next(((rank, pos, hit["time_ms"]) for rank, row in enumerate(rows[:5], 1)
                      if row["video_id"] == case["video_id"] for pos, hit in enumerate(row["hits"], 1)
                      if case["start_ms"] <= hit["time_ms"] <= case["end_ms"]), None)
        totals[case["category"]] += 1
        if found:
            hits[case["category"]] += 1
        report.append({**case, **_clip_metrics(rows, case, frame_times), "hit": found, "search_ms": elapsed,
                       "first_file": rows[0]["filename"] if rows else None})
    clip = {"near5": sum(r["near5"] for r in report), "near10": sum(r["near10"] for r in report),
            "video20": sum(r["video_rank"] is not None for r in report)}
    goals = {"near5": 65, "near10": 75, "video20": 85}
    passed = all(100 * clip[k] >= pct * len(cases) for k, pct in goals.items())
    return {"ok": passed and not failed_links, "revision": release.revision, "mode": "text" if lexical else "hybrid",
            "verified_links": len(verified), "failed_links": failed_links,
            "linked_videos": len({r["video_id"] for r in linked if r["frame_id"] in verified}),
            "locations": dict(Counter(t["location"] for t in verified.values())),
            "queries": len(cases), "top5": sum(hits.values()), "clip": clip, "clip_goals_percent": goals,
            "top1_first_image": sum(bool(r["hit"] and r["hit"][:2] == (1, 1)) for r in report),
            "by_category": {k: [hits[k], n] for k, n in totals.items()}, "results": report}


def _extract(videos, source, work, workers):
    report = [None] * len(videos)
    errors = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = {pool.submit(cg_frames.extract, source, work, v): i for i, v in enumerate(videos)}
        for n, job in enumerate(as_completed(jobs), 1):
            i = jobs[job]
            filename = videos[i]["filename"]
            try:
                data = job.result()
                report[i] = {"filename": filename, "frames": len(data["frames"]), "captions": len(data["captions"])}
            except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                errors.append({"filename": filename, "error": str(error)})
            print(f"[{n}/{len(videos)}] {filename}", file=sys.stderr, flush=True)
    items = [item for item in report if item]
    return {"ok": not errors, "videos": len(items), "frames": sum(i["frames"] for i in items),
            "errors": errors, "items": items}


def run(args):
    root = args.data
    work = args.work or root / "cg" / "work"
    stage = args.stage
    if stage in {"muse-pack", "muse-collect", "muse-status"}:
        from . import cg_muse
        exchange = args.exchange or work / "muse-exchange"
        if stage == "muse-status":
            return cg_muse.status(work, exchange, read(args.cloud_list) if args.cloud_list else None)
        if stage == "muse-collect":
            return cg_muse.watch(work, exchange, args.watch_seconds)
        videos = cg_build.inventory(args.inventory or work / "scan.json")
        contexts = read(work / "links.json")["videos"] if (work / "links.json").exists() else {}
        if args.context:
            for vid, hints in read(args.context).items():
                contexts[vid] = {**contexts.get(vid, {}), **hints}
        if args.limit < 1 or (args.video_id and not any(v["video_id"] == args.video_id for v in videos)):
            raise ValueError("请指定有效的数量和视频编号")
        queued = {read(path)["video_id"] for path in (work / "muse").glob("muse-*/job.json")
                  if (exchange / "inbox" / (path.parent.name + ".zip")).exists()
                  or (exchange / "outbox" / (path.parent.name + "-results.zip")).exists()
                  or any(path.parent.glob("*/candidate.json"))}
        items = []
        for video in videos:
            vid = video["video_id"]
            if args.video_id:
                if vid != args.video_id:
                    continue
            elif vid in queued or any((work / "labels" / vid).glob("*.json")):
                continue
            items.append(cg_muse.pack(work, exchange, video, contexts.get(vid, {}), args.extra))
            if len(items) >= args.limit:
                break
        return dict(ok=True, items=items)
    if stage == "references":
        return cg_labels.references(work, args.catalog)
    if stage == "scan":
        items = cg_frames.scan(args.source, work)
        failures = read(work / "scan-errors.json")
        return {"ok": bool(items) and not failures, "videos": len(items),
                "files": sum(len(item["sources"]) for item in items), "errors": failures}
    if stage in {"extract", "describe", "link", "index", "audit-frames"}:
        videos = cg_build.inventory(args.inventory or work / "scan.json")
        if stage == "audit-frames":
            return cg_frames.audit_frames(work, videos)
        if stage == "index":
            return cg_build.build(root, work, videos, args.output, lexical=args.lexical)
        if stage == "link":
            return cg_build.link(root, work, videos, args.source)
        if stage == "extract":
            return _extract(videos, args.source, work, args.workers)
        contexts = {}
        if (work / "links.json").is_file():
            contexts = read(work / "links.json")["videos"]
        if args.context:
            contexts.update(read(args.context))
        if args.workers > 1 or args.skip_labeled:
            return cg_labels.describe_many(
                work, videos, contexts, size=args.batch_size, model=args.model,
                reuse_only=args.cached_only, workers=args.workers, skip_labeled=args.skip_labeled,
            )
        report = []
        for i, video in enumerate(videos, 1):
            print(f"[{i}/{len(videos)}] {video['filename']}", file=sys.stderr, flush=True)
            info = contexts.get(video["video_id"], {})
            context = {"names": info.get("names", []), "mission": info.get("mission", "")}
            report.append(cg_labels.describe(work, video, context, size=args.batch_size, model=args.model,
                                             reuse_only=args.cached_only))
        return {"ok": True, "videos": len(report), "items": report}

    from . import cg_release
    if stage == "audit":
        return cg_release.audit(args.candidate)
    if stage == "evaluate":
        return evaluate(root, args.candidate, args.queries, args.lexical)
    if stage == "package":
        return cg_release.package(args.candidate, args.output)
    if stage == "install":
        return cg_release.install(root, args.archive)
    if stage == "activate":
        return cg_release.activate(root, args.revision)
    if stage == "rollback":
        return cg_release.rollback(root)
    raise ValueError(f"未知 CG 操作：{stage}")

