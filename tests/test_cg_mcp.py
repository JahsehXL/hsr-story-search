import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel

from backend import public_mcp
from test_public_mcp import call, init, rpc, public

VIDEO = "a" * 64
REV = "b" * 24
SNAP = "c" * 24
IMAGE = "d" * 32


class CgRequest(BaseModel):
    query: str
    character: str
    version: str
    mission_id: str
    cg_revision: str | None
    snapshot: str | None
    limit: int
    offset: int


@pytest.fixture
def cg_mcp(tmp_path, monkeypatch):
    app = FastAPI()
    runtime = SimpleNamespace(root=tmp_path)
    calls = []
    limited = lambda name, cap: calls.append(("limit", name))
    target = dict(snapshot=SNAP, mission_id="100", line_id="l3", script="story.json",
                  mission_name="测试", location="context")
    frames = [dict(image_key=IMAGE, time_ms=1000, description="举起灯笼", people=["星"],
                   caption="", story_target=target, match_kind="frame",
                   evidence_start_ms=None, evidence_end_ms=None),
              dict(image_key="e" * 32, time_ms=3000, description="转身", people=["星"],
                   caption="", story_target=None, match_kind="frame",
                   evidence_start_ms=None, evidence_end_ms=None)]
    def cg_search(payload, request, user, text_only):
        calls.append(("search", text_only, payload.model_dump()))
        return dict(cg_revision=REV, snapshot=SNAP, total=1, truncated=False, search_mode="text",
                    results=[dict(video_id=VIDEO, filename="cg.mkv", version="1.0", hits=frames[:1])])
    def cg_frames(video_id, *, cg_revision, snapshot, user):
        limited("mission:" + user["id"], 10)
        if video_id != VIDEO:
            raise HTTPException(404, "不存在")
        if cg_revision not in (None, REV) or snapshot not in (None, SNAP):
            raise HTTPException(409, "索引版本已更新")
        return dict(cg_revision=REV, snapshot=SNAP, video_id=VIDEO, filename="cg.mkv",
                    version="1.0", duration_ms=5000, frames=frames)
    def context(mission_id, **kwargs):
        return dict(mission={"id": mission_id}, anchor_missing=False, lines=[{"id": kwargs["line_id"]}])
    image = tmp_path / "frame.webp"
    image.write_bytes(b"RIFF" + bytes(4) + b"WEBPtest")
    monkeypatch.setattr(public_mcp.cg, "active_release", lambda root: SimpleNamespace(revision=REV))
    monkeypatch.setattr(public_mcp.cg, "published_image", lambda release, image_key: image)
    transport = public_mcp.register_mcp(
        app, runtime, "https://story.example/", lambda *a: None, limited, lambda: 10,
        None, context, None, None, None, None,
        cg_search_fn=cg_search, cg_search_model=CgRequest, cg_frames_fn=cg_frames,
    )
    @asynccontextmanager
    async def lifespan(app):
        async with transport.router.lifespan_context(transport):
            yield
    app.router.lifespan_context = lifespan
    with TestClient(app, base_url="https://story.example") as client:
        init(client)
        yield client, calls


def test_cg_search_is_local_and_supports_story_reverse_lookup(cg_mcp):
    c, calls = cg_mcp
    info = rpc(c, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "1.0"}}).json()["result"]
    assert "search_cg" in info["instructions"] and "get_cg_context 查看附近镜头" in info["instructions"]
    result = call(c, "search_cg", query="", mission_id="100", snapshot=SNAP, limit=20)
    assert result["search_mode"] == "text"
    assert result["results"][0]["hits"][0]["image_url"] == f"https://story.example/api/v1/cg/images/{REV}/{IMAGE}"
    assert calls[-1][0:2] == ("search", True)
    assert calls[-1][2]["mission_id"] == "100"
    assert calls[-1][2]["limit"] == 20


