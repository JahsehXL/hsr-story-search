"""Exercise independent CG data publication in temporary local roots."""
import base64
import json
from unittest.mock import patch
import zipfile

import pytest
import sqlite_vec

from backend.cg_build import SCHEMA
from backend.cg_release import activate, audit, install, package, rollback, seal
from backend.data import search_tokens
from backend.runtime import db_connect, read_info
from helpers import configured_runtime, job_for, make_database

WEBP = base64.b64decode("UklGRiQAAABXRUJQVlA4IBgAAAAwAQCdASoCAAIAAgA0JaQAA3AA/vv9UAA=")
FIRST = "a" * 24
SECOND = "b" * 24
IMAGE = "c" * 32
VIDEO = "d" * 64


def candidate(path, revision, *, embedding=None, snapshot="", frame_vector=(1., 0., 0.)):
    (path / "images").mkdir(parents=True)
    with db_connect(path / "cg.db") as conn:
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO videos VALUES (?,'样片.mkv','4.0',15000)", (VIDEO,))
        conn.execute(
            "INSERT INTO frames VALUES (1,?,2000,?,'蓝色水面','','',NULL)", (VIDEO, IMAGE),
        )
        conn.execute("INSERT INTO frame_fts(rowid,terms) VALUES (1,?)", (search_tokens("蓝色水面"),))
        info = {"revision": revision, "schema_version": 1, "snapshot": snapshot,
                "stats": {"video_count": 1, "frame_count": 1, "action_count": 0, "linked_count": 0}}
        if embedding:
            info["embedding"] = embedding
            conn.execute("CREATE VIRTUAL TABLE frame_vectors USING vec0(id INTEGER PRIMARY KEY, embedding float[3] distance_metric=cosine)")
            conn.execute("INSERT INTO frame_vectors VALUES (1,?)", (sqlite_vec.serialize_float32(frame_vector),))
        conn.executemany("INSERT INTO info VALUES (?,?)", [(key, json.dumps(value)) for key, value in info.items()])
    (path / "images" / (IMAGE + ".webp")).write_bytes(WEBP)
    return path


def test_round_trip_and_independent_rollback(tmp_path):
    root, first, second = tmp_path / "target", tmp_path / "first", tmp_path / "second"
    root.mkdir()
    story_pointer = root / "current.json"
    story_pointer.write_text(json.dumps({"snapshot": "e" * 24}), encoding="utf-8")
    story_before = story_pointer.read_bytes()
    for source, revision in [(first, FIRST), (second, SECOND)]:
        candidate(source, revision)
        assert seal(source, revision)["ok"]
        assert seal(source, revision) == audit(source)
        archive = source.with_suffix(".zip")
        assert package(source, archive)["archive_size"] == archive.stat().st_size
        assert not install(root, archive)["already_installed"]
        assert install(root, archive)["already_installed"]
        with pytest.raises(FileExistsError):
            package(source, archive)
    assert not (root / "cg" / "current.json").exists()
    assert activate(root, FIRST)["previous"] == ""
    assert rollback(root)["revision"] == ""
    assert rollback(root)["revision"] == FIRST
    assert activate(root, SECOND)["previous"] == FIRST
    assert activate(root, SECOND)["previous"] == FIRST
    assert rollback(root)["revision"] == FIRST
    assert story_pointer.read_bytes() == story_before


def test_audit_rejects_unpublished_files_bad_time_and_tampering(tmp_path):
    source = candidate(tmp_path / "source", FIRST)
    private = source / "credentials.json"
    private.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="未允许"):
        seal(source, FIRST)
    private.unlink()
    with db_connect(source / "cg.db") as conn:
        conn.execute("UPDATE frames SET time_ms=16000")
    with pytest.raises(ValueError, match="超出"):
        seal(source, FIRST)
    with db_connect(source / "cg.db") as conn:
        conn.execute("UPDATE frames SET time_ms=2000")
    seal(source, FIRST)
    image = source / "images" / (IMAGE + ".webp")
    image.write_bytes(WEBP[:-2] + b"xy")
    with pytest.raises(ValueError, match="校验值"):
        audit(source)


def test_zip_rejects_extra_files_and_leaves_valid_install_intact(tmp_path):
    source = candidate(tmp_path / "source", FIRST)
    seal(source, FIRST)
    archive = tmp_path / "first.zip"
    package(source, archive)
    root = tmp_path / "target"
    install(root, archive)
    package_before = audit(root / "cg" / "releases" / FIRST)
    with zipfile.ZipFile(archive, "a") as bundle:
        bundle.writestr("unexpected.txt", "not in the CG package")
    with pytest.raises(ValueError, match="未允许"):
        install(root, archive)
    assert audit(root / "cg" / "releases" / FIRST) == package_before
    assert not (root / "cg" / "current.json").exists()


def test_launch_requires_compatible_vectors_and_audits_bad_vectors(tmp_path):
    runtime = configured_runtime(tmp_path / "target")
    try:
        source = tmp_path / "story.db"
        make_database(source)
        with patch("backend.runtime.embed", return_value=[[1., 0., 0.], [0., 1., 0.]]):
            runtime.build_index(source, job_for(runtime))
        snapshot = runtime.install_snapshot(source)
        embedding = read_info(runtime.active_path()[0], "embedding")
        invalid = candidate(tmp_path / "invalid", FIRST, embedding=embedding, frame_vector=(0., 0., 0.))
        with pytest.raises(ValueError, match="零向量"):
            seal(invalid, FIRST)
        valid = candidate(tmp_path / "valid", SECOND, embedding=embedding, snapshot=snapshot)
        assert seal(valid, SECOND)["semantic_ready"]
        archive = tmp_path / "valid.zip"
        package(valid, archive)
        install(runtime.root, archive)
        assert activate(runtime.root, SECOND)["semantic_ready"]
        other = tmp_path / "other"
        install(other, archive)
        with pytest.raises(ValueError, match="剧情"):
            activate(other, SECOND)
        assert not (other / "cg" / "current.json").exists()
    finally:
        runtime.close()
