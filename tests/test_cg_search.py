"""Evaluate local CG search with a real SQLite index and deterministic vectors."""
import json
from unittest.mock import patch

import pytest
import sqlite_vec
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.cg_search import _features, _ordered_match, _rerank
from backend.data import search_tokens
from backend.embeddings import EmbeddingError
from backend.runtime import db_connect, read_info
from helpers import job_for, make_database, write_json

REVISION = "a" * 24
IMAGE_KEYS = [f"{number:032x}" for number in range(1, 6)]
IMAGE_CONTENT = b"local screenshot fixture"


def test_visual_cues_require_phrases_and_normalize_hair_and_camera():
    assert {"银发", "俯拍", "列车"} <= _features("俯视银色长发少女站在火车旁")
    assert _ordered_match("先举起手然后回头", "少女抬手，随后回首") > 0
    assert _ordered_match("先举起手然后回头", "少女回首，随后抬手") < 0
    assert _ordered_match("先举起手然后回头", "少女抬手回首") == 0


def test_visual_reranking_rewards_local_evidence_without_transferring_people():
    def frame(text, ms, video="v"):
        return (0., dict(video_id=video, time_ms=ms, kind="frame", people="", description=text, similarity=.7))

    ranked = [frame("银发少女", 0), frame("银发少女", 8000), frame("列车驶过", 9000),
              frame("银发少女", 8000, "other"), frame("银甲闪耀，发出光芒，队列等车", 11000)]
    _rerank(ranked, "银发少女旁的火车", True)
    # Scattered characters can refine an existing vector match, but should
    # never outrank the phrase or create a keyword-only hit.
    assert ranked[1][0] > ranked[0][0] == ranked[3][0] > ranked[4][0]
    keyword = [frame("银甲闪耀，发出光芒，队列等车", 0)]
    _rerank(keyword, "银发少女旁的火车", False)
    assert keyword[0][0] == 0
    assert all(not row["people"] for _, row in ranked)


def test_unrelated_prose_does_not_raise_visual_score():
    short = "黑色列车从星空中飞过"
    long = short + "，" + "远处还有很多其他人物和建筑物" * 5
    ranked = [(0., dict(video_id=v, time_ms=0, people="", description=t, similarity=.7))
              for v, t in enumerate((short, long))]
    _rerank(ranked, "星空中飞过的黑色火车", True)
    assert ranked[0][0] > ranked[1][0]


def test_keyword_details_refine_only_phrase_matches():
    ranked = [(0., dict(video_id=v, time_ms=0, people="", description=t, similarity=0.))
              for v, t in enumerate(("少女身披红色斗篷", "少女身披绿色斗篷", "红光照在少年的女伴身上"))]
    _rerank(ranked, "少女披着红斗篷", False)
    assert ranked[0][0] > ranked[1][0] > ranked[2][0] == 0.


