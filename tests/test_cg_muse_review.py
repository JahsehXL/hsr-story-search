import json
import sqlite3
from pathlib import Path

from backend.cg_muse_review import candidates, review


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_candidates_use_nearby_linked_dialogue_without_promoting_single_characters(tmp_path):
    root = tmp_path / "data"
    work = root / "cg" / "work"
    (root / "snapshots" / ("a" * 24)).mkdir(parents=True)
    write_json(root / "current.json", {"snapshot": "a" * 24})
    write_json(root / "cg" / "current.json", {"revision": "other"})
    ref = work / "refs"
    ref.mkdir(parents=True)
    names = ["丹恒", "阿兰", "星"]
    for i in range(3):
        (ref / f"{i}.png").write_bytes(b"available")
    write_json(ref / "catalog.json", [{"name": name, "images": {"avatarPC": {
        "file": f"{i}.png", "sha256": "x"}}} for i, name in enumerate(names)])
    vid = "b" * 64
    script = "Config/Level/Mission/1000201/Act/Act100020117.json"
    write_json(work / "links.json", {"snapshot": "a" * 24, "videos": {vid: {
        "names": [], "playback_script": script, "context": {"snapshot": "a" * 24}}}})
    write_json(work / "frames" / vid / "frames.json", {"captions": [{"text": "星空"}]})
    db = root / "snapshots" / ("a" * 24) / "story.db"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE lines(script TEXT,speaker TEXT,text TEXT,sequence INT,position INT)")
        con.execute("INSERT INTO lines VALUES(?,?,?,?,?)", (script.replace("117", "119"),
                    "丹恒", "阿兰受了点伤", 0, 1))
    assert candidates(work, {"video_id": vid}, {"names": ["丹恒"]}, []) == ["丹恒", "阿兰"]
    write_json(root / "current.json", {"snapshot": "b" * 24})
    assert candidates(work, {"video_id": vid}, {"names": ["丹恒"]}, []) == ["丹恒"]


def test_review_reports_unknown_person_and_disagreement_without_modifying_labels():
    frames = [{"frame_id": "f1", "shot_id": "s1"}, {"frame_id": "f2", "shot_id": "s2"}]
    batches = [{"frames": [{"frame_id": "f1", "description": "星扶着浅发人物", "people": ["星"]},
                            {"frame_id": "f2", "description": "阿兰回头", "people": ["阿兰"]}],
                "actions": [], "identities": [{"name": "阿兰"}]},
               {"frames": [{"frame_id": "f1", "description": "星扶着浅发人物", "people": ["星", "阿兰"]}],
                "actions": [], "identities": []}]
    original = json.dumps(batches, ensure_ascii=False)
    flags = review(frames, batches, ["阿兰"])
    assert any(x["frame_id"] == "f1" and "不一致" in x["reason"] for x in flags)
    assert any(x["frame_id"] == "f1" and "未确认" in x["reason"] for x in flags)
    assert json.dumps(batches, ensure_ascii=False) == original


def test_missing_catalog_and_base_form_hint(tmp_path):
    work = tmp_path / "work"
    assert candidates(work, {"video_id": "v"}, None, []) == []
    ref = work / "refs"
    ref.mkdir(parents=True)
    (ref / "1.png").write_bytes(b"available")
    write_json(ref / "catalog.json", [{"name": "三月七•存护", "images": {
        "avatarPC": {"file": "1.png", "sha256": "x"}}}])
    write_json(work / "links.json", {"videos": {"v": {"names": ["三月七"]}}})
    assert candidates(work, {"video_id": "v"}, None, []) == ["三月七•存护"]


def test_review_groups_anonymous_subjects_and_handles_object_motion():
    frames = [{"frame_id": f"f{i}", "shot_id": "s1" if i < 3 else "s2"} for i in range(1, 4)]
    batch = dict(frames=[dict(f, description="白发男子与开拓者", people=["开拓者"]) for f in frames],
                 actions=[dict(description="烟花依次升空爆开", evidence=["f2", "f3"], anchor="f3", people=[])])
    flags = review(frames, [batch], ["绘世"])
    assert len(flags) == 4
    assert flags[0]["evidence"] == ["f1", "f2"]
    assert "绘世" in flags[0]["candidates"]
    assert not any("跨镜头" in v["reason"] for v in flags)
