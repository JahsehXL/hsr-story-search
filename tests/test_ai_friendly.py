import json
from fastapi.testclient import TestClient
import pytest

from backend.app import create_app
from backend.data import create_schema, open_db
from helpers import make_database


def make_rich_database(path):
    """Dataset with multiple lines, rich text markup, player options, and XSS payloads."""
    with open_db(path, readonly=False) as connection:
        create_schema(connection)
        connection.executescript("""
        INSERT INTO info VALUES('schema_version','1');
        INSERT INTO missions VALUES('100','生命因何而沉睡','匹诺康尼序章','匹诺康尼','Main','2.0','official','verified');
        INSERT INTO missions VALUES('xss','测试<script>alert(1)</script>','章节','空间站','Branch','','','unknown');
        INSERT INTO chunks VALUES(1,'l1','100','Act1',0,'','第一句 回到列车','第一句 回到列车','l1','["l1","l2","l3","l4","l5"]');
        INSERT INTO lines VALUES('l1','100','Act1',0,0,'1','三月七','第一句普通台词','第一句普通台词','dialogue','','',1);
        INSERT INTO lines VALUES('l2','100','Act1',0,1,'2','{NICKNAME}','我想问{RUBY_B#梦想}黄金的时刻{RUBY_E#}是什么？','我想问黄金的时刻是什么','option','','br1',1);
        INSERT INTO lines VALUES('l3','100','Act1',0,2,'3','流萤','<color=#ff0>生命因何而沉睡</color>？因为{F#她}{M#他}终将醒来。','生命因何而沉睡 因为她他终将醒来','dialogue','br1','',1);
        INSERT INTO lines VALUES('l4','100','Act1',0,3,'4','','一段旁白文本\\n第二行','一段旁白文本 第二行','dialogue','','',1);
        INSERT INTO lines VALUES('l5','100','Act1',0,4,'5','瓦尔特','最后一句收尾台词','最后一句收尾台词','dialogue','','',1);
        INSERT INTO lines VALUES('x1','xss','Act2',0,0,'1','<b>黑客</b>','<img src=x onerror=alert(1)>','测试','dialogue','','',NULL);
        INSERT INTO chunk_lines VALUES(1,'l1'),(1,'l2'),(1,'l3'),(1,'l4'),(1,'l5');
        """)


@pytest.fixture
def rich_public_app(tmp_path, monkeypatch):
    monkeypatch.setenv("HSR_ADMIN_AUTH", "code")
    monkeypatch.setenv("HSR_ADMIN_CODE", "private-test-admin-code")
    monkeypatch.delenv("HSR_ACCESS_CODE", raising=False)
    monkeypatch.setenv("HSR_PUBLIC_PREFIX", "/")
    app = create_app(tmp_path / "data", mode="server")
    source = tmp_path / "rich.db"
    make_rich_database(source)
    app.state.runtime.install_snapshot(source)
    yield app
    app.state.runtime.close()


def test_discovery_endpoints_and_openapi_isolation(rich_public_app):
    with TestClient(rich_public_app, base_url="https://story.example") as client:
        llms = client.get("/llms.txt")
        assert llms.status_code == 200
        assert "text/plain" in llms.headers["content-type"]
        assert llms.headers["cache-control"] == "public, max-age=300"
        assert "mode=text" in llms.text
        assert "BAAI/bge-m3" in llms.text
        assert "api.siliconflow.cn" in llms.text
        assert "X-HSR-Embedding-Key" in llms.text
        assert "X-Embedding-Key" in llms.text
        assert "query_vector" in llms.text
        assert "60 次/分钟" in llms.text
        assert "120 次/分钟" in llms.text
        assert "/api/v1/search" in llms.text
        assert "/api/v1/cg/search" in llms.text
        assert "/api/v1/cg/frames/{video_id}" in llms.text
        assert "/api/v1/cg/images/{cg_revision}/{image_key}" in llms.text
        assert "/api/v1/missions/{mission_id}/context" in llms.text
        assert "/m/{mission_id}" in llms.text

        robots = client.get("/robots.txt")
        assert robots.status_code == 200
        assert robots.headers["cache-control"] == "public, max-age=300"
        assert "Disallow: /api/v1/admin/" in robots.text
        assert "Disallow: /api/v1/auth/" in robots.text
        assert "Disallow: /api/v1/feedback" in robots.text
        assert "User-agent: CCBot" in robots.text
        assert "llms.txt" in robots.text

        spec_res = client.get("/api/v1/openapi.json")
        assert spec_res.status_code == 200
        assert spec_res.headers["cache-control"] == "public, max-age=300"
        spec = spec_res.json()
        paths = set(spec["paths"])
        assert "/api/v1/search" in paths
        assert "get" in spec["paths"]["/api/v1/search"]
        assert "post" in spec["paths"]["/api/v1/search"]
        assert "/api/v1/missions/{identifier}/context" in paths
        assert "/m/{identifier}" in paths
        assert not any("/admin" in path or "/auth" in path or "/feedback" in path for path in paths)
        schemas = set(spec.get("components", {}).get("schemas", {}))
        assert not (schemas & {"Login", "Bootstrap", "MissionUpdate", "UploadStart", "AnnouncementUpdate"})