def sample_release(runtime, *, vectors=True):
    story_db, snapshot = runtime.active_path()
    root = runtime.root / "cg"
    release = root / "releases" / REVISION
    images = release / "images"
    images.mkdir(parents=True)
    target = {"mission_id": "1", "line_id": "a", "script": "Act1", "snapshot": snapshot}
    frames = [
        (1, "v1", 2000, IMAGE_KEYS[0], "长发男子身后有蓝色水浪", "丹恒 丹恒•饮月", "", json.dumps(target)),
        (2, "v2", 6000, IMAGE_KEYS[1], "丹恒举起右手，黑色短发", "丹恒", "", json.dumps({**target, "script": "WrongAct"})),
        (3, "v3", 1000, IMAGE_KEYS[2], "腾荒抬手召出金色龙影", "丹恒 丹恒•腾荒", "", None),
        (4, "v1", 6500, IMAGE_KEYS[3], "饮月抬手，水流升起", "丹恒 丹恒•饮月", "", json.dumps(target)),
        (5, "v2", 8000, IMAGE_KEYS[4], "丹恒侧身转向镜头", "丹恒", "", None),
    ]
    actions = [
        (1, 4, 5900, 7600, "丹恒•饮月先抬手，随后转身", "丹恒 丹恒•饮月"),
        (2, 5, 7000, 8100, "丹恒先转身，随后抬手", "丹恒"),
    ]
    with db_connect(release / "cg.db") as conn:
        conn.executescript("""
            CREATE TABLE info(key TEXT PRIMARY KEY,value TEXT);
            CREATE TABLE videos(video_id TEXT PRIMARY KEY,filename TEXT,version TEXT,duration_ms INTEGER);
            CREATE TABLE frames(id INTEGER PRIMARY KEY,video_id TEXT,time_ms INTEGER,image_key TEXT,
                description TEXT,people TEXT,caption TEXT,story_target TEXT);
            CREATE TABLE actions(id INTEGER PRIMARY KEY,frame_id INTEGER,start_ms INTEGER,end_ms INTEGER,
                description TEXT,people TEXT);
            CREATE VIRTUAL TABLE frame_fts USING fts5(terms,tokenize='unicode61');
            CREATE VIRTUAL TABLE action_fts USING fts5(terms,tokenize='unicode61');
        """)
        conn.executemany("INSERT INTO videos VALUES (?,?,?,?)", [
            ("v1", "饮月.mkv", "1.3", 15000), ("v2", "丹恒.mkv", "1.0", 10000), ("v3", "腾荒.mp4", "3.6", 12000),
        ])
        conn.executemany("INSERT INTO frames VALUES (?,?,?,?,?,?,?,?)", frames)
        conn.executemany("INSERT INTO actions VALUES (?,?,?,?,?,?)", actions)
        conn.executemany("INSERT INTO frame_fts(rowid,terms) VALUES (?,?)", [
            (row[0], search_tokens(" ".join(row[4:7]))) for row in frames
        ])
        conn.executemany("INSERT INTO action_fts(rowid,terms) VALUES (?,?)", [
            (row[0], search_tokens(" ".join(row[4:6]))) for row in actions
        ])
        info = {"stats": {"video_count": 3, "frame_count": len(frames), "action_count": len(actions)}, "snapshot": snapshot}
        if vectors:
            info["embedding"] = read_info(story_db, "embedding")
            for kind, data in (
                ("frame", [[.2, 1., 0.], [0., 1., 0.], [0., 1., 1.], [.25, 1., 0.], [0., 1., 0.]]),
                ("action", [[1., 0., 0.], [.91, .1, 0.]]),
            ):
                conn.execute(f"CREATE VIRTUAL TABLE {kind}_vectors USING vec0(id INTEGER PRIMARY KEY,embedding float[3] distance_metric=cosine)")
                conn.executemany(f"INSERT INTO {kind}_vectors VALUES (?,?)", [
                    (index, sqlite_vec.serialize_float32(vector)) for index, vector in enumerate(data, 1)
                ])
        conn.executemany("INSERT INTO info VALUES (?,?)", [(key, json.dumps(value)) for key, value in info.items()])
    for key in IMAGE_KEYS + ["f" * 32]:
        (images / (key + ".webp")).write_bytes(IMAGE_CONTENT)
    write_json(root, "current.json", {"revision": REVISION})
    return release / "cg.db"


@pytest.fixture
def cg_app(tmp_path, monkeypatch):
    monkeypatch.setenv("HSR_ADMIN_AUTH", "code")
    monkeypatch.setenv("HSR_ADMIN_CODE", "private-test-admin-code")
    monkeypatch.setenv("HSR_PUBLIC_PREFIX", "/")
    monkeypatch.delenv("HSR_ACCESS_CODE", raising=False)
    monkeypatch.delenv("HSR_EMBEDDING_API_KEY", raising=False)
    app = create_app(tmp_path / "data", mode="server")
    runtime = app.state.runtime
    runtime.settings.update({"embedding": {"model": "BAAI/bge-m3", "dimensions": 0}})
    source = tmp_path / "source.db"
    make_database(source)
    job = job_for(runtime)
    with patch("backend.runtime.embed", return_value=[[1., 0., 0.], [0., 1., 0.]]):
        runtime.build_index(source, job)
    runtime.install_snapshot(source)
    sample_release(runtime)
    yield app
    runtime.close()


def test_cg_status_and_precise_shape_while_recalling_other_forms(cg_app):
    with TestClient(cg_app, base_url="https://story.example") as client:
        assert client.get("/api/v1/status").json()["cg"] == {
            "ready": True, "semantic_ready": True, "revision": REVISION, "video_count": 3, "frame_count": 5,
        }
        result = client.post("/api/v1/cg/search", json={"query": "饮月"}).raise_for_status().json()
        assert result["search_mode"] == "text"
        assert result["results"][0]["video_id"] == "v1"
        assert {item["video_id"] for item in result["results"]} == {"v1", "v2", "v3"}
        general = client.post("/api/v1/cg/search", json={"query": "丹恒"}).raise_for_status().json()
        assert general["total"] == 3
        exact = client.post("/api/v1/cg/search", json={"query": "丹恒·腾荒抬手"}).raise_for_status().json()
        assert exact["results"][0]["video_id"] == "v3"
        assert not client.post("/api/v1/cg/search", json={"query": "紫色烟花"}).json()["results"]
        assert client.post("/api/v1/cg/search", json={"query": " "}).status_code == 400


def test_keyword_action_synonyms_retrieve_without_shared_bigram(cg_app):
    with TestClient(cg_app, base_url="https://story.example") as client:
        for query in ("抬手", "举手"):
            result = client.post("/api/v1/cg/search", json={"query": query}).raise_for_status().json()
            assert result["search_mode"] == "text"
            assert {item["video_id"] for item in result["results"]} == {"v1", "v2", "v3"}
            assert any(hit["time_ms"] == 6000 for item in result["results"] if item["video_id"] == "v2"
                       for hit in item["hits"])


