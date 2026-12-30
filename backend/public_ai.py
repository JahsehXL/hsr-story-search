"""AI-friendly discovery, compact context slicing, and lightweight mission previews."""
from __future__ import annotations

import html
import json
import re
from typing import Any
from urllib.parse import quote, urlencode

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi

_GAME_TAG_RE = re.compile(
    r"</?(?:color|size|b|i|it|u|s|align|alpha|voffset|font|material|link|noparse|unbreak|unbreakable)(?=[\s=>])[^>]*>",
    re.IGNORECASE,
)
_ICON_TAG_RE = re.compile(r"<icon\b[^>]*>", re.IGNORECASE)
_RUBY_RE = re.compile(r"\{RUBY_B#([^}]*)\}([\s\S]*?)\{RUBY_E#\}")
_GENDER_PAIR_RE = re.compile(r"\{([FM])#([^}]*)\}\s*\{([FM])#([^}]*)\}")
_GENDER_SINGLE_RE = re.compile(r"\{([FM])#([^}]*)\}")
_DYNAMIC_TEXT_RE = re.compile(r"\{TEXTJOIN#\d+\}")
_GENERIC_MISSION_RE = re.compile(r"^任务\s*\d+$", re.IGNORECASE)

MISSION_TYPE_LABELS = {
    "Main": "开拓任务",
    "Branch": "冒险任务",
    "Companion": "同行任务",
    "Daily": "日常任务",
    "Interlude": "开拓续闻",
    "Gap": "开拓续闻",
}

PUBLIC_OPENAPI_PATHS = frozenset({
    "/api/v1/health",
    "/api/v1/status",
    "/api/v1/catalog",
    "/api/v1/characters",
    "/api/v1/search",
    "/api/v1/random",
    "/api/v1/missions/{identifier}",
    "/api/v1/missions/{identifier}/context",
    "/api/v1/cg/search",
    "/api/v1/cg/filters",
    "/api/v1/cg/frames/{video_id}",
    "/api/v1/announcement",
    "/m/{identifier}",
})


def clean_display_text(value: str | None) -> str:
    """Normalize in-game rich-text markup into plain Chinese text."""
    text = value or ""
    text = _RUBY_RE.sub(r"\2（\1）", text)
    text = _GAME_TAG_RE.sub("", text)
    text = _ICON_TAG_RE.sub("〔图标〕", text)

    def _gender_pair(match: re.Match[str]) -> str:
        first, left, second, right = match.groups()
        if first == second:
            return match.group(0)
        if left == right:
            return left
        first_label = "穹" if first == "M" else "星"
        second_label = "穹" if second == "M" else "星"
        return f"〔{first_label}〕{left} / 〔{second_label}〕{right}"

    text = _GENDER_PAIR_RE.sub(_gender_pair, text)
    text = _GENDER_SINGLE_RE.sub(
        lambda m: f"〔{'穹' if m.group(1) == 'M' else '星'}〕{m.group(2)}",
        text,
    )
    text = _DYNAMIC_TEXT_RE.sub("〔游戏内代入文本〕", text)
    return text.replace("{NICKNAME}", "开拓者").replace("\\n", "\n")


def clean_speaker(value: str | None, kind: str = "") -> str:
    if kind == "caption":
        return "动画字幕"
    if not value:
        return "开拓者" if "option" in kind else "旁白"
    if "{NICKNAME}" in value or value == "PlayerName":
        return "开拓者"
    return _DYNAMIC_TEXT_RE.sub("〔动态称呼〕", value)


def clean_mission_name(name: str | None, chapter: str | None = "", world: str | None = "") -> str:
    cleaned = _GENERIC_MISSION_RE.sub("", clean_display_text(name)).strip()
    if cleaned:
        return cleaned
    chapter_text = (chapter or "").strip()
    if chapter_text and not _GENERIC_MISSION_RE.match(chapter_text):
        return chapter_text
    if world:
        return f"{world} · 场景探索对话"
    return "剧情对白"


def format_version(version: str | None, status: str | None = "") -> str:
    if not version:
        return "版本待核实"
    return f"{version} · 推定" if status == "inferred" else version


def mission_type_label(mission_type: str | None) -> str:
    if not mission_type:
        return ""
    return MISSION_TYPE_LABELS.get(mission_type, mission_type)


def prefers_markdown(accept: str | None, explicit_format: str | None = None) -> bool:
    if explicit_format is not None:
        return explicit_format == "markdown"
    if not accept:
        return False
    lowered = accept.lower()
    if "text/markdown" in lowered:
        return True
    if "text/plain" in lowered and "text/html" not in lowered and "application/json" not in lowered:
        return True
    return False


def build_reader_url(
    prefix: str,
    mission_id: str,
    *,
    line_id: str | None = None,
    script: str | None = None,
    snapshot: str | None = None,
    query: str | None = None,
    view: str = "search",
) -> str:
    route_view = "random" if view == "random" else "search"
    params: dict[str, str] = {}
    if query and route_view != "random":
        params["q"] = query
    if mission_id:
        params["mission"] = mission_id
    if line_id:
        params["line"] = line_id
    if script:
        params["script"] = script
    if snapshot:
        params["snapshot"] = snapshot
    encoded = urlencode(params)
    return f"{prefix}#/{route_view}?{encoded}" if encoded else f"{prefix}#/"


