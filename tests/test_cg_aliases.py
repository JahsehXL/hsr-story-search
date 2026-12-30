import json
import sqlite3
from contextlib import nullcontext

from backend import cg_build, cg_search


def test_visual_aliases_require_specific_evidence():
    assert "无人机" in cg_build._visual_aliases("黑金多臂机械装置悬浮在大厅中")
    assert "无人机" in cg_build._visual_aliases("黑金机械装置在前景展开面板并亮着红色光眼")
    assert "无人机" not in cg_build._visual_aliases("黑金机械装置停在房间里")
    assert "无人机" not in cg_build._visual_aliases("红色光眼的机械装置静止在地面")
    assert "怪物" in cg_build._visual_aliases("浅紫色铠甲生物漂浮在空中")
    assert "怪物" not in cg_build._visual_aliases("紫色铠甲的女性站在空中")
    assert "金属大门" in cg_build._visual_aliases("六边形金属舱门关闭")
    assert "金属大门" not in cg_build._visual_aliases("六边形灯带亮起")


def test_aliases_recall_frame_and_action_without_changing_display(tmp_path, monkeypatch):
    vid = "a" * 64
    work = tmp_path / "work"
    media = work / "frames" / vid
    media.mkdir(parents=True)
    (tmp_path / "images").mkdir()
    (media / "f0001.webp").write_bytes(b"x")
    (media / "f0002.webp").write_bytes(b"y")
    frames = [{"frame_id": "f0001", "shot_id": "s0001", "time_ms": 0},
              {"frame_id": "f0002", "shot_id": "s0001", "time_ms": 1000}]
    (media / "frames.json").write_text(json.dumps({"video_id": vid, "frames": frames, "captions": []}), encoding="utf-8")
    label_dir = work / "labels" / vid
    label_dir.mkdir(parents=True)
    description = "黑金多臂机械装置悬浮在大厅中"
    labels = {"video_id": vid, "frame_signature": cg_build.digest(json.dumps(frames, sort_keys=True).encode()),
              "frames": [{"frame_id": "f0001", "description": description, "people": []},
                         {"frame_id": "f0002", "description": "金属舱门缓缓打开", "people": []}],
              "actions": [{"anchor": "f0001", "evidence": ["f0001", "f0002"],
                           "description": description, "people": []}], "identities": []}
    (label_dir / "labels.json").write_text(json.dumps(labels, ensure_ascii=False), encoding="utf-8")
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(cg_build.SCHEMA)
    documents = {"frame": [], "action": []}
    cg_build._fill(con, tmp_path, work, {"video_id": vid, "filename": "sample.mkv", "version": "1.0",
                                       "duration_ms": 2000}, {}, "", documents)
    assert "无人机" in documents["frame"][0][1] and "无人机" in documents["action"][0][1]
    assert con.execute("SELECT description, people FROM frames WHERE id=1").fetchone()[:] == (description, "")
    monkeypatch.setattr(cg_search, "db_connect", lambda *a, **k: nullcontext(con))
    release = cg_search.Release("test", tmp_path, {"frame_count": 2, "action_count": 1}, {}, ())
    rows, _ = cg_search.search(release, "无人机", None, None, "")
    assert rows and rows[0]["hits"][0]["time_ms"] == 0
    assert rows[0]["hits"][0]["description"] == description
    rows, _ = cg_search.search(release, "金属大门", None, None, "")
    assert rows and rows[0]["hits"][0]["time_ms"] == 1000
