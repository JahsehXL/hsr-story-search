"""The maintenance tests never contact a model or use a real account."""
import json
import sqlite3
from pathlib import Path

import pytest

from backend import cg_build, cg_labels, cg_search
from backend.settings import DEFAULTS, atomic_json, embedding_signature

VID = "a" * 64
SNAP = "b" * 24


def make_sample(tmp_path):
    work = tmp_path / "cg" / "work"
    v = {"filename": "22-CS_Sample_f-1080P 高清-AVC.mp4", "version": "3.3",
         "duration_ms": 5000, "video_id": VID}
    atomic_json(work / "scan.json", [v])
    media = work / "frames" / VID
    meta = {
        "video_id": VID,
        "frames": [{"frame_id": f"f{i:04d}", "shot_id": f"s{i:04d}", "time_ms": i * 1000}
                   for i in range(1, 5)],
        "captions": [{"text": "彩虹桥啊……", "start_ms": 500, "end_ms": 1500},
                     {"text": "请引领我们。", "start_ms": 1500, "end_ms": 2700}],
    }
    atomic_json(media / "frames.json", meta)
    for f in meta["frames"]:
        for suffix in (".jpg", ".webp"):
            (media / (f["frame_id"] + suffix)).write_bytes(f["frame_id"].encode())
    atomic_json(tmp_path / "current.json", {"snapshot": SNAP})
    db = tmp_path / "snapshots" / SNAP / "story.db"
    db.parent.mkdir(parents=True)
    with sqlite3.connect(db) as con:
        con.executescript("""
            CREATE TABLE lines(id TEXT,mission_id TEXT,script TEXT,sequence INTEGER,sentence_id TEXT,
                               text TEXT,kind TEXT,speaker TEXT);
            CREATE TABLE missions(id TEXT,name TEXT);
            INSERT INTO missions VALUES('1','星河');
            INSERT INTO lines VALUES('l0','1','path',5,'caption:1:0','彩虹桥啊……','caption','');
            INSERT INTO lines VALUES('l1','1','path',5,'caption:1:1','请引领我们。','caption','');
            CREATE TABLE info(key TEXT PRIMARY KEY,value TEXT);
        """)
        meta = {"dimension": 2, "signature": embedding_signature(DEFAULTS, 2), "model": "BAAI/bge-m3"}
        con.execute("INSERT INTO info VALUES('embedding',?)", (json.dumps(meta),))
    atomic_json(tmp_path / "ExcelOutput/VideoConfig.json", [{"VideoID": 1, "VideoPath": "CS_Sample.usm"}])
    return work, v


def test_link_requires_exact_unique_subtitle_sequence(tmp_path):
    work, video = make_sample(tmp_path)
    assert cg_build.link(tmp_path, work, [video], tmp_path)["verified"] == 1
    links = cg_labels.read(work / "links.json")["videos"][VID]
    assert links["targets"][1]["line_id"] == "l1"
    _, db = cg_build.story(tmp_path)
    with sqlite3.connect(db) as con:
        con.execute("UPDATE lines SET text='另一句' WHERE id='l1'")
    assert not cg_build.link(tmp_path, work, [video], tmp_path)["verified"]
    context = cg_labels.read(work / "links.json")["videos"][VID]["context"]
    assert context["line_id"] == "l0" and context["location"] == "context"
    with sqlite3.connect(db) as con:
        con.execute("UPDATE lines SET text='请引领我们。' WHERE id='l1'")
        con.execute("INSERT INTO lines SELECT * FROM lines")
    assert not cg_build.link(tmp_path, work, [video], tmp_path)["verified"]
    assert "context" not in cg_labels.read(work / "links.json")["videos"][VID]


def mock_task(work, model, prompt, images):
    ids = [Path(name).stem for name in images if name.endswith(".jpg")]
    return {"labels": {"frames": [{"frame_id": f, "description": "举起灯笼" + f, "people": ["星"]} for f in ids],
                       "actions": [{"anchor": ids[1], "evidence": ids, "description": "伸手接过灯笼", "people": ["星"]}],
                       "identities": []}}