def build_share_url(
    prefix: str,
    mission_id: str,
    *,
    line_id: str | None = None,
    script: str | None = None,
    snapshot: str | None = None,
    query: str | None = None,
    view: str = "search",
) -> str:
    params: dict[str, str] = {}
    if line_id:
        params["line"] = line_id
    if script:
        params["script"] = script
    if snapshot:
        params["snapshot"] = snapshot
    if view == "random":
        params["view"] = "random"
    elif query:
        params["q"] = query
    base = f"{prefix}m/{quote(str(mission_id), safe='')}"
    return f"{base}?{urlencode(params)}" if params else base


def build_mission_context(
    raw_mission: dict[str, Any],
    *,
    snapshot: str,
    prefix: str,
    before: int = 15,
    after: int = 15,
    requested_script: str | None = None,
    query: str | None = None,
    view: str = "search",
) -> dict[str, Any]:
    """Slice a get_mission() payload into a compact LLM-friendly context window."""
    mission = raw_mission["mission"]
    lines = raw_mission.get("lines") or []
    base_offset = int(raw_mission.get("offset") or 0)
    total_lines = int(raw_mission.get("total") or len(lines))
    anchor_id = raw_mission.get("anchor_line_id")
    anchor_missing = bool(raw_mission.get("anchor_missing"))

    anchor_idx = -1
    if anchor_id:
        for idx, item in enumerate(lines):
            if item.get("id") == anchor_id:
                anchor_idx = idx
                break

    if anchor_idx >= 0:
        start_rel = max(0, anchor_idx - before)
        end_rel = min(len(lines), anchor_idx + after + 1)
    else:
        start_rel = 0
        end_rel = min(len(lines), max(1, before + after + 1))

    sliced = lines[start_rel:end_rel]
    abs_start = base_offset + start_rel
    abs_end = base_offset + end_rel

    compact_lines: list[dict[str, Any]] = []
    anchor_script = requested_script or ""
    anchor_origin = None
    for item in sliced:
        kind = str(item.get("kind") or "dialogue")
        is_anchor = bool(anchor_id and item.get("id") == anchor_id)
        entry: dict[str, Any] = {
            "id": item.get("id", ""),
            "speaker": clean_speaker(item.get("speaker"), kind),
            "text": clean_display_text(item.get("text")),
            "kind": kind,
            "is_anchor": is_anchor,
        }
        if item.get("branch"):
            entry["branch"] = item["branch"]
        if item.get("scene_label"):
            entry["scene_label"] = item["scene_label"]
        if item.get("dialogue_origin"):
            entry["dialogue_origin"] = item["dialogue_origin"]
            if is_anchor:
                anchor_origin = item["dialogue_origin"]
        if is_anchor and not anchor_script:
            anchor_script = str(item.get("script") or "")
        compact_lines.append(entry)

    title = (
        anchor_origin["title"]
        if anchor_origin and anchor_origin.get("title")
        else clean_mission_name(mission.get("name"), mission.get("chapter"), mission.get("world"))
    )
    version_display = "对白版本待核实" if anchor_origin else format_version(
        mission.get("version"), mission.get("version_status")
    )
    mission_id = str(mission.get("id") or "")
    mission_meta = {
        "id": mission_id,
        "name": title,
        "chapter": mission.get("chapter") or "",
        "world": mission.get("world") or "",
        "type": mission.get("type") or "",
        "type_label": "" if anchor_origin else mission_type_label(mission.get("type")),
        "version": "" if anchor_origin else (mission.get("version") or ""),
        "version_status": "unknown" if anchor_origin else (mission.get("version_status") or "unknown"),
        "version_display": version_display,
    }
    if notice := mission.get("order_notice"):
        mission_meta["order_notice"] = notice
    if anchor_origin:
        mission_meta["dialogue_origin"] = anchor_origin

    return {
        "mission": mission_meta,
        "snapshot": snapshot,
        "anchor_line_id": anchor_id,
        "anchor_missing": anchor_missing,
        "total_lines": total_lines,
        "window": {
            "start": abs_start,
            "end": abs_end,
            "count": len(compact_lines),
            "has_earlier": abs_start > 0,
            "has_more": abs_end < total_lines,
        },
        "lines": compact_lines,
        "reader_url": build_reader_url(
            prefix, mission_id, line_id=anchor_id, script=anchor_script or None, snapshot=snapshot, query=query, view=view
        ),
        "share_url": build_share_url(
            prefix, mission_id, line_id=anchor_id, script=anchor_script or None, snapshot=snapshot, query=query, view=view
        ),
    }