def test_get_search_json_markdown_and_caching(rich_public_app):
    _, snapshot = rich_public_app.state.runtime.active_path()
    with TestClient(rich_public_app, base_url="https://story.example") as client:
        res = client.get("/api/v1/search", params={"q": "生命因何而沉睡", "character": "流萤", "limit": 10})
        assert res.status_code == 200
        assert res.headers["cache-control"] == "public, max-age=120"
        assert "Accept" in res.headers.get("vary", "")
        data = res.json()
        assert data["search_mode"] == "text"
        assert data["total"] == 1
        assert data["results"][0]["mission_id"] == "100"
        assert data["results"][0]["line_id"] == "l3"

        alias_res = client.get("/api/v1/search", params={"query": "生命因何而沉睡", "snapshot": snapshot})
        assert alias_res.status_code == 200
        assert alias_res.headers["cache-control"] == "public, max-age=3600"

        md = client.get("/api/v1/search", params={"q": "生命因何而沉睡", "format": "markdown"})
        assert md.status_code == 200
        assert md.headers["content-type"].startswith("text/markdown")
        assert "生命因何而沉睡" in md.text
        assert "/api/v1/missions/100/context" in md.text
        assert "/m/100" in md.text

        negotiated = client.get("/api/v1/search", params={"q": "生命因何而沉睡"}, headers={"Accept": "text/markdown"})
        assert negotiated.status_code == 200
        assert negotiated.headers["content-type"].startswith("text/markdown")

        degraded = client.get("/api/v1/search", params={"q": "生命因何而沉睡", "mode": "hybrid"})
        assert degraded.status_code == 200
        assert degraded.headers["cache-control"] == "no-store"


def test_mission_context_window_cleaning_and_markdown(rich_public_app):
    _, snapshot = rich_public_app.state.runtime.active_path()
    with TestClient(rich_public_app, base_url="https://story.example") as client:
        res = client.get("/api/v1/missions/100/context", params={"line_id": "l3", "before": 1, "after": 1, "snapshot": snapshot})
        assert res.status_code == 200
        assert res.headers["cache-control"] == "public, max-age=3600"
        assert "Accept" in res.headers.get("vary", "")
        ctx = res.json()
        assert ctx["mission"]["name"] == "生命因何而沉睡"
        assert ctx["mission"]["version_display"] == "2.0"
        assert ctx["mission"]["type_label"] == "开拓任务"
        assert ctx["window"] == {"start": 1, "end": 4, "count": 3, "has_earlier": True, "has_more": True}
        assert [line["id"] for line in ctx["lines"]] == ["l2", "l3", "l4"]
        assert "edges" not in ctx and "scripts" not in ctx
        assert "search_text" not in ctx["lines"][0]
        assert ctx["lines"][0]["speaker"] == "开拓者"
        assert ctx["lines"][0]["text"] == "我想问黄金的时刻（梦想）是什么？"
        assert ctx["lines"][1]["is_anchor"] is True
        assert ctx["lines"][1]["text"] == "生命因何而沉睡？因为〔星〕她 / 〔穹〕他终将醒来。"
        assert ctx["lines"][2]["speaker"] == "旁白"
        assert ctx["lines"][2]["text"] == "一段旁白文本\n第二行"
        assert ctx["reader_url"].startswith("/#/search?")
        assert ctx["share_url"].startswith("/m/100?")

        md = client.get("/api/v1/missions/100/context", params={"line_id": "l3", "before": 1, "after": 1, "format": "markdown"})
        assert md.status_code == 200
        assert md.headers["content-type"].startswith("text/markdown")
        assert "# 生命因何而沉睡" in md.text
        assert "➤ [命中] **流萤**：生命因何而沉睡？因为〔星〕她 / 〔穹〕他终将醒来。" in md.text
        assert "[玩家选项] **开拓者**" in md.text

        missing = client.get("/api/v1/missions/100/context", params={"line_id": "gone"})
        assert missing.status_code == 200
        assert missing.json()["anchor_missing"] is True
        assert missing.json()["lines"][0]["id"] == "l1"

        assert client.get("/api/v1/missions/nope/context").status_code == 404


