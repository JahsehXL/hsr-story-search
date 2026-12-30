import json
import sqlite3
from contextlib import closing
import pytest
from fastapi.testclient import TestClient
from backend.app import create_app
from backend.data import open_db
from test_ai_friendly import make_rich_database


@pytest.fixture
def public(tmp_path, monkeypatch):
    monkeypatch.setenv("HSR_ADMIN_AUTH", "code")
    monkeypatch.setenv("HSR_ADMIN_CODE", "isolated-test-admin")
    monkeypatch.delenv("HSR_ACCESS_CODE", raising=False)
    monkeypatch.setenv("HSR_PUBLIC_PREFIX", "/tools/hsr/")
    monkeypatch.setenv("HSR_PUBLIC_ORIGIN", "https://story.example")
    app = create_app(tmp_path / "data", mode="server")
    make_rich_database(tmp_path / "first.db")
    app.state.runtime.install_snapshot(tmp_path / "first.db")
    with TestClient(app, base_url="https://story.example") as client:
        yield client


def rpc(c, method, params=None, num=1):
    data = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if num is not None:
        data["id"] = num
    return c.post("/mcp", json=data)


def init(c):
    c.headers["accept"] = "application/json, text/event-stream"
    r = rpc(
        c,
        "initialize",
        {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "Claude Code", "version": "1.2.3"},
        },
    )
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    assert result["capabilities"]["tools"] is not None
    assert "安全输入框" in result["instructions"] and "X-HSR-Embedding-Key" in result["instructions"]
    assert "mode=text" in result["instructions"] and "search_cg" in result["instructions"]
    c.headers["mcp-session-id"] = r.headers["mcp-session-id"]
    c.headers["mcp-protocol-version"] = result["protocolVersion"]
    assert rpc(c, "notifications/initialized", num=None).status_code == 202


def call(c, name, **arguments):
    r = rpc(c, "tools/call", {"name": name, "arguments": arguments})
    assert r.status_code == 200, r.text
    value = r.json()["result"]
    assert not value.get("isError"), value
    return json.loads(value["content"][0]["text"])


def test_mcp_tools(public, tmp_path):
    c = public
    guide = c.get("/mcp-guide")
    assert guide.status_code == 200
    assert c.get("/api/v1/status").json()["mcp_enabled"] is True
    for page in (guide.text, c.get("/llms.txt").text):
        assert all(field in page for field in ("X-HSR-Embedding-Key", "query_vector", "search_mode", "mode=text", "安全输入框"))
    assert "AI 接入" in guide.text and "不长期保存密钥" in guide.text
    assert "default-src 'none'" in guide.headers["content-security-policy"]
    assert 'rel="canonical"' in guide.text
    assert c.get("/browse/").status_code == 200
    robots = c.get("/robots.txt").text
    assert "sitemap.xml" in robots and "Disallow: /tools/hsr/mcp$" in robots
    init(c)
    tools = rpc(c, "tools/list").json()["result"]["tools"]
    assert {x["name"] for x in tools} == {
        "get_catalog",
        "get_mission",
        "search_story",
        "get_context",
        "search_character",
        "get_random_dialogue",
        "search_cg",
        "get_cg_context",
        "get_cg_frames",
        "get_cg_story",
    }
    assert all(t["annotations"]["readOnlyHint"] for t in tools)
    for tool in tools:
        if tool["name"] in {"search_story", "search_cg"}:
            fields = tool["inputSchema"]["properties"]
            assert fields["mode"]["default"] == "auto" and "query_vector" in fields
            assert not ({"key", "api_key", "visitor_key"} & fields.keys())
    result = call(c, "search_story", query="生命因何而沉睡")
    assert result["results"][0]["share_url"].startswith("https://story.example/tools/hsr/m/100")
    assert call(c, "get_context", mission_id="100", line_id="l3")["anchor_line_id"] == "l3"
    assert call(c, "get_mission", mission_id="100", limit=2)["next_offset"] == 2
    assert call(c, "get_catalog")["snapshot"] == result["snapshot"]
    assert "流萤" in call(c, "search_character", query="流萤")["characters"]
    assert call(c, "get_random_dialogue")["results"]
    assert rpc(
        c, "tools/call", {"name": "get_mission", "arguments": {"mission_id": "100", "limit": 99}}
    ).json()["result"]["isError"]
    with closing(sqlite3.connect(tmp_path / "data/mcp-usage.sqlite3")) as db:
        rows = db.execute("SELECT tool,client,status FROM calls ORDER BY id").fetchall()
        assert len(rows) == 7 and rows[0][1] == "Claude Code 1.2.3", rows
        assert [r[2] for r in rows] == ["ok"] * 6 + ["error"], rows
        assert "生命" not in str(rows)
    make_rich_database(tmp_path / "second.db")
    with open_db(tmp_path / "second.db", readonly=False) as db:
        db.execute("UPDATE missions SET name='切换后' WHERE id='100'")
        db.commit()
    new = c.app.state.runtime.install_snapshot(tmp_path / "second.db")
    assert new != result["snapshot"]
    assert call(c, "get_mission", mission_id="100")["mission"]["name"] == "切换后"
    assert "切换后" in c.get("/browse/mission/100").text
    assert (
        call(c, "get_mission", mission_id="100", snapshot=result["snapshot"])["mission"]["name"] != "切换后"
    )


def test_security(public):
    assert public.get("/mcp").status_code == 405
    assert public.post("/mcp", headers={"Origin": "https://untrusted.example"}, json={}).status_code == 403
    assert public.post("/mcp", content=b"x" * 33000).status_code == 413
    assert public.post("/mcp", content=b"bad").status_code == 400
    assert public.get("/api/v1/admin/diagnostics").status_code in (401, 403)