def render_context_markdown(context: dict[str, Any]) -> str:
    mission = context["mission"]
    window = context["window"]
    meta_parts = [
        mission.get("world") or "剧情对白",
        mission.get("chapter") if mission.get("chapter") and mission.get("chapter") != mission.get("name") else "",
        mission.get("type_label") or "",
        mission.get("version_display") or "",
    ]
    range_text = (
        f"第 {window['start'] + 1}–{window['end']} 句 / 共 {context['total_lines']} 句"
        if window["count"]
        else f"共 {context['total_lines']} 句"
    )
    header = [
        f"# {mission['name']}",
        "",
        f"- 出处：{' · '.join(part for part in meta_parts if part)}",
        f"- 任务 ID：`{mission['id']}` | 快照：`{context['snapshot']}` | 范围：{range_text}",
        f"- 交互阅读器：{context['reader_url']}",
        f"- 可读链接：[引用原文]({context['share_url']})",
    ]
    if origin := mission.get("dialogue_origin"):
        names = " / ".join(item.get("name", "") for item in origin.get("origins", []) if item.get("name"))
        if names:
            header.append(f"- 多个出处：{names}")
    if notice := mission.get("order_notice"):
        header.append(f"- 提示：{notice}")
    if context.get("anchor_missing"):
        header.append("- 提示：此快照中找不到目标台词 ID，以下展示任务开头上下文。")

    body = ["", "## 剧情上下文", ""]
    if not context["lines"]:
        body.append("（该范围暂无台词记录）")
    else:
        for line in context["lines"]:
            if line.get("scene_label"):
                body.append(f"### {line['scene_label']}")
            prefix_tags: list[str] = []
            if line.get("is_anchor"):
                prefix_tags.append("命中")
            if "option" in str(line.get("kind") or ""):
                prefix_tags.append("玩家选项")
            tag_str = "".join(f"[{tag}] " for tag in prefix_tags)
            marker = "➤ " if line.get("is_anchor") else "- "
            text = str(line.get("text") or "").replace("\n", " / ")
            body.append(f"{marker}{tag_str}**{line['speaker']}**：{text}")

    if window["has_earlier"] or window["has_more"]:
        body.append("")
        hints = []
        if window["has_earlier"]:
            hints.append("前面还有更早对白")
        if window["has_more"]:
            hints.append("后面还有更多对白")
        body.append(f"> 说明：{'，'.join(hints)}，可增大 `before` / `after`（最大 60）或打开交互阅读器查看完整任务。")

    return "\n".join(header + body) + "\n"


def linked_search_result(result: dict[str, Any], prefix: str, markdown: bool) -> dict[str, Any]:
    """Build shareable GET results without mutating cached rows or POST responses."""
    snapshot = result["snapshot"]
    rows = []
    for original in result["results"]:
        row = dict(original)
        mission = str(row["mission_id"])
        line = row.get("line_id")
        params = {"line_id": line} if line else {}
        params["snapshot"] = snapshot
        if markdown:
            params["format"] = "markdown"
        row["context_url"] = f"{prefix}api/v1/missions/{quote(mission, safe='')}/context?{urlencode(params)}"
        row["share_url"] = build_share_url(prefix, mission, line_id=line, snapshot=snapshot)
        rows.append(row)
    missions = [
        {**item, "share_url": build_share_url(prefix, item["mission_id"], snapshot=snapshot)}
        for item in result.get("matched_missions") or []
    ]
    return {**result, "results": rows, "matched_missions": missions, "next_url": None}


def render_search_markdown(result: dict[str, Any], *, query: str, prefix: str) -> str:
    snapshot = result.get("snapshot") or ""
    lines = [
        f"# 剧情检索结果：{query or '（按筛选条件浏览）'}",
        "",
        f"- 模式：`{result.get('search_mode', 'text')}` | 共 {result.get('total', 0)} 条相关结果（本次展示 {len(result.get('results') or [])} 条）| 快照：`{snapshot}`",
    ]
    if result.get("notice"):
        lines.append(f"- 提示：{result['notice']}")

    matched = result.get("matched_missions") or []
    if matched:
        lines.extend(["", "## 同名任务直达", ""])
        for item in matched:
            title = clean_mission_name(item.get("mission_name"), item.get("chapter"), item.get("world"))
            ver = format_version(item.get("version"), item.get("version_status"))
            share = build_share_url(prefix, item["mission_id"], snapshot=snapshot)
            lines.append(f"- **{title}**（`{item['mission_id']}` · {item.get('world') or '剧情对白'} · {ver}）— {share}")

    rows = result.get("results") or []
    lines.extend(["", "## 命中对白", ""])
    if not rows:
        lines.append("（未找到匹配剧情，可尝试缩短关键词或减少筛选条件）")
    else:
        for idx, item in enumerate(rows, 1):
            origin = item.get("dialogue_origin")
            title = (
                origin["title"]
                if origin and origin.get("title")
                else clean_mission_name(item.get("mission_name"), item.get("chapter"), item.get("world"))
            )
            ver = "对白版本待核实" if origin else format_version(item.get("version"), item.get("version_status"))
            speaker = clean_speaker(item.get("speaker"), str(item.get("kind") or ""))
            text = clean_display_text(item.get("display_text") or item.get("text") or "").replace("\n", " / ")
            lines.append(f"{idx}. **{title}**（{item.get('world') or '剧情对白'} · {ver}）")
            lines.append(f"   - **{speaker}**：{text}")
            lines.append(f"   - [上下文]({item['context_url']}) · [引用原文]({item['share_url']})")
            if item.get("context"):
                lines.append("   - 前后文：" + item.get("order_notice", "按剧本顺序，分支可能互斥。"))
                for entry in item["context"]:
                    tag = "命中" if entry["is_anchor"] else "选项" if entry["kind"] == "option" else ""
                    label = f"[{tag}] " if tag else ""
                    line_text = entry["text"].replace("\n", " / ")
                    lines.append(f"     - {label}{entry['speaker']}：{line_text}")
    if result.get("next_url"):
        lines.extend(["", f"[下一页]({result['next_url']})"])

    return "\n".join(lines) + "\n"