def test_mission_preview_page_html_markdown_xss_and_prefix(tmp_path, monkeypatch):
    monkeypatch.setenv("HSR_ADMIN_AUTH", "code")
    monkeypatch.setenv("HSR_ADMIN_CODE", "private-test-admin-code")
    monkeypatch.delenv("HSR_ACCESS_CODE", raising=False)
    monkeypatch.setenv("HSR_PUBLIC_PREFIX", "/tools/hsr/")
    app = create_app(tmp_path / "data", mode="server")
    source = tmp_path / "rich.db"
    make_rich_database(source)
    snapshot = app.state.runtime.install_snapshot(source)
    try:
        with TestClient(app, base_url="https://story.example") as client:
            # Cross-site top-level navigation (e.g. clicking a shared link from chat) must work.
            page = client.get(
                "/m/100",
                params={"line": "l3", "snapshot": snapshot},
                headers={"Sec-Fetch-Site": "cross-site"},
            )
            assert page.status_code == 200
            assert page.headers["content-type"].startswith("text/html")
            assert page.headers["cache-control"] == "public, max-age=3600"
            assert "Accept" in page.headers.get("vary", "")
            assert "<title>生命因何而沉睡 · 星轨档案</title>" in page.text
            assert 'property="og:title"' in page.text
            assert 'href="/tools/hsr/#/search?' in page.text
            assert 'href="/tools/hsr/llms.txt"' in page.text
            assert "location.replace(" in page.text
            assert "命中原句" in page.text

            random_page = client.get("/m/100", params={"line": "l3", "view": "random"})
            assert random_page.status_code == 200
            assert 'href="/tools/hsr/#/random?' in random_page.text

            md = client.get("/m/100", params={"line": "l3"}, headers={"Accept": "text/markdown"})
            assert md.status_code == 200
            assert md.headers["content-type"].startswith("text/markdown")
            assert "/tools/hsr/#/search?" in md.text

            xss = client.get("/m/xss")
            assert xss.status_code == 200
            assert "<script>alert(1)</script>" not in xss.text
            assert "<img src=x onerror=alert(1)>" not in xss.text
            assert "&lt;script&gt;alert(1)&lt;/script&gt;" in xss.text
            assert "&lt;img src=x onerror=alert(1)&gt;" in xss.text

            assert "/tools/hsr/api/v1/search" in client.get("/llms.txt").text
            assert "Disallow: /tools/hsr/api/v1/admin/" in client.get("/robots.txt").text
    finally:
        app.state.runtime.close()


def test_rate_limit_retry_after_and_mission_bucket(rich_public_app):
    rich_public_app.state.runtime.settings.update({"limits": {"search_per_minute": 1}})
    with TestClient(rich_public_app, base_url="https://story.example") as client:
        assert client.get("/api/v1/search", params={"q": "生命"}).status_code == 200
        limited_res = client.get("/api/v1/search", params={"q": "生命"})
        assert limited_res.status_code == 429
        assert int(limited_res.headers["retry-after"]) >= 1

        # Mission read limit has floor 10 per minute even when search_per_minute is 1.
        for _ in range(10):
            assert client.get("/api/v1/missions/100/context", params={"line_id": "l3"}).status_code == 200
        mission_429 = client.get("/m/100", params={"line": "l3"})
        assert mission_429.status_code == 429
        assert int(mission_429.headers["retry-after"]) >= 1


def test_private_instance_blocks_unauthenticated_ai_endpoints_and_disables_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("HSR_ADMIN_AUTH", "code")
    monkeypatch.setenv("HSR_ADMIN_CODE", "private-test-admin-code")
    monkeypatch.setenv("HSR_ACCESS_CODE", "private-reader-code")
    monkeypatch.setenv("HSR_PUBLIC_PREFIX", "/")
    app = create_app(tmp_path / "private", mode="server")
    source = tmp_path / "source.db"
    make_database(source)
    app.state.runtime.install_snapshot(source)
    try:
        with TestClient(app, base_url="https://story.example") as client:
            robots = client.get("/robots.txt")
            assert robots.status_code == 200
            assert robots.text.strip() == "User-agent: *\nDisallow: /"
            assert robots.headers["cache-control"] == "no-store"

            for path in ("/llms.txt", "/api/v1/openapi.json", "/api/v1/search?q=列车", "/api/v1/missions/1/context", "/m/1"):
                res = client.get(path)
                assert res.status_code == 401
                assert res.headers["cache-control"] == "no-store"

            assert client.post("/api/v1/auth/login", json={"code": "private-reader-code"}).status_code == 200
            for path in ("/llms.txt", "/api/v1/openapi.json", "/api/v1/search?q=列车", "/api/v1/missions/1/context", "/m/1"):
                res = client.get(path)
                assert res.status_code == 200
                assert res.headers["cache-control"] == "no-store"
    finally:
        app.state.runtime.close()