def test_cg_frames_return_images_and_story(cg_mcp):
    c, calls = cg_mcp
    result = call(c, "get_cg_context", video_id=VIDEO, time_ms=1000, before_ms=100, after_ms=100)
    assert len(result["frames"]) == 1
    assert result["frames"][0]["offset"] == 0
    response = rpc(c, "tools/call", {"name": "get_cg_frames", "arguments": {
        "video_id": VIDEO, "include_images": True, "limit": 1, "cg_revision": REV}}).json()["result"]
    assert not response.get("isError"), response
    assert [x["type"] for x in response["content"]] == ["text", "image"]
    assert response["content"][1]["mimeType"] == "image/webp"
    metadata = json.loads(response["content"][0]["text"])
    assert metadata["next_offset"] == 1
    response = rpc(c, "tools/call", {"name": "get_cg_frames", "arguments": {
        "video_id": VIDEO, "image_key": "e"*32, "include_images": True}}).json()["result"]
    metadata = json.loads(response["content"][0]["text"])
    assert metadata["frames"][0]["offset"] == 1
    assert metadata["next_offset"] is None
    story = call(c, "get_cg_story", video_id=VIDEO, image_key=IMAGE, snapshot=SNAP)
    assert story["context"]["lines"][0]["id"] == "l3"
    assert story["story_target"]["location"] == "context"
    assert call(c, "get_cg_story", video_id=VIDEO, image_key="e" * 32)["story_target"] is None
    assert any(row[0] == "limit" for row in calls)


def test_cg_tools_reject_bad_identity_and_stale_revision(cg_mcp):
    c, _ = cg_mcp
    for name, args in [
        ("get_cg_frames", {"video_id": "../x"}),
        ("get_cg_frames", {"video_id": VIDEO, "cg_revision": "f"*24}),
        ("get_cg_story", {"video_id": VIDEO, "image_key": "f"*32}),
        ("get_cg_frames", {"video_id": VIDEO, "image_key": "f"*32}),
        ("get_cg_frames", {"video_id": VIDEO, "image_key": IMAGE, "offset": 1}),
    ]:
        result = rpc(c, "tools/call", {"name": name, "arguments": args}).json()["result"]
        assert result.get("isError")


def test_real_public_server_cg_tools_use_active_release(public, tmp_path, monkeypatch):
    from test_cg_release import candidate, FIRST, IMAGE as REAL_IMAGE, VIDEO as REAL_VIDEO
    from backend.runtime import db_connect

    client = public
    runtime = client.app.state.runtime
    story, snap = runtime.active_path()
    with db_connect(story, readonly=True) as db:
        line = db.execute("SELECT mission_id,script FROM lines WHERE id='l3'").fetchone()
    target = dict(snapshot=snap, mission_id=line["mission_id"], line_id="l3", script=line["script"],
                  location="context")
    path = runtime.root / "cg" / "releases" / FIRST
    candidate(path, FIRST, snapshot=snap)
    with db_connect(path / "cg.db") as db:
        db.execute("UPDATE frames SET story_target=?,people='星'", (json.dumps(target),))
        stats = json.loads(db.execute("SELECT value FROM info WHERE key='stats'").fetchone()[0])
        stats["linked_count"] = 1
        db.execute("UPDATE info SET value=? WHERE key='stats'", (json.dumps(stats),))
    (runtime.root / "cg" / "current.json").write_text(json.dumps({"revision": FIRST}), encoding="utf8")
    monkeypatch.setattr(runtime, "embed_query", lambda *args: pytest.fail("MCP requested a paid embedding"))
    init(client)
    search = call(client, "search_cg", query="蓝色水面")
    assert search["search_mode"] == "text"
    assert search["results"][0]["video_id"] == REAL_VIDEO
    reverse = call(client, "search_cg", mission_id=line["mission_id"])
    assert reverse["results"][0]["video_id"] == REAL_VIDEO
    frames = call(client, "get_cg_frames", video_id=REAL_VIDEO)
    assert frames["frames"][0]["people"] == ["星"]
    context = call(client, "get_cg_story", video_id=REAL_VIDEO, image_key=REAL_IMAGE)
    assert context["context"]["anchor_line_id"] == "l3"