def test_cg_action_vectors_share_query_and_page_after_grouping(cg_app):
    with TestClient(cg_app, base_url="https://story.example") as client:
        payload = {"query": "先抬手然后转身", "query_vector": [1, 0, 0], "limit": 1}
        first = client.post("/api/v1/cg/search", json=payload).raise_for_status().json()
        assert first["search_mode"] == "hybrid"
        result = first["results"][0]
        assert result["video_id"] == "v1"
        assert result["hits"][0]["match_kind"] == "action"
        assert (result["hits"][0]["time_ms"], result["hits"][0]["evidence_start_ms"], result["hits"][0]["evidence_end_ms"]) == (6500, 5900, 7600)
        assert len({hit["image_key"] for hit in result["hits"]}) == len(result["hits"])
        second = client.post("/api/v1/cg/search", json={**payload, "offset": 1, "cg_revision": REVISION}).raise_for_status().json()
        assert second["total"] == first["total"]
        assert second["results"][0]["video_id"] != result["video_id"]
        assert client.post("/api/v1/cg/search", json={**payload, "query_vector": [1, 0]}).status_code == 400
        assert client.post("/api/v1/cg/search", json={**payload, "cg_revision": "b" * 24}).status_code == 409


def test_low_similarity_without_keyword_evidence_is_empty(cg_app):
    with TestClient(cg_app, base_url="https://story.example") as client:
        response = client.post("/api/v1/cg/search", json={"query": "猫咪喝咖啡", "query_vector": [-1, -1, 0]})
        assert response.raise_for_status().json()["results"] == []


def test_cg_filters_scope_before_ranking_and_pin_the_timeline(cg_app):
    with TestClient(cg_app, base_url="https://story.example") as client:
        options = client.get("/api/v1/cg/filters").raise_for_status().json()
        assert options["versions"] == ["3.6", "1.3", "1.0"]
        assert "丹恒•饮月" in options["characters"]
        assert options["missions"] == [{"mission_id": "1", "mission_name": "任务"}]
        with patch("backend.runtime.embed") as embed:
            browse = client.post("/api/v1/cg/search", json={"mission_id": "1", "character": "丹恒"},
                                 headers={"X-Embedding-Key": "unused"}).raise_for_status().json()
            embed.assert_not_called()
        assert browse["total"] == 1
        assert [h["time_ms"] for h in browse["results"][0]["hits"]] == [2000, 6500]
        alias = client.post("/api/v1/cg/search", json={"character": "饮月"}).raise_for_status().json()
        assert [r["video_id"] for r in alias["results"]] == ["v1"]
        for extra in [{}, {"query_vector": [1, 0, 0]}]:
            data = client.post("/api/v1/cg/search", json={
                "query": "转身", "character": "丹恒·饮月", "version": "1.3", **extra,
            }).raise_for_status().json()
            assert [r["video_id"] for r in data["results"]] == ["v1"]
        assert client.post("/api/v1/cg/search", json={"mission_id": "1", "snapshot": "e"*24}).status_code == 409
        url = "/api/v1/cg/frames/v1"
        result = client.get(url, params={"snapshot": options["snapshot"], "cg_revision": REVISION}).json()
        assert [f["time_ms"] for f in result["frames"]] == [2000, 6500]
        assert result["frames"][0]["people"] == ["丹恒", "丹恒•饮月"]
        assert result["frames"][0]["story_target"]["line_id"] == "a"
        assert client.get(url, params={"cg_revision": "e"*24}).status_code == 409
        assert client.get(url, params={"snapshot": "e"*24}).status_code == 409
        assert client.get("/api/v1/cg/frames/unknown").status_code == 404


def test_cg_proxy_reuses_vector_only_for_same_visitor_pagination(cg_app):
    with TestClient(cg_app, base_url="https://story.example") as client, patch(
        "backend.runtime.embed", return_value=[[1., 0., 0.]]
    ) as provider:
        for key, offset in [("one", 0), ("one", 1), ("two", 1)]:
            client.post("/api/v1/cg/search", json={"query": "转身", "limit": 1, "offset": offset},
                        headers={"X-Embedding-Key": key}).raise_for_status()
        assert provider.call_count == 2


def test_clip_window_uses_true_action_bounds_and_all_representatives():
    from backend.cg_tools import _clip_metrics
    case = dict(video_id="b", keys=["f", "g"], start_ms=9000, end_ms=21000)
    times = {("b", "f"): 10000, ("b", "g"): 20000}
    rows = [{"video_id": "a"}] * 5 + [{"video_id": "b", "hits": [{"time_ms": 34000}, {"time_ms": 30000}]}]
    assert _clip_metrics(rows, case, times) == dict(video_rank=6, distance_ms=10000, near5=False, near10=True)
    rows[-1]["hits"][1]["time_ms"] += 1
    assert not _clip_metrics(rows, case, times)["near10"]