def test_annotation_batch_resume_and_validate(tmp_path, monkeypatch):
    work, video = make_sample(tmp_path)
    monkeypatch.setattr(cg_labels, "_neon", mock_task)
    summary = cg_labels.describe(work, video, {}, size=3)
    assert summary["calls"] == 2 and summary["frames"] == 4
    assert cg_labels.describe(work, video, {}, size=3, reuse_only=True)["cached"] == 2
    with sqlite3.connect(work / "labels" / VID / "annotation.lock") as other:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(ValueError, match="占用"):
            cg_labels.describe(work, video, {}, size=3)
    with pytest.raises(ValueError, match="尚未完成"):
        cg_labels.describe(work, video, {"names": ["星"]}, size=3, reuse_only=True)
    raw = cg_labels.read(work / "labels" / VID / "labels.json")
    frames = cg_labels.read(work / "frames" / VID / "frames.json")["frames"]
    raw["actions"][0]["evidence"].reverse()
    with pytest.raises(ValueError, match="动作证据"):
        cg_labels.validate_labels(raw, frames)
    raw["frames"].pop()
    with pytest.raises(ValueError, match="一一对应"):
        cg_labels.validate_labels(raw, frames)


def test_build_matches_search_and_cache(tmp_path, monkeypatch):
    work, video = make_sample(tmp_path)
    monkeypatch.setattr(cg_labels, "_neon", mock_task)
    cg_labels.describe(work, video, {})
    cg_build.link(tmp_path, work, [video], tmp_path)
    monkeypatch.setenv("HSR_EMBEDDING_API_KEY", "mock-only")
    monkeypatch.setattr(cg_build, "embed", lambda batch, *_, **kw: [[1., .1] for _ in batch])
    # Seal is exercised separately with actual WebP files.
    from backend import cg_release
    monkeypatch.setattr(cg_release, "seal", lambda directory, rev: {"revision": rev})
    candidate = work / "test-index"
    data = cg_build.build(tmp_path, work, [video], candidate)
    assert data["stats"] == dict(video_count=1, frame_count=4, action_count=1, linked_count=4)
    with sqlite3.connect(candidate / "cg.db") as conn:
        targets = [json.loads(row[0]) for row in conn.execute("select story_target from frames order by time_ms")]
        assert [t["location"] for t in targets] == ["caption", "caption", "context", "context"]
        assert targets[-1]["line_id"] == "l1"
    assert data["embedding_batches"] == 1
    assert cg_build.build(tmp_path, work, [video], work / "second")["embedding_batches"] == 0
    release = cg_search.load_release(candidate / "cg.db", data["revision"])
    rows, _ = cg_search.search(release, "伸手接过灯笼", [1., .1], cg_build.story(tmp_path)[1], SNAP)
    hit = rows[0]["hits"][0]
    assert hit["match_kind"] == "action" and hit["time_ms"] == 2000
    assert hit["story_target"]["line_id"] == "l1"
    with pytest.raises(ValueError, match="全新"):
        cg_build.build(tmp_path, work, [video], candidate)


def test_visual_frame_links_apply_only_to_covered_frame_and_current_snapshot(tmp_path, monkeypatch):
    work, video = make_sample(tmp_path)
    monkeypatch.setattr(cg_labels, "_neon", mock_task)
    cg_labels.describe(work, video, {})
    target = dict(snapshot=SNAP, mission_id="1", line_id="l0", script="path",
                  mission_name="星河", location="context")
    def entry(fid, value):
        return {"target": value, "image_sha256": cg_labels.digest(
            (work / "frames" / VID / (fid + ".webp")).read_bytes())}
    atomic_json(work / "links.json", {"snapshot": SNAP, "videos": {VID: {"frame_targets": {
        "f0001": entry("f0001", target),
        "f0002": entry("f0002", dict(target, snapshot="f" * 24)),
        "f0003": entry("f0003", dict(target, location="caption")),
        "f0004": {"target": target, "image_sha256": "incorrect"},
    }}}})
    from backend import cg_release
    monkeypatch.setattr(cg_release, "seal", lambda directory, rev: {"revision": rev})
    candidate = work / "visual-index"
    cg_build.build(tmp_path, work, [video], candidate, lexical=True)
    with sqlite3.connect(candidate / "cg.db") as con:
        actual = [json.loads(x[0]) if x[0] else None
                  for x in con.execute("SELECT story_target FROM frames ORDER BY time_ms")]
    assert actual == [target, None, None, None]