def render_search_html(result: dict[str, Any], *, query: str, prefix: str) -> str:
    """No-script search page. Treat all query and archive content as plain text."""
    e = html.escape
    title = e(query or "按条件浏览")
    parts = [
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        f'<title>{title} · 星轨档案</title>',
        '<style>body{max-width:48rem;margin:3rem auto;padding:0 1rem;font:16px/1.8 system-ui;'
        'color:#232942;background:#f8f9fc;overflow-wrap:anywhere}a{color:#3454a3}article{background:white;'
        'padding:1rem 1.4rem;margin:1rem 0;border:1px solid #dde2ef;border-radius:12px}h2{font-size:1.1rem}'
        'input,button{font:inherit;padding:.25rem .6rem;max-width:65%}mark{background:#ffedb6}</style></head><body>',
        f'<nav><a href="{e(prefix)}">星轨档案</a> · <a href="{e(prefix)}llms.txt">AI 检索指南</a></nav>',
        f'<main><h1>{title}</h1><form method="get" action="{e(prefix)}api/v1/search">',
        f'<input aria-label="关键词" name="q" required maxlength="1000" value="{e(query)}">',
        '<input type="hidden" name="format" value="html"><input type="hidden" name="context" value="2">',
        '<input type="hidden" name="limit" value="5"><button>检索</button></form>',
        f'<p>共 {result["total"]} 条相关结果，前后文中的分支可能互斥。</p>',
    ]
    if result.get("notice"):
        parts.append(f'<p>{e(result["notice"])}</p>')
    for mission in result["matched_missions"]:
        parts.append(f'<p>同名任务 · <a href="{e(mission["share_url"])}">{e(mission["mission_name"])}</a></p>')
    if not result["results"]:
        parts.append("<p>未找到对白，请缩短关键词或尝试角色全名。</p>")
    for row in result["results"]:
        origin = row.get("dialogue_origin")
        name = (origin or {}).get("title") or clean_mission_name(row.get("mission_name"), row.get("chapter"), row.get("world"))
        version = "对白版本待核实" if origin else format_version(row.get("version"), row.get("version_status"))
        parts.append(f'<article><h2>{e(name)} · {e(version)}</h2>')
        if row.get("context"):
            if notice := row.get("order_notice"):
                parts.append(f"<p>{e(notice)}</p>")
            for line in row["context"]:
                text = e(line["speaker"] + "：" + line["text"])
                if line["is_anchor"]:
                    text = f"<mark>{text}</mark>"
                parts.append(f"<p>{text}</p>")
        else:
            speaker = clean_speaker(row.get("speaker"), row.get("kind") or "")
            text = clean_display_text(row.get("display_text") or row.get("text"))
            parts.append(f'<p>{e(speaker)}：{e(text)}</p>')
        url = e(row["share_url"])
        parts.append(f'<a href="{url}&amp;preview=1">查看前后文</a> · <a href="{url}">引用原文</a></article>')
    if result.get("next_url"):
        parts.append(f'<a rel="next" href="{e(result["next_url"])}">下一页</a>')
    return "".join(parts) + "</main></body></html>"