def test_credentialed_requests_on_public_instance_never_cache(rich_public_app):
    with TestClient(rich_public_app, base_url="https://story.example") as client:
        assert client.post("/api/v1/auth/login", json={"code": "private-test-admin-code", "admin": True}).status_code == 200
        for path in ("/llms.txt", "/api/v1/catalog", "/api/v1/openapi.json", "/api/v1/search?q=生命", "/api/v1/missions/100/context", "/m/100"):
            res = client.get(path)
            assert res.status_code == 200
            assert res.headers["cache-control"] == "no-store"


def test_local_mode_enforces_loopback_host_for_ai_routes(tmp_path):
    app = create_app(tmp_path / "local", mode="local")
    source = tmp_path / "source.db"
    make_database(source)
    app.state.runtime.install_snapshot(source)
    try:
        with TestClient(app, base_url="http://evil.example") as client:
            assert client.get("/llms.txt").status_code == 403
            assert client.get("/m/1").status_code == 403
        with TestClient(app, base_url="http://127.0.0.1") as client:
            assert client.get("/llms.txt").status_code == 200
            assert client.get("/m/1").status_code == 200
    finally:
        app.state.runtime.close()


def test_one_request_citations_and_cache_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("HSR_ADMIN_AUTH", "code")
    monkeypatch.setenv("HSR_ADMIN_CODE", "private-test-admin-code")
    monkeypatch.delenv("HSR_ACCESS_CODE", raising=False)
    monkeypatch.setenv("HSR_PUBLIC_PREFIX", "/tools/hsr/")
    monkeypatch.setenv("HSR_PUBLIC_ORIGIN", "https://story.example")
    app = create_app(tmp_path / "data", mode="server")
    source = tmp_path / "rich.db"
    make_rich_database(source)
    snap = app.state.runtime.install_snapshot(source)
    prefix = "https://story.example/tools/hsr/"
    with TestClient(app, base_url="https://client.example") as client:
        spec = client.get("/api/v1/openapi.json").json()
        assert spec["servers"] == [{"url": prefix.rstrip("/")}]
        assert "text/markdown" in spec["paths"]["/api/v1/search"]["get"]["responses"]["200"]["content"]
        assert prefix + "api/v1/search?q=" in client.get("/llms.txt").text
        query = {"q": "生命因何而沉睡", "limit": 1}
        r = client.get("/api/v1/search", params={**query, "context": 1})
        assert prefix + "api/v1/openapi.json" in r.headers["link"]
        item = r.json()["results"][0]
        assert [x["id"] for x in item["context"]] == ["l2", "l3", "l4"]
        assert item["context"][1]["is_anchor"]
        assert item["share_url"] == prefix + "m/100?line=l3&snapshot=" + snap
        assert item["context_url"].startswith(prefix + "api/v1/missions/100/context?line_id=l3")
        md = client.get("/api/v1/search", params={**query, "context": 1, "format": "markdown"})
        assert "[引用原文](" + item["share_url"] in md.text and "[命中] 流萤" in md.text
        assert "context" not in client.get("/api/v1/search", params=query).json()["results"][0]
        post = client.post("/api/v1/search", json={"query":query["q"], "mode":"text"})
        assert "share_url" not in post.json()["results"][0]
        assert client.get("/api/v1/search", params={**query, "context":11}).status_code == 422


def test_public_document_navigation_only(rich_public_app):
    with TestClient(rich_public_app, base_url="https://story.example") as client:
        headers = {"Sec-Fetch-Site":"cross-site", "Sec-Fetch-Mode":"navigate", "Sec-Fetch-Dest":"document"}
        assert client.get("/api/v1/openapi.json", headers=headers).status_code == 200
        assert client.get("/api/v1/search?q=流萤", headers=headers).status_code == 200
        assert client.get("/api/v1/search?q=流萤", headers={**headers,"Sec-Fetch-Mode":"cors"}).status_code == 403
        assert client.post("/api/v1/search", headers=headers, json={"query":"流萤"}).status_code == 403
        assert client.get("/api/v1/openapi.json", headers={**headers, "X-Embedding-Key":"test"}).status_code == 403


def test_html_search_without_javascript(rich_public_app):
    with TestClient(rich_public_app, base_url="https://story.example") as client:
        r = client.get("/api/v1/search", params={"q":"生命因何而沉睡", "format":"html", "context":1})
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
        assert "<mark>流萤" in r.text and "引用原文" in r.text and "preview=1" in r.text
        assert "default-src 'none'" in r.headers["content-security-policy"]
        r = client.get("/api/v1/search", params={"q":'<script>alert(1)</script>', "format":"html"})
        assert r.status_code == 200 and "<script>" not in r.text and "&lt;script&gt;" in r.text