def test_no_paths_in_inventory(tmp_path):
    work, video = make_sample(tmp_path)
    assert cg_build.inventory(work / "scan.json") == [video]
    atomic_json(work / "scan.json", [{**video, "filename": "../private/file.mkv"}])
    with pytest.raises(ValueError):
        cg_build.inventory(work / "scan.json")


def test_invalid_frame_paths_are_rejected_before_annotation(tmp_path):
    work, video = make_sample(tmp_path)
    path = work / "frames" / VID / "frames.json"
    meta = cg_labels.read(path)
    meta["frames"][0]["frame_id"] = "../private"
    atomic_json(path, meta)
    with pytest.raises(ValueError, match="清单"):
        cg_labels.describe(work, video, {}, reuse_only=True)


def test_maintenance_and_web_share_daily_limit(tmp_path, monkeypatch):
    from backend.runtime import consume_embedding_call

    def fake_embed(*args, consume, **kwargs):
        consume()
        return [[1.]]

    monkeypatch.setattr(cg_build, "embed", fake_embed)
    config = {"limits": {"daily_api_calls": 1}}
    cg_build.encode(tmp_path, ["测试"], config, "mock")
    with pytest.raises(ValueError, match="今日"):
        consume_embedding_call(tmp_path / "api-usage.json", 1)


def test_playback_uses_actual_caller_and_neighbor_when_caption_track_absent(tmp_path, monkeypatch):
    from backend import cg_context, cg_release

    work, video = make_sample(tmp_path)
    _, db = cg_build.story(tmp_path)
    with sqlite3.connect(db) as con:
        con.execute("DELETE FROM lines")
        con.execute("ALTER TABLE lines ADD COLUMN position INTEGER DEFAULT 0")
        con.execute("INSERT INTO lines VALUES('l3','1','story',0,'41','看到吊灯了吗？','dialogue','黑天鹅',0)")
    meta = work / "frames" / VID / "frames.json"
    atomic_json(meta, {**cg_labels.read(meta), "captions": []})
    script = "Config/Level/Mission/2/Act/Act200010000.json"
    atomic_json(tmp_path / "ExcelOutput/PerformanceVideo.json", [])
    atomic_json(tmp_path / script, {"OnStartSequece": [{"TaskList": [
        {"$type": "RPG.GameCore.PlayVideo", "VideoID": 1}]}]})

    class Graph:
        perf_map = {("PlayVideo", "200010000"): script}
        mission_infos = {"1": {}}
        def _collect_mission_events(self, mission, visited_mids=None):
            return [("sid", "41"), ("perf_path", script)], []

    monkeypatch.setattr(cg_context, "_MissionOrderBuilder", lambda reader: Graph())
    report = cg_build.link(tmp_path, work, [video], tmp_path)
    assert report["with_context"] == 1 and report["verified"] == 0
    monkeypatch.setattr(cg_labels, "_neon", mock_task)
    monkeypatch.setattr(cg_release, "seal", lambda directory, rev: {"revision": rev})
    cg_labels.describe(work, video, {})
    out = work / "local"
    built = cg_build.build(tmp_path, work, [video], out, lexical=True)
    release = cg_search.load_release(out / "cg.db", built["revision"])
    rows, _ = cg_search.search(release, "灯笼", None, db, SNAP)
    target = rows[0]["hits"][0]["story_target"]
    assert target["location"] == "context" and target["mission_id"] == "1" and target["line_id"] == "l3"
    rows, _ = cg_search.search(release, "灯笼", None, db, "f" * 24)
    assert rows[0]["hits"][0]["story_target"] is None
    Graph.mission_infos["2"] = {}
    assert cg_build.link(tmp_path, work, [video], tmp_path)["with_context"] == 0


def test_neighbor_does_not_cross_another_video_and_matches_timeline_scripts():
    from backend.cg_context import _neighbor
    line = {"script": "story.json::timeline-1", "sentence_id": "5"}
    events = [("sid", "5"), ("video", "a"), ("video", "b")]
    assert _neighbor(events, 2, [line]) is None
    assert _neighbor(events[::-1], 1, [line]) == (line, "after")
    assert _neighbor([("perf_path", "story.json"), ("video", "a")], 1, [line]) == (line, "before")


