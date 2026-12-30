import json
import shutil

import pytest

from backend import cg_frames


def test_scan_deduplicates_content_and_reuses_unchanged_metadata(tmp_path, monkeypatch):
    source = tmp_path / "原片"
    first = source / "3.3" / "表演.mkv"
    alias = source / "4.4_Fate联动" / "表演副本.mp4"
    for path in (first, alias):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"same sample")
    probes = []

    def probe(path):
        probes.append(path)
        return {"video_stream": 0, "duration_ms": 1000, "subtitle_streams": []}

    monkeypatch.setattr(cg_frames, "_probe", probe)
    work = tmp_path / "work"
    records = cg_frames.scan(source, work)
    assert len(records) == 1
    assert records[0]["filename"] == "表演.mkv"
    assert records[0]["sources"] == [
        {"relative_path": "3.3/表演.mkv", "filename": "表演.mkv", "version": "3.3"},
        {"relative_path": "4.4_Fate联动/表演副本.mp4", "filename": "表演副本.mp4", "version": "4.4"},
    ]
    assert cg_frames.scan(source, work) == records
    assert probes == [first, alias]

    first.write_bytes(b"new content")
    assert len(cg_frames.scan(source, work)) == 2
    assert probes == [first, alias, first]


def test_frame_selection_keeps_cuts_and_static_shots_without_duplicate_samples():
    candidate = cg_frames._Candidate
    frames = [
        candidate(0, 0, 0, 90, 30, 1),
        candidate(1, 1000, 0, 90, 30, 1),
        candidate(2, 2000, 0, 90, 30, 1),
        candidate(3, 2200, .55, 4, 1, 0),
        candidate(4, 2300, .62, 35, 52, 2),
        candidate(5, 2500, 0, 34, 52, 2),
        candidate(6, 3200, 0, 66, 55, 0xffffffffff),
    ]
    selected = cg_frames._select_frames(frames)
    assert [(shot, frame.time_ms) for shot, frame in selected] == [(1, 0), (3, 2300), (3, 3200)]


def test_subrip_parser_preserves_cue_times_and_picks_script():
    text = "1\r\n00:00:00,200 --> 00:00:01,200\r\n<i>这里\r\n有人。</i>\r\n\r\n2\r\n00:00:03,000 --> 00:00:04,500\r\n另一条"
    assert cg_frames._parse_subrip(text, 3500) == [
        {"start_ms": 200, "end_ms": 1200, "text": "这里\n有人。"},
        {"start_ms": 3000, "end_ms": 3500, "text": "另一条"},
    ]
    assert cg_frames._subtitles_priority({"codec_name": "subrip", "tags": {"language": "zho", "title": "繁體中文"}}) == 0
    assert cg_frames._subtitles_priority({"codec_name": "ass", "tags": {"language": "zh-Hans"}}) == 3


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="offline media tools unavailable")
def test_extract_real_timestamp_images_subtitles_and_resume(tmp_path, monkeypatch):
    source = tmp_path / "剧情"
    folder = source / "4.8"
    work = tmp_path / "work"
    folder.mkdir(parents=True)
    path = folder / "剪辑.mkv"
    wrong = tmp_path / "traditional.srt"
    right = tmp_path / "simplified.srt"
    wrong.write_text("1\n00:00:00,300 --> 00:00:01,100\n這裡個人。\n", encoding="utf-8")
    right.write_text("1\n00:00:00,300 --> 00:00:01,100\n这里有人。\n", encoding="utf-8")
    cg_frames._run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=160x90:r=10:d=1",
                    "-f", "lavfi", "-i", "color=blue:s=160x90:r=10:d=1",
                    "-i", str(wrong), "-i", str(right), "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
                    "-map", "[v]", "-map", "2:s", "-map", "3:s", "-c:v", "ffv1", "-c:s", "srt",
                    "-metadata:s:s:0", "language=chi", "-metadata:s:s:0", "title=繁体中文",
                    "-metadata:s:s:1", "language=chi", "-metadata:s:s:1", "title=简体中文",
                    "-output_ts_offset", "7", str(path)])
    video = cg_frames.scan(source, work)[0]
    assert video["start_ms"] == 7000
    assert video["duration_ms"] == 2000
    extracted = cg_frames.extract(source, work, video)
    assert extracted["captions"] == [{"start_ms": 300, "end_ms": 1100, "text": "这里有人。"}]
    times = [frame["time_ms"] for frame in extracted["frames"]]
    assert times == sorted(set(times))
    assert times[0] == 0
    assert any(1000 <= stamp <= 1300 for stamp in times)
    images = work / "frames" / video["video_id"]
    for frame in extracted["frames"]:
        assert (images / f"{frame['frame_id']}.jpg").read_bytes().startswith(b"\xff\xd8\xff")
        assert (images / f"{frame['frame_id']}.webp").read_bytes()[8:12] == b"WEBP"

    def missing_work(*args):
        pytest.fail("Already extracted frames should not be decoded again")

    monkeypatch.setattr(cg_frames, "_analysis_samples", missing_work)
    assert cg_frames.extract(source, work, video) == extracted
    path.write_bytes(b"video changed after the scan")
    with pytest.raises(ValueError, match="content has changed"):
        cg_frames.extract(source, work, video)


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="offline media tools unavailable")
def test_analysis_timestamps_follow_variable_rate_frames(tmp_path):
    path = tmp_path / "variable.mkv"
    cg_frames._run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=10:d=1",
                    "-vf", "setpts='if(lt(N,4),N,2*N+1)'", "-fps_mode", "passthrough",
                    "-c:v", "ffv1", str(path)])
    independently_probed = cg_frames._run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_frames",
                                           "-show_entries", "frame=best_effort_timestamp_time",
                                           "-of", "json", str(path)])
    timestamps_ms = {round(float(row["best_effort_timestamp_time"]) * 1000)
                     for row in json.loads(independently_probed.stdout)["frames"]}
    candidates = cg_frames._analysis_samples(path, 0)
    assert {candidate.time_ms for candidate in candidates} <= timestamps_ms
    assert any(candidate.time_ms >= 900 for candidate in candidates)

