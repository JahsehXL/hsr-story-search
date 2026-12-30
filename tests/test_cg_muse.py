import json
from zipfile import ZipFile

import pytest

from backend import cg_muse
from backend.settings import atomic_json


def setup_job(tmp_path):
    work, exchange = tmp_path / "private", tmp_path / "exchange"
    vid = "a" * 64
    frames = [dict(frame_id=f"f{i:04}", time_ms=i * 500, shot_id="s0001") for i in range(1, 16)]
    media = work / "frames" / vid
    atomic_json(media / "frames.json", dict(video_id=vid, frames=frames))
    atomic_json(work / "refs/catalog.json", [])
    for row in frames:
        (media / (row["frame_id"] + ".jpg")).write_bytes(b"image")
    video = dict(video_id=vid, filename="private.mkv")
    job = cg_muse.pack(work, exchange, video, {})
    assert job == cg_muse.pack(work, exchange, video, {})
    assert job["batches"] == 2
    return work, exchange, job


def reply(exchange, job, fault=""):
    with ZipFile(job["path"]) as sender:
        assert not any("private" in k for k in sender.namelist())
        manifest = json.loads(sender.read("manifest.json"))
        with ZipFile(exchange / "outbox" / manifest["result"], "w") as receiver:
            receiver.writestr("receipt.json", "{}" if fault == "receipt" else sender.read("receipt.json"))
            if fault == "extra":
                receiver.writestr("../other", "x")
            for i, name in enumerate(manifest["tasks"]):
                task = json.loads(sender.read("tasks/" + name))
                frames = [dict(frame_id=f["frame_id"], description="测试", people=[]) for f in task["frames"]]
                if i:
                    frames[0]["people"] = ["丹恒"]
                if fault == "order":
                    frames.reverse()
                data = dict(frames=frames, actions=[], identities=[])
                if fault == "schema":
                    data["extra"] = 1
                receiver.writestr(name, json.dumps(data))


def test_local_roundtrip(tmp_path):
    work, exchange, job = setup_job(tmp_path)
    reply(exchange, job)
    report = cg_muse.collect(work, exchange)
    assert report["ok"] and report == cg_muse.collect(work, exchange)
    assert report["items"][0]["flags"] >= 1
    assert len(list(work.rglob("candidate.json"))) == 1
    assert len(json.loads(next(work.rglob("candidate.json")).read_text("utf8"))["frames"]) == 15
    assert not (work / "labels").exists()
    assert not list(exchange.rglob("*.json"))


@pytest.mark.parametrize("fault", ["extra", "order", "schema", "receipt", "changed"])
def test_reject_unmatched(tmp_path, fault):
    work, exchange, job = setup_job(tmp_path)
    reply(exchange, job, fault)
    if fault == "changed":
        next(work.rglob("f0001.jpg")).write_bytes(b"changed")
    assert not cg_muse.collect(work, exchange)["ok"]
    assert not list(work.rglob("candidate.json"))


def test_status_cloud_lifecycle(tmp_path):
    work, exchange, job = setup_job(tmp_path)
    cloud = {box: dict(entries=[], has_more=False) for box in ("inbox", "outbox")}

    def stage():
        return cg_muse.status(work, exchange, cloud)["items"][0]["status"]

    def add(box):
        path = next((exchange / box).glob("*.zip"))
        cloud[box]["entries"].append(dict(name=path.name, object_type="file",
            path_display=f"/hsr-cg-annotation/{box}/{path.name}", file={"size": path.stat().st_size}))

    assert stage() == "ready_to_upload"
    add("inbox")
    assert stage() == "awaiting_result"
    reply(exchange, job)
    add("outbox")
    assert stage() == "local_result"
    assert cg_muse.collect(work, exchange)["ok"]
    assert stage() == "pending_review"
    cloud["outbox"]["entries"][0]["file"]["size"] += 1
    assert stage() == "result_size_mismatch"
    cloud["inbox"]["has_more"] = True
    with pytest.raises(ValueError):
        stage()


def test_bounded_run(tmp_path):
    import hashlib
    from backend import cg_muse_run as runner

    work, exchange, job = setup_job(tmp_path)
    run = work / "muse" / "batch"
    state = json.loads((run.parent / job["task_id"] / "job.json").read_text("utf8"))
    atomic_json(run / "jobs.json", [dict(job, filename="clip.mkv", video_id=state["video_id"])])
    assert runner.report(work, exchange, run)["received"] == 0
    with pytest.raises(ValueError):
        runner.receive(work, exchange, run, "muse-" + "0"*24, 10, "", "")
    with pytest.raises(ValueError):
        runner.checked_link("https://dropbox.com.unknown.invalid/x")
    reply(exchange, job)
    result = next((exchange / "outbox").glob("*.zip"))
    data = result.read_bytes()
    sha = hashlib.sha256(hashlib.sha256(data).digest()).hexdigest()
    with pytest.raises(ValueError):
        runner.receive(work, exchange, run, job["task_id"], len(data), "0"*64, "")
    runner.receive(work, exchange, run, job["task_id"], len(data), sha, "")
    assert runner.report(work, exchange, run)["received"] == 1
    assert not (work / "labels").exists()



def test_muse_gallery(tmp_path):
    from backend import cg_muse_gallery, cg_muse_run
    work, exchange, job = setup_job(tmp_path)
    run = work / "muse" / "trial"
    atomic_json(run / "jobs.json", [dict(job, filename="<test>.mkv", video_id="a"*64)])
    reply(exchange, job)
    cg_muse_run.report(work, exchange, run)
    cg_muse_gallery.render(run)
    html = (run / "review.html").read_text("utf8")
    assert html.count("<article>") == 15
    assert "&lt;test&gt;" in html and "<test>" not in html
    assert "../../frames/" + "a"*64 + "/f0001.jpg" in html
