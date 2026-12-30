import json
from pathlib import Path
from zipfile import ZipFile

from backend import cg_muse, cg_muse_run
from backend.settings import atomic_json


def make_job(work, exchange, run, digit):
    vid = digit * 64
    media = work / "frames" / vid
    frames = [{"frame_id": f"f{i:04d}", "shot_id": "s0001", "time_ms": i * 100} for i in range(1, 4)]
    atomic_json(media / "frames.json", {"video_id": vid, "frames": frames})
    atomic_json(work / "refs/catalog.json", [])
    for frame in frames:
        (media / (frame["frame_id"] + ".jpg")).write_bytes(b"abc")
    job = cg_muse.pack(work, exchange, {"video_id": vid}, {})
    job.update(video_id=vid, filename=digit + ".mkv")
    with ZipFile(job["path"]) as source:
        manifest = json.loads(source.read("manifest.json"))
        output = exchange / "outbox" / manifest["result"]
        with ZipFile(output, "w") as result:
            result.writestr("receipt.json", source.read("receipt.json"))
            for name in manifest["tasks"]:
                task = json.loads(source.read("tasks/" + name))
                rows = [dict(frame_id=f["frame_id"], description="场景", people=[]) for f in task["frames"]]
                result.writestr(name, json.dumps(dict(frames=rows, actions=[], identities=[])))
    return job


def test_cached_validation_and_changed_input(tmp_path, monkeypatch):
    work, exchange, run = tmp_path / "work", tmp_path / "exchange", tmp_path / "work/muse/run"
    jobs = [make_job(work, exchange, run, "a"), make_job(work, exchange, run, "b")]
    atomic_json(run / "jobs.json", jobs)
    first = cg_muse_run.report(work, exchange, run, pending_stats=True)
    assert first["received"] == 2 and first["pending_review"]["frames"] == 6

    def no_collect(*args, **kwargs):
        raise AssertionError("unchanged jobs should use cache")

    with monkeypatch.context() as patch:
        patch.setattr(cg_muse_run, "collect_one", no_collect)
        assert cg_muse_run.report(work, exchange, run)["received"] == 2

    (work / "frames" / jobs[0]["video_id"] / "f0001.jpg").write_bytes(b"broken")
    result = cg_muse_run.report(work, exchange, run)
    assert [item["status"] for item in result["items"]] == ["invalid", "pending_review"]
    (work / "frames" / jobs[0]["video_id"] / "f0001.jpg").write_bytes(b"abc")
    assert cg_muse_run.report(work, exchange, run)["received"] == 2


def test_mutated_candidate_is_not_accepted(tmp_path):
    work, exchange, run = tmp_path / "work", tmp_path / "exchange", tmp_path / "work/muse/run"
    job = make_job(work, exchange, run, "c")
    atomic_json(run / "jobs.json", [job])
    result = cg_muse_run.report(work, exchange, run)
    dest = Path(result["items"][0]["path"])
    original = (dest / "candidate.json").read_bytes()
    (dest / "candidate.json").write_text("{}", encoding="utf8")
    assert cg_muse_run.report(work, exchange, run)["items"][0]["status"] == "invalid"
    (dest / "candidate.json").write_bytes(original)
    assert cg_muse_run.report(work, exchange, run)["received"] == 1


def test_bad_zip_is_isolated(tmp_path):
    work, exchange, run = tmp_path / "work", tmp_path / "exchange", tmp_path / "work/muse/run"
    jobs = [make_job(work, exchange, run, "d"), make_job(work, exchange, run, "e")]
    atomic_json(run / "jobs.json", jobs)
    path = exchange / "outbox" / (jobs[0]["task_id"] + "-results.zip")
    original = path.read_bytes()
    path.write_bytes(b"bad")
    result = cg_muse_run.report(work, exchange, run, pending_stats=True)
    assert result["pending_review"]["invalid"] == 1
    assert result["received"] == 1
    path.write_bytes(original)
    assert cg_muse_run.report(work, exchange, run)["received"] == 2


def test_rule_change_invalidates_cache(tmp_path, monkeypatch):
    work, exchange, run = tmp_path / "work", tmp_path / "exchange", tmp_path / "work/muse/run"
    job = make_job(work, exchange, run, "f")
    atomic_json(run / "jobs.json", [job])
    assert cg_muse_run.report(work, exchange, run)["received"] == 1
    called = []
    original = cg_muse_run.collect_one

    def checking(*args, **kwargs):
        called.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(cg_muse_run, "_validator_stamp", lambda: "updated-rules")
    monkeypatch.setattr(cg_muse_run, "collect_one", checking)
    assert cg_muse_run.report(work, exchange, run)["received"] == 1
    assert called == [True]
