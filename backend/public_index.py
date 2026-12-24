"""Public, snapshot-backed discovery pages."""

from collections import defaultdict
from functools import lru_cache
import html
import json
import re
import threading
from typing import Annotated
from urllib.parse import quote

from fastapi import Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from .data import get_catalog, get_mission, open_db
from .public_ai import (
    build_share_url,
    clean_display_text,
    clean_mission_name,
    clean_speaker,
    format_version,
)


def register_index(
    app,
    runtime,
    public_prefix,
    reader,
    set_public_cache,
    limited,
    mission_read_limit,
    *,
    include_mcp_guide: bool = False,
):
    prefix = public_prefix
    kinds = {"world": "世界", "version": "版本", "type": "任务类型", "character": "角色"}
    page_size = 100

    def link(path, text, *, attrs: str = ""):
        extra = f" {attrs}" if attrs else ""
        return (
            '<a href="'
            + html.escape(prefix + path, quote=True)
            + '"'
            + extra
            + ">"
            + html.escape(str(text))
            + "</a>"
        )

    def state(user):
        limited("mission:" + user["id"], mission_read_limit())
        path, snapshot = runtime.active_path()
        if not path:
            raise HTTPException(503, "剧情数据尚未就绪")
        return path, snapshot

    def valid_character(s):
        return bool(
            s
            and s not in (".", "..")
            and "/" not in s
            and s != "???"
            and len(s) <= 50
            and not re.search(r"[{}<>?]", s)
        )

    def enc(s):
        return quote(str(s), safe="")

    cache_lock = threading.RLock()

    @lru_cache(maxsize=2)
    def cached_index(path, mtime, size):
        data = get_catalog(path, full=True)
        missions = data["missions"]
        valid_ids = {m["id"] for m in missions}
        allowed_characters = [c for c in data["characters"] if valid_character(c)]
        allowed_set = set(allowed_characters)
        char_missions = defaultdict(set)
        with open_db(path) as db:
            for speaker, mid in db.execute(
                "SELECT DISTINCT speaker, mission_id FROM lines "
                "WHERE speaker != '' AND script != 'unlinked' AND mission_id != 'unlinked'"
            ):
                if speaker in allowed_set and mid in valid_ids:
                    char_missions[speaker].add(mid)

        counts = {
            "world": defaultdict(int),
            "version": defaultdict(int),
            "type": defaultdict(int),
            "character": {c: len(ids) for c, ids in char_missions.items() if ids},
        }
        for m in missions:
            for field in ("world", "version", "type"):
                if m.get(field):
                    counts[field][m[field]] += 1

        values = {
            "world": [v for v in data["worlds"] if counts["world"].get(v, 0) > 0],
            "version": [v for v in data["versions"] if counts["version"].get(v, 0) > 0],
            "type": [v for v in data["types"] if counts["type"].get(v, 0) > 0],
            "character": [v for v in allowed_characters if counts["character"].get(v, 0) > 0],
        }
        return {
            "catalog": data,
            "missions": missions,
            "char_missions": dict(char_missions),
            "counts": counts,
            "values": values,
            "valid_characters": set(values["character"]),
        }

    def index_data(path):
        stat = path.stat()
        with cache_lock:
            return cached_index(path, stat.st_mtime_ns, stat.st_size)

    def json_ld_dump(payload):
        return (
            json.dumps(payload, ensure_ascii=False)
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026")
        )

    def page(title, body, canonical, *, description=None, breadcrumbs=None):
        mission_page_flag = canonical.startswith("browse/mission/")
        desc = description or f"星轨档案 · {title}。浏览崩坏：星穹铁道的任务、角色与剧情出处。"
        graph = [
            {
                "@type": "WebPage" if mission_page_flag else "CollectionPage",
                "name": title,
                "description": desc,
                "inLanguage": "zh-CN",
                "isPartOf": {"@type": "WebSite", "name": "星轨档案", "url": prefix},
                "url": prefix + canonical,
            }
        ]
        if breadcrumbs:
            graph.append(
                {
                    "@type": "BreadcrumbList",
                    "itemListElement": [
                        {
                            "@type": "ListItem",
                            "position": idx,
                            "name": name,
                            "item": prefix + rel_path,
                        }
                        for idx, (name, rel_path) in enumerate(breadcrumbs, start=1)
                    ],
                }
            )
        structured = json_ld_dump({"@context": "https://schema.org", "@graph": graph})
        nav_links = [link("", "星轨档案"), link("browse/", "剧情目录")]
        if include_mcp_guide:
            nav_links.append(link("mcp-guide", "MCP 接入"))
        nav_links.append(link("llms.txt", "AI 指南"))
        return (
            '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>{html.escape(title)} · 星轨档案</title>"
            f'<meta name="description" content="{html.escape(desc, quote=True)}">'
            f'<link rel="canonical" href="{html.escape(prefix + canonical, quote=True)}">'
            f'<script type="application/ld+json">{structured}</script>'
            "<style>body{max-width:68rem;margin:2rem auto;padding:0 1rem;font:16px/1.8 system-ui;"
            "color:#202638;background:#f4f5fa}nav{font-size:.92rem;padding:.8rem 0;border-bottom:1px solid #e1e4ef}"
            "main{max-width:60rem;margin:auto}h1{font-size:clamp(1.7rem,4vw,2.4rem);letter-spacing:-.03em}"
            "h2{font-size:1.2rem;margin-top:2rem}a{color:#405bab;text-decoration:none}a:hover{text-decoration:underline}article p:target{outline:2px solid currentColor;scroll-margin:2rem}"
            "ul{list-style:none;margin:1rem 0;padding:0;display:grid;"
            "grid-template-columns:repeat(auto-fit,minmax(min(100%,16rem),1fr));gap:.6rem}"
            "li{background:white;border:1px solid #e4e7f1;border-radius:10px;padding:.75rem 1rem;overflow-wrap:anywhere}"
            "article{background:white;padding:clamp(1rem,3vw,2rem);border:1px solid #e4e7f1;border-radius:14px;"
            "margin:1rem 0;box-shadow:0 6px 24px #2638580a}"
            "article p{padding:.4rem 0;border-bottom:1px solid #f1f2f6;overflow-wrap:anywhere}"
            ".meta,.pager{font-size:.92rem;color:#596177}.pager{display:flex;gap:1rem;align-items:center;"
            "border-bottom:0;margin-top:1.2rem}small{color:#596177}"
            "@media(max-width:500px){body{margin:1rem auto}li{padding:.65rem .8rem}article p{font-size:.95rem}}</style>"
            "</head><body><nav>"
            + " · ".join(nav_links)
            + "</nav><main><h1>"
            + html.escape(title)
            + "</h1>"
            + body
            + "</main></body></html>"
        )

    def response(request, title, body, canonical, *, description=None, breadcrumbs=None):
        result = HTMLResponse(
            page(title, body, canonical, description=description, breadcrumbs=breadcrumbs)
        )
        result.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'"
        )
        set_public_cache(request, result, 120)
        return result

    def render_pager(base, current_page, total_items):
        total_pages = max(1, (total_items + page_size - 1) // page_size)
        if total_pages <= 1:
            return ""
        parts = []
        if current_page > 1:
            prev_path = base if current_page == 2 else f"{base}?p={current_page - 1}"
            parts.append(link(prev_path, "上一页", attrs='rel="prev"'))
        parts.append(f"<span>第 {current_page} / {total_pages} 页</span>")
        if current_page < total_pages:
            parts.append(link(f"{base}?p={current_page + 1}", "下一页", attrs='rel="next"'))
        return '<nav class="pager" aria-label="分页">' + "".join(parts) + "</nav>"

    @app.get("/browse", include_in_schema=False)
    def browse_redirect(request: Request):
        result = RedirectResponse(url=prefix + "browse/", status_code=301)
        set_public_cache(request, result, 300)
        return result

    @app.get("/browse/", include_in_schema=False)
    def browse(request: Request, user: Annotated[dict, Depends(reader)]):
        path, _ = state(user)
        idx = index_data(path)
        body = "<p>按世界、版本、任务类型或角色浏览剧情。数据随剧情快照自动同步。</p><ul>"
        body += (
            "".join(
                "<li>"
                + link("browse/" + k, v)
                + f" <small>（{len(idx['values'][k])} 项）</small></li>"
                for k, v in kinds.items()
            )
            + "</ul>"
        )
        body += (
            f'<p class="meta">共收录任务 {len(idx["missions"])} · '
            f'世界 {len(idx["values"]["world"])} · '
            f'版本 {len(idx["values"]["version"])} · '
            f'角色 {len(idx["values"]["character"])}</p>'
        )
        if include_mcp_guide:
            body += "<p>" + link("mcp-guide", "AI 工具接入说明（MCP）") + "</p>"
        return response(
            request,
            "剧情目录",
            body,
            "browse/",
            description=(
                f"浏览《崩坏：星穹铁道》全部 {len(idx['missions'])} 个任务、"
                f"{len(idx['values']['version'])} 个版本与 {len(idx['values']['character'])} 位主要角色的中文剧情出处。"
            ),
            breadcrumbs=[("星轨档案", ""), ("剧情目录", "browse/")],
        )

    @app.get("/browse/{kind}", include_in_schema=False)
    def category(kind: str, request: Request, user: Annotated[dict, Depends(reader)]):
        if kind not in kinds:
            raise HTTPException(404)
        path, _ = state(user)
        idx = index_data(path)
        values = idx["values"][kind]
        counts = idx["counts"][kind]
        body = f'<p class="meta">共 {len(values)} 个{kinds[kind]}分类，按当前剧情快照自动生成。</p><ul>'
        body += (
            "".join(
                "<li>"
                + link("browse/" + kind + "/" + enc(v), v)
                + f" <small>· {counts[v]} 个任务</small></li>"
                for v in values
            )
            + "</ul>"
        )
        return response(
            request,
            kinds[kind] + "目录",
            body,
            "browse/" + kind,
            description=f"按{kinds[kind]}浏览星轨档案剧情目录，共 {len(values)} 项。",
            breadcrumbs=[
                ("星轨档案", ""),
                ("剧情目录", "browse/"),
                (kinds[kind] + "目录", "browse/" + kind),
            ],
        )

    @app.get("/browse/mission/{identifier}", include_in_schema=False)
    def mission_page(
        identifier: str,
        request: Request,
        user: Annotated[dict, Depends(reader)],
        p: Annotated[int, Query(ge=1, le=1000)] = 1,
    ):
        path, snapshot = state(user)
        try:
            data = get_mission(path, identifier, offset=(p - 1) * page_size, limit=page_size)
        except KeyError:
            raise HTTPException(404) from None
        if not data["lines"] and p > 1:
            raise HTTPException(404)
        idx = index_data(path)
        m = data["mission"]
        title = clean_mission_name(m.get("name"), m.get("chapter"), m.get("world"))
        body = '<p class="meta">' + html.escape(m["chapter"]) + "</p>" if m.get("chapter") else ""
        if notice := m.get("order_notice"):
            body += "<p>" + html.escape(notice) + "</p>"
        first = data["lines"][0]["id"] if data["lines"] else None
        source = build_share_url("", identifier, line_id=first, snapshot=snapshot)
        body += (
            "<p>剧情包含分支，顺序与触发条件请以游戏内为准。阅读全文请沿分页浏览，¶ 可定位分享单句，无需逐条打开。"
            + link(source, "从本页打开交互阅读器")
            + "</p>"
        )
        meta_links = []
        if m.get("world"):
            meta_links.append(link("browse/world/" + enc(m["world"]), m["world"]))
        if m.get("version"):
            ver_label = format_version(m.get("version"), m.get("version_status"))
            meta_links.append(link("browse/version/" + enc(m["version"]), ver_label))
        if m.get("type"):
            meta_links.append(link("browse/type/" + enc(m["type"]), m["type"]))
        if meta_links:
            body += '<p class="meta">' + " · ".join(meta_links) + "</p>"

        speakers = sorted(
            {clean_speaker(x["speaker"], x["kind"]) for x in data["lines"] if x.get("speaker")}
        )
        if speakers:
            valid_chars = idx["valid_characters"]
            speaker_html = "、".join(
                link("browse/character/" + enc(sp), sp) if sp in valid_chars else html.escape(sp)
                for sp in speakers
            )
            body += f'<p class="meta">本页出场：{speaker_html}</p>'

        body += "<article>"
        for line in data["lines"]:
            marker = (
                "〔玩家选项〕"
                if line["kind"] == "option"
                else ("〔分支〕" if line.get("branch") else "")
            )
            text = html.escape(
                marker
                + clean_speaker(line["speaker"], line["kind"])
                + "："
                + clean_display_text(line["text"])
            )
            body += (
                '<p id="line-'
                + html.escape(line["id"])
                + '">'
                + text
                + " "
                + link(build_share_url("", identifier, line_id=line["id"], snapshot=snapshot), "¶", attrs='rel="nofollow" title="在阅读器中定位这句台词"')
                + "</p>"
            )
        body += "</article>"
        related = [
            x
            for x in idx["missions"]
            if x["id"] != identifier and x.get("chapter") and x["chapter"] == m.get("chapter")
        ][:8]
        if related:
            body += (
                "<h2>同章节任务</h2><ul>"
                + "".join(
                    "<li>"
                    + link(
                        "browse/mission/" + enc(x["id"]),
                        clean_mission_name(x.get("name"), x.get("chapter"), x.get("world")),
                    )
                    + "</li>"
                    for x in related
                )
                + "</ul>"
            )
        base = "browse/mission/" + enc(identifier)
        body += render_pager(base, p, data["total"])
        meta_bits = [
            x
            for x in (
                m.get("world"),
                format_version(m.get("version"), m.get("version_status")) if m.get("version") else "",
                m.get("chapter"),
            )
            if x
        ]
        desc = f"《崩坏：星穹铁道》任务「{title}」中文剧情原文（{' · '.join(meta_bits) + '，' if meta_bits else ''}共 {data['total']} 句）。"
        crumbs = [("星轨档案", ""), ("剧情目录", "browse/")]
        if m.get("world") and m["world"] in idx["counts"]["world"]:
            crumbs.append((m["world"], "browse/world/" + enc(m["world"])))
        crumbs.append((title, base + ("?p=" + str(p) if p > 1 else "")))
        return response(
            request,
            title,
            body,
            base + ("?p=" + str(p) if p > 1 else ""),
            description=desc,
            breadcrumbs=crumbs,
        )

    @app.get("/browse/{kind}/{value}", include_in_schema=False)
    def category_detail(
        kind: str,
        value: str,
        request: Request,
        user: Annotated[dict, Depends(reader)],
        p: Annotated[int, Query(ge=1, le=1000)] = 1,
    ):
        if kind not in kinds or len(value) > 100:
            raise HTTPException(404)
        path, _ = state(user)
        idx = index_data(path)
        if kind == "character":
            if value not in idx["valid_characters"]:
                raise HTTPException(404)
            ids = idx["char_missions"].get(value, set())
            matches = [m for m in idx["missions"] if m["id"] in ids]
        else:
            matches = [m for m in idx["missions"] if m[kind] == value]
        if not matches:
            raise HTTPException(404)
        start = (p - 1) * page_size
        if start >= len(matches):
            raise HTTPException(404)
        body = f'<p class="meta">共 {len(matches)} 个任务。版本与任务归属以当前数据为准。</p><ul>'
        body += (
            "".join(
                "<li>"
                + link(
                    "browse/mission/" + enc(m["id"]),
                    clean_mission_name(m.get("name"), m.get("chapter"), m.get("world")),
                )
                + " <small>· "
                + html.escape(format_version(m.get("version"), m.get("version_status")))
                + "</small></li>"
                for m in matches[start : start + page_size]
            )
            + "</ul>"
        )
        base = "browse/" + kind + "/" + enc(value)
        body += render_pager(base, p, len(matches))
        canonical = base + ("?p=" + str(p) if p > 1 else "")
        return response(
            request,
            value + " · " + kinds[kind],
            body,
            canonical,
            description=f"星轨档案「{value}」（{kinds[kind]}）相关剧情任务列表，共 {len(matches)} 个任务。",
            breadcrumbs=[
                ("星轨档案", ""),
                ("剧情目录", "browse/"),
                (kinds[kind] + "目录", "browse/" + kind),
                (value, canonical),
            ],
        )

    @app.get("/sitemap.xml", include_in_schema=False)
    def sitemap(request: Request, user: Annotated[dict, Depends(reader)]):
        path, _ = state(user)
        idx = index_data(path)
        urls = ["", "browse/"]
        if include_mcp_guide:
            urls.append("mcp-guide")
        urls.extend("browse/" + k for k in kinds)
        for kind in kinds:
            counts = idx["counts"][kind]
            for value in idx["values"][kind]:
                base = "browse/" + kind + "/" + enc(value)
                urls.append(base)
                pages = (counts[value] + page_size - 1) // page_size
                urls.extend(f"{base}?p={n}" for n in range(2, pages + 1))
        urls.extend("browse/mission/" + enc(m["id"]) for m in idx["missions"])
        urls = list(dict.fromkeys(urls))
        text = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            + "".join("<url><loc>" + html.escape(prefix + u) + "</loc></url>" for u in urls)
            + "</urlset>"
        )
        result = Response(text, media_type="application/xml")
        set_public_cache(request, result, 300)
        return result