def test_private_server_has_no_public_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("HSR_ADMIN_AUTH", "code")
    monkeypatch.setenv("HSR_ADMIN_CODE", "private-instance-code")
    monkeypatch.setenv("HSR_ACCESS_CODE", "private-reader-code")
    monkeypatch.setenv("HSR_PUBLIC_ORIGIN", "https://story.example")
    with TestClient(create_app(tmp_path / "locked", mode="server"), base_url="https://story.example") as c:
        assert c.post("/mcp", json={}).status_code in (404, 405)
        for path in ("/browse/", "/sitemap.xml", "/mcp-guide"):
            assert c.get(path).status_code == 404


def test_mcp_quota_and_no_query_storage(public, tmp_path):
    public.app.state.runtime.settings.value["limits"]["search_per_minute"] = 1
    init(public)
    call(public, "search_story", query="生命因何而沉睡")
    response = rpc(
        public, "tools/call", {"name": "search_story", "arguments": {"query": "private_test_query"}}
    )
    assert response.json()["result"]["isError"]
    path = tmp_path / "data/mcp-usage.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT status FROM calls ORDER BY id DESC LIMIT 1").fetchone()[0] == "limited"
    assert b"private_test_query" not in path.read_bytes()


def test_mcp_world_aliases_inline_context_tool_errors_and_client_labels(public):
    from backend.public_mcp import client_label, resolve_mission_type, resolve_world

    assert client_label("claude-ai", "1.0.0") == "Claude 网页/App 1.0.0"
    assert client_label("Claude Desktop", "0.9.1") == "Claude Desktop 0.9.1"
    assert client_label("openai-mcp") == "ChatGPT"
    assert client_label("deepseek-agent") == "DeepSeek"
    worlds = ["雅利洛-Ⅵ", "仙舟「罗浮」", "空间站「黑塔」", "匹诺康尼"]
    assert resolve_world("雅利洛-VI", worlds) == "雅利洛-Ⅵ"
    assert resolve_world("贝洛伯格", worlds) == "雅利洛-Ⅵ"
    assert resolve_world("罗浮", worlds) == "仙舟「罗浮」"
    assert resolve_world("黑塔空间站", worlds) == "空间站「黑塔」"
    assert resolve_mission_type("开拓续闻", ["开拓任务", "Gap"]) == "Gap"

    init(public)
    with_ctx = call(public, "search_story", query="生命因何而沉睡", context=1, limit=2)
    assert [x["id"] for x in with_ctx["results"][0]["context"]] == ["l2", "l3", "l4"]
    assert "???" not in call(public, "get_catalog")["characters"]

    bad_world = rpc(public, "tools/call", {"name": "search_story", "arguments": {"query": "流萤", "world": "不存在世界"}}).json()["result"]
    assert bad_world["isError"] and "可选世界" in bad_world["content"][0]["text"]

    bad_mission = rpc(public, "tools/call", {"name": "get_mission", "arguments": {"mission_id": "中文任务名"}}).json()["result"]
    assert bad_mission["isError"] and "search_story" in bad_mission["content"][0]["text"]

    bad_line = rpc(public, "tools/call", {"name": "get_context", "arguments": {"mission_id": "100", "line_id": "missing"}}).json()["result"]
    assert bad_line["isError"] and "line_id" in bad_line["content"][0]["text"]


def test_usage_privacy_and_links(public, tmp_path):
    c=public
    page=c.get('/browse/mission/100')
    assert page.status_code == 200 and 'rel="nofollow"' in page.text and 'line=l3' in page.text
    init(c)
    call(c, "search_story", query="生命因何而沉睡")
    call(c, "search_story", query="qwertymissing987")
    call(c, "search_character", query="流萤")
    with closing(sqlite3.connect(tmp_path / "data/mcp-usage.sqlite3")) as db:
        rows=db.execute("SELECT session,session_source,search_hit,search_facet FROM calls ORDER BY id").fetchall()
        assert len(rows)==3 and len({r[0] for r in rows})==1 and len(rows[0][0])==32
        assert [r[2] for r in rows]==[1,0,1]
        assert rows[2][3]=="角色 · 流萤"
        assert 'qwerty' not in str(rows) and '生命' not in str(rows)


def test_line_shares_span_scripts_and_report_provisional_order(public):
    path, _ = public.app.state.runtime.active_path()
    with open_db(path, readonly=False) as db:
        db.execute("UPDATE lines SET script='Act2' WHERE id IN ('l4','l5')")
        db.execute("INSERT INTO script_order VALUES ('100','Act1',1,'provisional_48')")
        db.commit()
    url = "/m/100?line=l3&script=Act1&before=1&after=1"
    preview = public.get(url).text
    assert "一段旁白文本" in preview and "场景顺序暂定" in preview
    assert "场景顺序暂定" in public.get(url + "&format=markdown").text
    assert "场景顺序暂定" in public.get("/browse/mission/100").text
    filtered = public.get("/api/v1/missions/100/context?script=Act1&line_id=l3").json()
    assert filtered["total_lines"] == 3
    assert "order_notice" not in public.get("/api/v1/missions/xss").json()["mission"]
    params = {"q": "生命因何而沉睡", "context": 1}
    for fmt in ("markdown", "html", "json"):
        response = public.get("/api/v1/search", params={**params, "format": fmt})
        assert "场景顺序暂定" in response.text
    init(public)
    notice = filtered["mission"]["order_notice"]
    hit = call(public, "search_story", query=params["q"], context=1)["results"][0]
    assert hit["order_notice"] == notice
    assert call(public, "get_context", mission_id="100", line_id="l3")["mission"]["order_notice"] == notice
    assert call(public, "get_mission", mission_id="100")["mission"]["order_notice"] == notice