def test_playback_excludes_other_story_missions_during_raid_recursion(tmp_path, monkeypatch):
    from backend import cg_context

    work, video = make_sample(tmp_path)
    _, db = cg_build.story(tmp_path)
    with sqlite3.connect(db) as con:
        con.execute("DELETE FROM lines")
        con.execute("ALTER TABLE lines ADD COLUMN position INTEGER DEFAULT 0")
        con.execute("INSERT INTO missions VALUES('2','子任务')")
        con.execute("INSERT INTO lines VALUES('l1','1','outer.json',0,'10','外层台词','dialogue','三月七',0)")
        con.execute("INSERT INTO lines VALUES('l2','2','inner.json::timeline-1',0,'20','内层台词','dialogue','丹恒',0)")
    meta = work / "frames" / VID / "frames.json"
    atomic_json(meta, {**cg_labels.read(meta), "captions": []})
    script = "Config/Level/Mission/2/Act/Act200010000.json"
    atomic_json(tmp_path / "ExcelOutput/PerformanceVideo.json", [])
    atomic_json(tmp_path / script, {"OnStartSequece": [{"TaskList": [
        {"$type": "RPG.GameCore.PlayVideo", "VideoID": 1}]}]})

    class Graph:
        perf_map = {("PlayVideo", "200010000"): script}
        mission_infos = {"1": {}, "2": {}}
        def _collect_mission_events(self, mission, visited_mids=None):
            visited = set(visited_mids or ())
            if mission == "2":
                return [("perf_path", "inner.json"), ("perf_path", script)], []
            events = [("perf_path", "outer.json")]
            if "2" not in visited:
                events.extend([("perf_path", "inner.json"), ("perf_path", script)])
            return events, []

    monkeypatch.setattr(cg_context, "_MissionOrderBuilder", lambda reader: Graph())
    report = cg_build.link(tmp_path, work, [video], tmp_path)
    assert report["with_context"] == 1
    ctx = cg_labels.read(work / "links.json")["videos"][VID]["context"]
    assert ctx["mission_id"] == "2" and ctx["line_id"] == "l2"


def test_check_reader_allows_verified_alias_and_flags_missing_anchor(tmp_path, monkeypatch):
    from backend import cg_tools, data as story_data

    def fake_get_mission(db, mission, line_id=None):
        if mission == "missing":
            raise KeyError(mission)
        if line_id == "bad":
            return {"anchor_missing": True, "anchor_line_id": "bad", "lines": []}
        return {"anchor_missing": False, "anchor_line_id": "aliased", "lines": [{"id": "aliased"}]}

    monkeypatch.setattr(story_data, "get_mission", fake_get_mission)
    failed = cg_tools._check_reader(tmp_path / "story.db", {
        1: {"line_id": "orig", "mission_id": "ok"},
        2: {"line_id": "bad", "mission_id": "ok"},
        3: {"line_id": "gone", "mission_id": "missing"},
    })
    assert failed == {"bad", "gone"}


def test_describe_many_parallel_skip_retry_and_quota_stop(tmp_path, monkeypatch):
    work, video = make_sample(tmp_path)
    attempts = []

    def flaky_neon(work_dir, model, prompt, images):
        attempts.append(sorted(images))
        if len(attempts) == 1:
            raise ValueError("transient hiccup")
        return mock_task(work_dir, model, prompt, images)

    monkeypatch.setattr(cg_labels, "_neon", flaky_neon)
    monkeypatch.setattr(cg_labels.time, "sleep", lambda _: None)
    report = cg_labels.describe_many(work, [video], {}, size=3, workers=2, retries=1)
    assert report["ok"] and report["calls"] == 2 and report["videos"] == 1
    assert len(attempts) == 3

    skipped = cg_labels.describe_many(work, [video], {}, size=3, workers=2, skip_labeled=True)
    assert skipped["ok"] and skipped["skipped"] == 1 and skipped["calls"] == 0

    def quota_fail(*args, **kwargs):
        raise cg_labels.QuotaError("quota exceeded")

    monkeypatch.setattr(cg_labels, "_neon", quota_fail)
    (work / "labels" / VID / "labels.json").unlink()
    for p in (work / "labels" / VID).glob("*.json"):
        p.unlink()
    stopped = cg_labels.describe_many(work, [video], {}, size=3, workers=2, retries=2)
    assert not stopped["ok"] and stopped["stopped_for_quota"] and stopped["errors"]