def test_cg_story_links_and_allowlisted_images(cg_app):
    with TestClient(cg_app, base_url="https://story.example") as client:
        result = client.post("/api/v1/cg/search", json={"query": "蓝色水浪"}).raise_for_status().json()
        hit = result["results"][0]["hits"][0]
        assert hit["time_ms"] == 2000 and hit["story_target"]["line_id"] == "a"
        assert hit["story_target"]["mission_name"] == "任务"
        assert hit["story_target"]["snapshot"] == result["snapshot"]
        stale = client.post("/api/v1/cg/search", json={"query": "蓝色水浪", "snapshot": "c" * 24}).raise_for_status().json()
        assert stale["results"][0]["hits"][0]["story_target"] is None
        wrong = client.post("/api/v1/cg/search", json={"query": "黑色短发"}).raise_for_status().json()
        assert wrong["results"][0]["hits"][0]["story_target"] is None
        url = f"/api/v1/cg/images/{REVISION}/{hit['image_key']}"
        response = client.get(url).raise_for_status()
        assert response.content == IMAGE_CONTENT and response.headers["content-type"] == "image/webp"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert client.get(f"/api/v1/cg/images/{REVISION}/" + "f" * 32).status_code == 404
        assert client.get(url, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403


def test_cg_default_proxy_and_fallback_do_not_echo_key(cg_app):
    with TestClient(cg_app, base_url="https://story.example") as client:
        headers = {"X-Embedding-Key": "visitor-secret"}
        with patch("backend.runtime.embed", return_value=[[1., 0., 0.]]) as provider:
            response = client.post("/api/v1/cg/search", json={"query": "转身"}, headers=headers).raise_for_status()
            assert response.json()["search_mode"] == "hybrid"
            provider.assert_called_once()
            assert provider.call_args.args[1]["embedding"]["base_url"] == "https://api.siliconflow.cn/v1"
            assert provider.call_args.args[2] == "visitor-secret"
        with patch("backend.runtime.embed", side_effect=EmbeddingError("visitor-secret")):
            response = client.post("/api/v1/cg/search", json={"query": "转身"}, headers=headers).raise_for_status()
            assert response.json()["search_mode"] == "text" and "关键词" in response.json()["notice"]
            assert "visitor-secret" not in response.text
            assert response.headers["cache-control"] == "no-store"


def test_cg_private_reader_and_missing_release(tmp_path, monkeypatch):
    monkeypatch.setenv("HSR_ADMIN_AUTH", "code")
    monkeypatch.setenv("HSR_ACCESS_CODE", "reader-code")
    monkeypatch.setenv("HSR_ADMIN_CODE", "private-test-admin-code")
    app = create_app(tmp_path / "data", mode="server")
    with TestClient(app, base_url="https://story.example") as client:
        assert client.post("/api/v1/cg/search", json={"query": "饮月"}).status_code == 401
        assert client.get(f"/api/v1/cg/images/{REVISION}/{IMAGE_KEYS[0]}").status_code == 401
        assert not client.get("/api/v1/status").json()["cg"]["ready"]
        assert client.post("/api/v1/auth/login", json={"code": "reader-code"}).status_code == 200
        assert client.post("/api/v1/cg/search", json={"query": "饮月"}).status_code == 503


def test_cg_incompatible_embedding_falls_back_to_keywords(cg_app):
    runtime = cg_app.state.runtime
    runtime.settings.update({"embedding": {"query_prefix": "incompatible: "}})
    with TestClient(cg_app, base_url="https://story.example") as client:
        status = client.get("/api/v1/status").raise_for_status().json()["cg"]
        assert status["ready"] and not status["semantic_ready"]
        data = client.post("/api/v1/cg/search", json={"query": "饮月", "query_vector": [1, 0, 0]}).raise_for_status().json()
        assert data["search_mode"] == "text" and data["results"]

def test_representatives_preserve_other_moments_and_semantic_alternative():
    from backend.cg_search import _representatives

    def frame(id_, ms, similarity):
        return {"time_ms": ms, "frame_id": id_, "similarity": similarity, "description": f"画面{id_}", "people": ""}

    rows = [frame(1, 100, .83), frame(2, 180, .82), frame(3, 230, .81), frame(4, 1900, .71),
            frame(5, 4100, .63), frame(6, 5100, .79)]
    assert [r["frame_id"] for r in _representatives(rows)] == [1, 6, 4]
    assert [r["frame_id"] for r in _representatives(rows[:2])] == [1, 2]

