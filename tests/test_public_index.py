import xml.etree.ElementTree as ET

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.data import open_db
from backend.public_index import register_index
from test_ai_friendly import make_rich_database


class Runtime:
    def __init__(self, path):
        self.path = path

    def active_path(self):
        return self.path, self.path.stem


def test_browse_pagination_security_and_snapshot_switch(tmp_path):
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    make_rich_database(a)
    make_rich_database(b)
    with open_db(a, readonly=False) as db:
        for i in range(105):
            db.execute(
                "INSERT INTO lines VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    f"extra{i}",
                    "100",
                    "Act1",
                    0,
                    i + 10,
                    str(i),
                    "流萤",
                    f"extra dialogue {i}",
                    f"extra dialogue {i}",
                    "dialogue",
                    "",
                    "",
                    1,
                ),
            )
        db.execute(
            "INSERT INTO missions VALUES('101','相关任务','匹诺康尼序章','匹诺康尼','Main','2.0','official','inferred')"
        )
        db.execute("INSERT INTO chunks VALUES(2,'l6','101','Act2',0,'','剧情','剧情','l6','[\"l6\"]')")
        for i in range(102):
            db.execute(
                "INSERT INTO missions VALUES(?,?,?,?,?,?,?,?)",
                (f"new{i}", f"任务{i}", "其他", "匹诺康尼", "Main", "2.0", "official", "verified"),
            )
            db.execute(
                "INSERT INTO chunks VALUES(?,?,?,?,?,?,?,?,?,?)",
                (i + 3, f"new-line-{i}", f"new{i}", "Act3", 0, "", "剧情", "剧情", f"hash-{i}", "[]"),
            )
        db.commit()
    with open_db(b, readonly=False) as db:
        db.execute("UPDATE missions SET name='新快照任务' WHERE id='100'")
        db.commit()
    rt = Runtime(a)
    app = FastAPI()

    def reader():
        return {"id": "test"}

    def cache(request, response, seconds):
        response.headers["Cache-Control"] = f"public, max-age={seconds}"

    register_index(
        app,
        rt,
        "https://story.example/tools/hsr/",
        reader,
        cache,
        lambda *x: None,
        lambda: 100,
        include_mcp_guide=True,
    )
    with TestClient(app) as c:
        redir = c.get("/browse", follow_redirects=False)
        assert redir.status_code == 301
        assert redir.headers["location"] == "https://story.example/tools/hsr/browse/"
        browse_html = c.get("/browse/").text
        assert "mcp-guide" in browse_html and "BreadcrumbList" in browse_html
        assert "匹诺康尼" in c.get("/browse/world").text
        world_html = c.get("/browse/world/匹诺康尼").text
        assert "生命因何而沉睡" in world_html and "2.0 · 推定" in world_html and 'rel="next"' in world_html
        assert c.get("/browse/world/missing").status_code == 404
        p2 = c.get("/browse/world/匹诺康尼?p=2")
        assert p2.status_code == 200 and 'rel="prev"' in p2.text
        assert c.get("/browse/world/匹诺康尼?p=3").status_code == 404
        sitemap_xml = c.get("/sitemap.xml").text
        assert "sitemaps.org" in sitemap_xml
        assert "<loc>https://story.example/tools/hsr/</loc>" in sitemap_xml
        assert "<loc>https://story.example/tools/hsr/mcp-guide</loc>" in sitemap_xml
        assert "%E5%8C%B9%E8%AF%BA%E5%BA%B7%E5%B0%BC?p=2" in sitemap_xml
        assert "/browse/mission/100" in sitemap_xml
        urls = [el.text for el in ET.fromstring(sitemap_xml).iter() if el.tag.endswith("}loc")]
        assert len(urls) == len(set(urls))
        for url in urls:
            rel = url.removeprefix("https://story.example/tools/hsr")
            if rel in ("/", "/mcp-guide"):
                continue
            assert c.get(rel).status_code == 200, rel
        assert c.get("/browse/character/%3F%3F%3F").status_code in (404, 422)
        assert "&lt;b&gt;" not in c.get("/browse/character").text
        page = c.get("/browse/mission/100")
        assert page.status_code == 200 and "下一页" in page.text and "相关任务" in page.text
        assert "/browse/character/%E6%B5%81%E8%90%A4" in page.text
        assert "extra dialogue 104" in c.get("/browse/mission/100?p=2").text
        assert c.get("/browse/mission/100?p=3").status_code == 404
        rt.path = b
        assert "新快照任务" in c.get("/browse/mission/100").text