@pytest.mark.parametrize("tool,query", [("search_story", "列车"), ("search_cg", "丹恒")])
def test_mcp_visitor_embeddings_only(tmp_path, monkeypatch, caplog, tool, query):
    from unittest.mock import patch
    from backend.app import create_app
    from helpers import make_database, job_for
    from test_cg_search import sample_release

    monkeypatch.setenv("HSR_PUBLIC_ORIGIN", "https://story.example")
    monkeypatch.setenv("HSR_PUBLIC_PREFIX", "/")
    monkeypatch.setenv("HSR_ADMIN_AUTH", "code")
    monkeypatch.setenv("HSR_ADMIN_CODE", "isolated-test-admin")
    monkeypatch.delenv("HSR_ACCESS_CODE", raising=False)
    app = create_app(tmp_path / "data", mode="server")
    runtime = app.state.runtime
    runtime.settings.update({"embedding": {"api_key": "owner-sentinel"}})
    source = tmp_path / "source.db"
    make_database(source)
    with patch("backend.runtime.embed", return_value=[[1., 0., 0.], [0., 1., 0.]]):
        runtime.build_index(source, job_for(runtime))
    runtime.install_snapshot(source)
    sample_release(runtime)
    usage_before = runtime.usage.copy()
    header = "X-HSR-Embedding-Key"
    with TestClient(app, base_url="https://story.example") as c, patch("backend.runtime.embed") as provider:
        provider.return_value = [[1., 0., 0.]]
        init(c)
        assert call(c, tool, query=query)["search_mode"] == "text"
        assert c.post("/api/v1/cg/search", json={"query": "丹恒"}).json()["search_mode"] == "text"
        provider.assert_not_called()
        c.headers[header] = "visitor-sentinel"
        assert call(c, tool, query=query, mode="text")["search_mode"] == "text"
        assert call(c, "search_cg", character="丹恒")["search_mode"] == "text"
        assert call(c, tool, query=query, query_vector=[1., 0., 0.])["search_mode"] == "hybrid"
        provider.assert_not_called()
        result = call(c, tool, query=query, limit=1)
        assert result["search_mode"] == "hybrid" and result["results"]
        assert call(c, tool, query=query, offset=1)["search_mode"] == "hybrid"
        provider.assert_called_once()
        assert provider.call_args.args[1]["embedding"]["base_url"] == "https://api.siliconflow.cn/v1"
        assert provider.call_args.args[2] == "visitor-sentinel"
        c.headers[header] = "other-sentinel"
        provider.side_effect = RuntimeError("provider echoed other-sentinel")
        failed = call(c, tool, query=query, offset=1)
        assert failed["search_mode"] == "text" and failed["notice"] and "notice_code" not in failed
        assert provider.call_count == 2 and provider.call_args.args[2] == "other-sentinel"
        from backend.embeddings import EmbeddingError
        c.headers[header] = "sk-legacy-sentinel"
        provider.side_effect = EmbeddingError("Token is invalid", status_code=401)
        legacy_failed = call(c, tool, query=query, offset=1)
        assert legacy_failed["search_mode"] == "text"
        assert legacy_failed["notice_code"] == "siliconflow_key_invalid"
        assert "2027-01-01" in legacy_failed["notice"]
        assert "sk-" in legacy_failed["notice"]
        assert "https://cloud.siliconflow.cn/me/account/ak" in legacy_failed["notice"]
        assert "X-HSR-Embedding-Key" in legacy_failed["notice"]
        assert "legacy-sentinel" not in legacy_failed["notice"]
        del c.headers[header]
        c.post("/api/v1/auth/login", json={"admin": True, "code": "isolated-test-admin"}).raise_for_status()
        assert call(c, tool, query=query)["search_mode"] == "text"
        assert call(c, tool, query=query, query_vector=[1., 0., 0.])["search_mode"] == "hybrid"
        assert provider.call_count == 3
        assert runtime.usage == usage_before and not runtime.query_cache
        assert "sentinel" not in str([result, failed, legacy_failed]) + caplog.text
        assert b"sentinel" not in (runtime.root / "mcp-usage.sqlite3").read_bytes()