def render_mission_html(context: dict[str, Any], *, public_readonly: bool, prefix: str) -> str:
    """Render a lightweight, self-contained HTML preview page for AI fetchers and social cards."""
    mission = context["mission"]
    window = context["window"]
    title = mission["name"]
    meta_parts = [
        mission.get("world") or "剧情对白",
        mission.get("chapter") if mission.get("chapter") and mission.get("chapter") != title else "",
        mission.get("type_label") or "",
        mission.get("version_display") or "",
    ]
    meta_line = " · ".join(part for part in meta_parts if part)

    anchor_line = next((item for item in context["lines"] if item.get("is_anchor")), None)
    summary_line = anchor_line or (context["lines"][0] if context["lines"] else None)
    if summary_line:
        desc_raw = f"{meta_line}｜{summary_line['speaker']}：{summary_line['text']}"
    else:
        desc_raw = f"{title}（{meta_line}）— 星轨档案《崩坏：星穹铁道》剧情原文预览"
    description = desc_raw.replace("\n", " ")[:180]

    e = html.escape
    robots_meta = '<meta name="robots" content="index, follow" />' if public_readonly else '<meta name="robots" content="noindex, nofollow" />'
    md_url = context["share_url"] + ("&format=markdown" if "?" in context["share_url"] else "?format=markdown")
    api_params: dict[str, str] = {"before": "15", "after": "15"}
    if context.get("anchor_line_id"):
        api_params["line_id"] = str(context["anchor_line_id"])
    if context.get("snapshot"):
        api_params["snapshot"] = str(context["snapshot"])
    api_context_url = f"{prefix}api/v1/missions/{quote(str(mission['id']), safe='')}/context?{urlencode(api_params)}"

    dialogue_items: list[str] = []
    for line in context["lines"]:
        if line.get("scene_label"):
            dialogue_items.append(f'<p class="scene-label">{e(str(line["scene_label"]))}</p>')
        classes = ["line"]
        if line.get("is_anchor"):
            classes.append("hit")
        if "option" in str(line.get("kind") or ""):
            classes.append("option")
        badges = []
        if line.get("is_anchor"):
            badges.append('<span class="badge hit-badge">命中原句</span>')
        if "option" in str(line.get("kind") or ""):
            badges.append('<span class="badge option-badge">玩家选项</span>')
        text_html = e(str(line.get("text") or "")).replace("\n", "<br />")
        dialogue_items.append(
            f'<article id="line-{e(str(line.get("id") or ""))}" class="{" ".join(classes)}">'
            f'<div class="speaker">{e(str(line["speaker"]))}{"".join(badges)}</div>'
            f'<p class="text">{text_html}</p>'
            "</article>"
        )

    origin_html = ""
    if origin := mission.get("dialogue_origin"):
        names = " / ".join(item.get("name", "") for item in origin.get("origins", []) if item.get("name"))
        if names:
            origin_html = f'<p class="notice">多个出处：{e(names)}</p>'

    order_html = f'<p class="notice">{e(mission["order_notice"])}</p>' if mission.get("order_notice") else ""
    missing_html = (
        '<p class="notice">提示：此快照中找不到目标台词 ID，以下展示任务开头上下文。</p>'
        if context.get("anchor_missing")
        else ""
    )

    range_text = (
        f"第 {window['start'] + 1}–{window['end']} 句 / 共 {context['total_lines']} 句"
        if window["count"]
        else f"共 {context['total_lines']} 句"
    )
    body_html = "\n".join(dialogue_items) if dialogue_items else '<p class="notice">该范围暂无台词记录。</p>'
    reader_url_js = json.dumps(context["reader_url"]).replace("</", "<\\/")

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="color-scheme" content="light dark" />
  {robots_meta}
  <title>{e(title)} · 星轨档案</title>
  <meta name="description" content="{e(description)}" />
  <meta property="og:type" content="article" />
  <meta property="og:title" content="{e(title)} · 星轨档案" />
  <meta property="og:description" content="{e(description)}" />
  <link rel="alternate" type="text/markdown" title="Markdown 上下文" href="{e(md_url)}" />
  <link rel="alternate" type="application/json" title="JSON 上下文" href="{e(api_context_url)}" />
  <script>
    (function () {{
      var p = new URLSearchParams(location.search);
      if (p.get("preview") === "1" || p.get("format")) return;
      var ua = navigator.userAgent || "";
      if (/bot|crawl|spider|slurp|facebookexternalhit|discordbot|telegrambot|chatgpt-user|oai-searchbot|claudebot|claude-web|perplexity|applebot|bingpreview|headlesschrome/i.test(ua)) return;
      location.replace({reader_url_js});
    }})();
  </script>
  <style>
    :root {{ color-scheme: light dark; --bg: #f7f8fb; --card: #ffffff; --text: #1b2230; --muted: #5b6577; --border: #dde3ee; --accent: #3b5ccc; --hit-bg: #eef3ff; }}
    @media (prefers-color-scheme: dark) {{
      :root {{ --bg: #0f131a; --card: #171d27; --text: #e8edf5; --muted: #9aa6ba; --border: #283244; --accent: #7da2ff; --hit-bg: #1c2942; }}
    }}
    * {{ box-sizing: border-box; }}
    body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; background: var(--bg); color: var(--text); line-height: 1.7; }}
    main {{ max-width: 820px; margin: 0 auto; padding: 24px 16px 48px; }}
    header {{ background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 20px; margin-bottom: 18px; }}
    .brand {{ font-size: 13px; color: var(--muted); text-decoration: none; }}
    h1 {{ margin: 8px 0 6px; font-size: 24px; line-height: 1.35; }}
    .meta {{ margin: 0 0 14px; color: var(--muted); font-size: 14px; }}
    .actions {{ display: flex; flex-wrap: wrap; gap: 10px; }}
    .btn {{ display: inline-block; padding: 8px 14px; border-radius: 8px; text-decoration: none; font-size: 14px; border: 1px solid var(--border); color: var(--text); background: transparent; }}
    .btn.primary {{ background: var(--accent); border-color: var(--accent); color: #fff; font-weight: 600; }}
    .notice {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 10px 14px; color: var(--muted); font-size: 14px; }}
    .scene-label {{ margin: 18px 0 8px; font-size: 13px; font-weight: 600; color: var(--muted); }}
    .line {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 12px 16px; margin-bottom: 10px; }}
    .line.hit {{ border-color: var(--accent); background: var(--hit-bg); }}
    .line.option {{ border-style: dashed; }}
    .speaker {{ font-weight: 600; font-size: 14px; margin-bottom: 4px; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
    .text {{ margin: 0; white-space: normal; }}
    .badge {{ font-size: 12px; font-weight: 500; padding: 1px 7px; border-radius: 999px; border: 1px solid var(--border); color: var(--muted); }}
    .hit-badge {{ border-color: var(--accent); color: var(--accent); }}
    footer {{ margin-top: 24px; color: var(--muted); font-size: 13px; display: flex; flex-wrap: wrap; gap: 12px; justify-content: space-between; }}
    footer a {{ color: var(--accent); text-decoration: none; }}
  </style>
</head>
<body>
  <main>
    <header>
      <a class="brand" href="{e(prefix)}">✦ 星轨档案 · 崩坏：星穹铁道剧情检索</a>
      <h1>{e(title)}</h1>
      <p class="meta">{e(meta_line)} · {e(range_text)}</p>
      <div class="actions">
        <a class="btn primary" href="{e(context['reader_url'])}">在交互阅读器中打开完整任务与分支 →</a>
        <a class="btn" href="{e(md_url)}">Markdown 文本</a>
        <a class="btn" href="{e(api_context_url)}">JSON 上下文</a>
      </div>
    </header>
    {origin_html}
    {order_html}
    {missing_html}
    <section aria-label="剧情上下文">
      {body_html}
    </section>
    <footer>
      <span>任务 ID：{e(str(mission['id']))} · 快照：{e(str(context['snapshot']))}</span>
      <span><a href="{e(prefix)}llms.txt">AI 接口说明 (llms.txt)</a> · <a href="{e(prefix)}">返回检索首页</a></span>
    </footer>
  </main>
</body>
</html>
"""


def render_llms_txt(
    *,
    prefix: str,
    version: str,
    search_per_minute: int,
    mission_per_minute: int = 120,
    embedding_model: str = "BAAI/bge-m3",
    embedding_dimension: int = 1024,
) -> str:
    model_name = embedding_model or "BAAI/bge-m3"
    dim_note = f"{embedding_dimension} 维" if embedding_dimension else "与当前索引一致的维度"
    return f"""# 星轨档案 · StarRail Story Archive

> 《崩坏：星穹铁道》中文剧情、台词、出处与剧情 CG 检索服务（v{version}）。
> 本文件面向 AI Agent 与自动化工具，列出公开只读接口与推荐用法。

## 一次请求查原句和出处

[试查「生命因何而沉睡」]({prefix}api/v1/search?q={quote("生命因何而沉睡")}&limit=3&context=2&format=markdown) · [OpenAPI]({prefix}api/v1/openapi.json)

只支持网页阅读的工具可选 [HTML 结果]({prefix}api/v1/search?q={quote("生命因何而沉睡")}&limit=3&context=2&format=html)。用 GET 请求上面的搜索地址，把 q 换成原句中的几个关键词即可。无需登录、密钥、JavaScript 或额外请求头。context=2 会展开首条命中前后各两句，范围 0–10。JSON 调用可把 format 改为 json，读取 results[0].context、results[0].share_url 和 results[0].context_url。引用时保留 share_url 中的快照和行号。相关结果不一定是原句，请核对说话人、原文和分支。找不到时可先缩短关键词或拆成空格分词。下一页使用 next_url。

## 快速使用建议

- **剧情查原句/明确关键词**：首选 `mode=text`（免密钥、速度快、准确度高，支持空格分词与常见角色外号如 `老杨`→`瓦尔特`、`萨姆`→`流萤`）。
- **剧情查模糊情节**：当用户记不清原话或关键词搜不到时，使用 `mode=hybrid` 混合语义搜索（需提供 `X-HSR-Embedding-Key` 或 `query_vector`；未提供凭据时自动退回文字搜索）。
- **查剧情 CG（推荐混合语义）**：画面描述说法发散（如“抬手”与“举起右手”），优先带 `X-HSR-Embedding-Key` 或 `query_vector` 调用 `POST {prefix}api/v1/cg/search`；若已知台词或任务，先查剧情拿到 `mission_id` 再按任务反查 CG（纯筛选无需密钥）。
- **省 Token 读取上下文**：拿到 `mission_id` 和 `line_id` 后，优先调用 `{prefix}api/v1/missions/{{mission_id}}/context` 并传入 `format=markdown`（或 `Accept: text/markdown`），默认返回命中句前后 15 句紧凑剧本，避免拉取上千句原始 JSON。

## 公开只读接口（剧情）

- **关键词搜索（GET）**
  `GET {prefix}api/v1/search?q=生命因何而沉睡&mode=text&limit=10`
  可选参数：`q`（或 `query`）、`mode`（`text` | `hybrid`，默认 `text`）、`world`、`version`、`type`（`Main` | `Branch` | `Companion` | `Daily` | `Interlude` | `Gap`）、`character`、`mission_id`、`limit`（1–100，默认 20）、`offset`（0–1000）、`snapshot`、`format`（`json` | `markdown`）。
- **关键词 / 混合语义搜索（POST）**
  `POST {prefix}api/v1/search`（JSON body：`query`, `mode`, `filters`, `limit`, `offset`, `snapshot`, `query_vector`）。
- **紧凑剧情上下文（推荐）**
  `GET {prefix}api/v1/missions/{{mission_id}}/context?line_id={{line_id}}&before=15&after=15&format=markdown`
  可选参数：`line_id`、`script`、`snapshot`、`before`（0–60，默认 15）、`after`（0–60，默认 15）、`format`（`json` | `markdown`）。
- **分享与可读直达页（AI 与人类通用）**
  `GET {prefix}m/{{mission_id}}?line={{line_id}}&snapshot={{snapshot}}`
  普通浏览器打开自动进入完整交互阅读器；无 JS 抓取器、爬虫或带 `?preview=1` 可直接读取语义化 HTML 摘要；带 `Accept: text/markdown` 或 `?format=markdown` 直接输出 Markdown。
- **完整任务原始数据**
  `GET {prefix}api/v1/missions/{{mission_id}}?line_id={{line_id}}&offset=0&limit=1000`
- **筛选目录与角色检索**
  - `GET {prefix}api/v1/catalog`（返回全部可选世界、版本、任务类型和热门角色）
  - `GET {prefix}api/v1/characters?q=三月&limit=50`（支持别名搜索角色全称）
- **随机抽取一条台词**
  `POST {prefix}api/v1/random`（JSON body：`filters`, `recent_line_ids`）
- **站点状态与公开接口定义**
  - `GET {prefix}api/v1/status`（含剧情与 CG 索引状态、模型、维度与 `index_identity` 参数）
  - `GET {prefix}api/v1/openapi.json`（仅包含公开只读接口 Schema）

## 剧情 CG 检索接口

- **按画面、动作、角色、版本或任务检索 CG（POST）**
  `POST {prefix}api/v1/cg/search`
  JSON body：`query`（画面/物件/动作描述，可留空仅按条件浏览）、`character`（角色名，支持外号与形态简称）、`version`（版本）、`mission_id`（从剧情检索拿到的任务 ID，用于按剧情反查 CG）、`limit`（1–24）、`offset`、`cg_revision`、`snapshot`、`query_vector`。
  示例：`{{"query":"直播 弹幕","character":"桂乃芬"}}` 或 `{{"mission_id":"100"}}`。
  附带请求头 `X-HSR-Embedding-Key`（或 `query_vector`）自动走混合语义搜索；无凭据或仅按条件筛选时自动走关键词，看返回的 `search_mode` 和 `notice` 确认实际模式。
  返回按原片分组，每组包含 `video_id`、`filename`（原片文件名）、`version`、`hits[]`（含 `image_key`、`time_ms`、`description`、`caption`、`story_target`）。
- **查看 CG 全片关键帧时间轴与附近镜头（GET）**
  `GET {prefix}api/v1/cg/frames/{{video_id}}?cg_revision={{cg_revision}}&snapshot={{snapshot}}`
- **获取可用 CG 筛选选项（角色 / 版本 / 剧情）**
  `GET {prefix}api/v1/cg/filters`
- **CG 截图直链格式**
  `{prefix}api/v1/cg/images/{{cg_revision}}/{{image_key}}`
- **找 CG 推荐步骤与回答规范**
  1. 已知台词或任务时，先查剧情拿到 `mission_id`，再传给 CG 接口按任务反查；仅有画面线索时，把角色/版本放进 `character`/`version`，`query` 保留显眼物件、颜色和动作。
  2. 相似画面较多时，读取全片关键帧核对前后镜头描述和字幕。
  3. 回复用户时给出**原片文件名（`filename`）、时间点（`time_ms` 换算为分:秒）和截图链接**；有歧义时给出多个候选；若命中含 `story_target`，可进一步查关联剧情上下文。

## 语义搜索（`mode=hybrid` / CG 混合检索）配置指引

当前剧情与 CG 共用语义索引模型 **`{model_name}`**（{dim_note}，实时参数以 `GET {prefix}api/v1/status` 中的 `embedding` 字段为准）。如需启用语义/混合搜索，有两种免服务端密钥的调用方式：

1. **方式一：请求头传入个人硅基流动 API Key 由本站内存代发（最方便）**
   - 调用 `POST {prefix}api/v1/search`（`"mode": "hybrid"`）或 `POST {prefix}api/v1/cg/search`，在请求头附带 `X-HSR-Embedding-Key: <你的硅基流动 API Key>`（不加 `Bearer`，亦兼容 `X-Embedding-Key`）。
   - 该密钥仅在当次请求的内存中使用，不落盘、不写入日志、不长期保存。
2. **方式二：调用方自行向量化后传 `query_vector`（兼容任意平台，无需将密钥发给本站）**
   - 调用提供 `{model_name}` 的 OpenAI Embeddings 兼容接口（例如硅基流动 `https://api.siliconflow.cn/v1/embeddings`，或 Cloudflare Workers AI 等兼容接口），以 `model: "{model_name}"`、`encoding_format: "float"` 获取查询向量。
   - 调用 `POST {prefix}api/v1/search`（`"mode": "hybrid"`）或 `POST {prefix}api/v1/cg/search`，传入 `"query_vector": [...]`。

**获取 API Key 示例（硅基流动）**：
- 打开 `https://cloud.siliconflow.cn` 注册登录并完成实名认证 → 在「API 密钥」页面新建并复制 Key。
- 硅基流动标准版 `{model_name}` 通常提供免费额度（具体以平台最新政策为准）；图文申请教程：`https://jahsehxx.dpdns.org/posts/siliconflow-api-key-guide/`。

## 分享链接格式

- **通用分享链接（推荐发给人类或 AI）**：`{prefix}m/{{mission_id}}?line={{line_id}}&snapshot={{snapshot}}`
- **强制静态 HTML 预览**：`{prefix}m/{{mission_id}}?line={{line_id}}&snapshot={{snapshot}}&preview=1`
- **交互阅读器深链**：`{prefix}#/search?mission={{mission_id}}&line={{line_id}}&snapshot={{snapshot}}`

## 限流与内容声明

- 公开搜索按来源 IP 限流（当前约 {search_per_minute} 次/分钟），任务与预览读取约 {mission_per_minute} 次/分钟；如收到 `429`，请遵守响应头 `Retry-After` 等待后重试。
- 原始游戏剧情文本与游戏相关素材著作权归米哈游（miHoYo / HoYoverse）及相关权利人所有，本服务仅用于实时检索、查阅与考据引用，请勿进行全库批量抓取。
"""


def render_robots_txt(*, public_readonly: bool, prefix: str) -> str:
    if not public_readonly:
        return "User-agent: *\nDisallow: /\n"
    return (
        "User-agent: *\n"
        f"Disallow: {prefix}api/v1/admin/\n"
        f"Disallow: {prefix}api/v1/auth/\n"
        f"Disallow: {prefix}api/v1/feedback\n"
        f"Disallow: {prefix}assets/admin-\n"
        f"Disallow: {prefix}mcp$\n"
        "\n"
        "User-agent: CCBot\n"
        "Disallow: /\n"
        "\n"
        f"# AI guide: {prefix}llms.txt\n"
    )


def build_public_openapi(app: FastAPI, *, version: str, prefix: str = "/") -> dict[str, Any]:
    """Generate an OpenAPI schema strictly restricted to public read-only routes."""
    public_routes = [
        route
        for route in app.routes
        if getattr(route, "path", None) in PUBLIC_OPENAPI_PATHS
    ]
    spec = get_openapi(
        title="星轨档案 · 公开只读检索 API",
        version=version,
        description="《崩坏：星穹铁道》中文剧情、台词与版本只读检索接口。免密钥推荐使用 mode=text。",
        servers=[{"url": prefix.rstrip("/") or "/"}],
        routes=public_routes,
    )
    search = spec["paths"]["/api/v1/search"]["get"]
    search["description"] = "免密钥。传 q、limit=3、context=2 可一次获取原句、首条前后文和引用链接。"
    search["responses"]["200"]["content"] = {
        "text/markdown": {"schema": {"type": "string"}},
        "text/html": {"schema": {"type": "string"}},
        "application/json": {"schema": {"type": "object", "properties": {
            "total": {"type": "integer"}, "snapshot": {"type": "string"},
            "next_url": {"type": ["string", "null"]},
            "results": {"type": "array", "items": {"type": "object", "properties": {
                **{k: {"type": "string"} for k in ("mission_id", "line_id", "speaker", "text",
                                                    "mission_name", "context_url", "share_url")},
                "context": {"type": "array", "items": {"type": "object", "properties": {
                    "speaker": {"type": "string"}, "text": {"type": "string"}, "is_anchor": {"type": "boolean"},
                }}},
            }}},
        }}},
    }
    for path in ("/api/v1/missions/{identifier}/context", "/m/{identifier}"):
        content = spec["paths"][path]["get"]["responses"]["200"]["content"]
        content["text/markdown"] = {"schema": {"type": "string"}}
        if path.startswith("/m/"):
            content.pop("application/json", None)
            content["text/html"] = {"schema": {"type": "string"}}
    return spec