def test_batch_collects_errors_instead_of_stopping_other_videos(tmp_path, monkeypatch):
    from backend import cg_tools

    def fake_extract(source, work, item):
        if item["filename"] == "bad.mkv":
            raise ValueError("bad stream")
        return {"frames": [1, 2], "captions": []}

    monkeypatch.setattr(cg_tools.cg_frames, "extract", fake_extract)
    report = cg_tools._extract([{"filename": f} for f in ("1.mkv", "bad.mkv", "3.mkv")],
                               tmp_path, tmp_path, workers=2)
    assert not report["ok"] and report["videos"] == 2 and report["frames"] == 4
    assert [r["filename"] for r in report["items"]] == ["1.mkv", "3.mkv"]
    assert report["errors"] == [{"filename": "bad.mkv", "error": "bad stream"}]


def test_audit_frames_verifies_images_timestamps_and_captions(tmp_path):
    vid = "a" * 64
    video = {"video_id": vid, "filename": "clip.mkv", "duration_ms": 5000}
    folder = tmp_path / "frames" / vid
    folder.mkdir(parents=True)
    jpg = b"\xff\xd8\xff\xe0" + b"body" + b"\xff\xd9"
    webp_payload = b"WEBP" + b"VP8 " + b"\x00" * 8
    webp = b"RIFF" + len(webp_payload).to_bytes(4, "little") + webp_payload
    (folder / "f0001.jpg").write_bytes(jpg)
    (folder / "f0001.webp").write_bytes(webp)
    meta = {
        "video_id": vid,
        "extraction_version": cg_frames._EXTRACTION_VERSION,
        "frames": [{"frame_id": "f0001", "shot_id": "s0001", "time_ms": 500}],
        "captions": [{"start_ms": 200, "end_ms": 900, "text": "测试字幕"}],
    }
    cg_frames._write_json(folder / "frames.json", meta)
    ok = cg_frames.audit_frames(tmp_path, [video])
    assert ok == {
        "ok": True, "checked": 1, "verified": 1, "frame_pairs": 1,
        "image_bytes": len(jpg) + len(webp), "with_captions": 1, "captions": 1, "errors": [],
    }

    (folder / "f0001.jpg").write_bytes(jpg[:-2])
    assert not cg_frames.audit_frames(tmp_path, [video])["ok"]
    (folder / "f0001.jpg").write_bytes(jpg)

    (folder / "f0001.webp").write_bytes(webp[:-1])
    assert not cg_frames.audit_frames(tmp_path, [video])["ok"]
    (folder / "f0001.webp").write_bytes(webp)

    bad_time = {**meta, "frames": [{"frame_id": "f0001", "shot_id": "s0001", "time_ms": 5000}]}
    cg_frames._write_json(folder / "frames.json", bad_time)
    assert not cg_frames.audit_frames(tmp_path, [video])["ok"]

    bad_caption = {**meta, "captions": [{"start_ms": 1000, "end_ms": 500, "text": "坏字幕"}]}
    cg_frames._write_json(folder / "frames.json", bad_caption)
    assert not cg_frames.audit_frames(tmp_path, [video])["ok"]
