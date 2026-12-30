"""Read an independent CG index and rank verified frames and actions."""
from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import sqlite_vec

from .data import normalize_text, search_tokens
from .cg_build import _visual_aliases
from .runtime import db_connect, read_info
from .search import ALIASES, expand_query

REVISION_PATTERN = r"[a-f0-9]{24}"
IMAGE_PATTERN = r"[a-f0-9]{32}"
_LISTS = {"frame": ("frames", "frame_fts", "frame_vectors"), "action": ("actions", "action_fts", "action_vectors")}
_LOGGER = logging.getLogger(__name__)
_STOP_WORDS = re.compile(r"(?:画面里|那一段|的是|里面|出现|场景|镜头|画面|那段|一个|一下|之后|后来|然后|随后|准备|先|再|想找)")
_ORDER_BOUNDARY = re.compile(r"随后|之后|接着|然后|再(?=\S)")
_FORM_NAME = re.compile(r"([\w]+)[•·・(（]([\w]+)[)）]?$")
_FORM_ALIASES = {
    "饮月": ("丹恒", "饮月"), "腾荒": ("丹恒", "腾荒"),
    "末光": ("流萤", "末光"), "萨姆": ("流萤", "萨姆"),
    "三月七巡猎": ("三月七", "巡猎"), "三月七存护": ("三月七", "存护"),
    "巡猎三月": ("三月七", "巡猎"), "存护三月": ("三月七", "存护"),
    "开拓者终末": ("开拓者", "终末"), "开拓者记忆": ("开拓者", "记忆"),
    "开拓者同谐": ("开拓者", "同谐"), "开拓者毁灭": ("开拓者", "毁灭"),
    "开拓者存护": ("开拓者", "存护"),
}


@dataclass(frozen=True)
class Release:
    revision: str
    database: Path
    stats: dict
    embedding: dict
    form_aliases: tuple[tuple[str, tuple[str, str]], ...]
    people: frozenset[str] = frozenset()
    frame_counts: dict[str, int] = field(default_factory=dict, compare=False)

    def status(self, semantic_ready: bool) -> dict:
        return {
            "ready": self.stats["frame_count"] > 0, "semantic_ready": semantic_ready,
            "revision": self.revision, "video_count": self.stats["video_count"],
            "frame_count": self.stats["frame_count"],
        }


def unavailable_status() -> dict:
    return {"ready": False, "semantic_ready": False, "revision": "", "video_count": 0, "frame_count": 0}


@lru_cache(maxsize=8)
def _release_metadata(database: Path, fingerprint: tuple[int, int, int]) -> tuple[dict, dict, tuple, frozenset[str], dict[str, int]]:
    # The fingerprint invalidates inspection if a file is replaced under the same path.
    with db_connect(database, readonly=True) as connection:
        info = {key: json.loads(value) for key, value in connection.execute(
            "SELECT key,value FROM info WHERE key IN ('stats','embedding')"
        )}
        stats = info["stats"]
        for key in ("video_count", "frame_count", "action_count"):
            if type(stats[key]) is not int or stats[key] < 0:
                raise ValueError("CG 计数无效")
        embedding = info.get("embedding", {})
        if not isinstance(embedding, dict):
            raise ValueError("CG 索引配置无效")
        if embedding:
            dimension = embedding.get("dimension")
            if type(dimension) is not int or not 1 <= dimension <= 32768 or not embedding.get("signature"):
                raise ValueError("CG 向量维度无效")
            for kind, (_, _, table) in _LISTS.items():
                count = stats[kind + "_count"]
                if not count:
                    continue
                try:
                    entries = connection.execute(f"SELECT COUNT(*),vec_length(embedding) FROM {table}").fetchone()
                except sqlite3.DatabaseError:
                    entries = (0, None)
                if entries[0] != count or entries[1] != dimension:
                    # A partial index can still support keyword queries.
                    embedding = {}
                    break
        frame_counts = dict(connection.execute("SELECT video_id,count(*) FROM frames GROUP BY video_id"))
        people_names = set()
        aliases = dict(_FORM_ALIASES)
        for (people,) in connection.execute("SELECT DISTINCT people FROM frames UNION SELECT DISTINCT people FROM actions"):
            for label in (people or "").split():
                name = _compact(label)
                if len(name) >= 2:
                    people_names.add(name)
                match = _FORM_NAME.fullmatch(label)
                if match and _compact(label) != "阮梅":
                    aliases[_compact(label)] = tuple(_compact(name) for name in match.groups())
    return stats, embedding, tuple(aliases.items()), frozenset(people_names), frame_counts


def load_release(database: Path, revision: str) -> Release:
    stat = database.stat()
    stats, embedding, aliases, people, counts = _release_metadata(database, (stat.st_mtime_ns, stat.st_size, stat.st_ino))
    return Release(revision, database, stats, embedding, aliases, people, counts)


def active_release(root: Path) -> Release | None:
    cg_root = root.resolve() / "cg"
    try:
        revision = json.loads((cg_root / "current.json").read_text(encoding="utf-8"))["revision"]
        if not isinstance(revision, str) or not re.fullmatch(REVISION_PATTERN, revision):
            return None
        location = cg_root / "releases" / revision
        database = location / "cg.db"
        if not database.is_file() or database.resolve() != database:
            return None
        return load_release(database, revision)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, KeyError, sqlite3.DatabaseError):
        _LOGGER.warning("CG 数据包无法读取")
        return None


def compatible_embeddings(release: Release, story_path: Path | None, state: dict) -> bool:
    if not release.embedding or not story_path:
        return False
    if not state["index_ready"]:
        return False
    story = read_info(story_path, "embedding", {})
    return all(release.embedding.get(key) == story.get(key) for key in (
        "signature", "model", "identity", "dimension", "request_dimensions",
    ))


def published_image(release: Release, image_key: str) -> Path | None:
    if not re.fullmatch(IMAGE_PATTERN, image_key):
        return None
    image = release.database.parent / "images" / (image_key + ".webp")
    if not image.is_file() or image.resolve() != image:
        return None
    with db_connect(release.database, readonly=True) as connection:
        listed = connection.execute("SELECT 1 FROM frames WHERE image_key=? LIMIT 1", (image_key,)).fetchone()
    return image if listed else None


def _compact(value: str) -> str:
    return "".join(re.findall(r"[\u3400-\u9fff]+|[a-z0-9]+", normalize_text(value).lower()))


def _form_terms(query: str, release: Release) -> list[tuple[str, str]]:
    compact = _compact(query)
    return list(dict.fromkeys(value for alias, value in release.form_aliases if alias in compact))


def _query_terms(query: str) -> set[str]:
    tokens = search_tokens(_STOP_WORDS.sub(" ", query)).split()
    bigrams = {token for token in tokens if len(token) >= 2}
    return bigrams or set(tokens)


def _lexical_candidates(connection: sqlite3.Connection, table: str, terms: set[str], limit: int,
                        scope: list[int] | None = None) -> list[int]:
    if not terms or scope == []:
        return []
    expression = " OR ".join(f'"{term}"' for term in sorted(terms))
    # Unary + keeps SQLite from rerunning the entire MATCH query once per scoped ID.
    clause = "AND +rowid IN (SELECT value FROM json_each(?))" if scope is not None else ""
    args = (expression, json.dumps(scope), limit) if clause else (expression, limit)
    return [row["rowid"] for row in connection.execute(
        f"SELECT rowid FROM {table} WHERE {table} MATCH ? {clause} ORDER BY rank, rowid LIMIT ?", args,
    )]


def _vector_candidates(connection: sqlite3.Connection, table: str, vector: bytes | None, count: int,
                       limit: int, scope: list[int] | None = None) -> dict[int, float]:
    if vector is None or not count or scope == []:
        return {}
    clause = "AND id IN (SELECT value FROM json_each(?))" if scope is not None else ""
    args = (vector, min(count, limit))
    rows = connection.execute(
        f"SELECT id,distance FROM {table} WHERE embedding MATCH ? AND k=? {clause} ORDER BY distance",
        (*args, json.dumps(scope)) if clause else args,
    )
    # Stabilize ties across repeated pagination requests.
    sorted_rows = sorted(rows, key=lambda row: (row["distance"], row["id"]))
    return {row["id"]: 1. - row["distance"] for row in sorted_rows}


def _rows(connection: sqlite3.Connection, kind: str, identifiers: list[int]) -> list[dict]:
    if not identifiers:
        return []
    placeholders = ",".join("?" for _ in identifiers)
    base = (
        "SELECT f.id AS frame_id, f.image_key,f.time_ms,f.caption,f.story_target,"
        "v.video_id,v.filename,v.version,"
    )
    if kind == "frame":
        statement = (
            base + "f.id,f.description,f.people,NULL AS start_ms,NULL AS end_ms "
            "FROM frames f JOIN videos v ON v.video_id=f.video_id "
            f"WHERE f.id IN ({placeholders})"
        )
    else:
        statement = (
            base + "a.id,a.description,a.people,a.start_ms,a.end_ms "
            "FROM actions a JOIN frames f ON f.id=a.frame_id JOIN videos v ON v.video_id=f.video_id "
            f"WHERE a.id IN ({placeholders})"
        )
    return [dict(row) for row in connection.execute(statement, identifiers)]


def _form_matches(people: str, forms: list[tuple[str, str]]) -> int:
    if not forms:
        return 0
    labels = [_compact(label) for label in people.split()]
    return sum(any(person + form == label for label in labels) for person, form in forms)


def _ordered_match(query: str, description: str) -> float:
    if not _ORDER_BOUNDARY.search(query):
        return 0.
    steps = [_features(part) for part in _ORDER_BOUNDARY.split(query)]
    if len(steps) < 2:
        return 0.
    clauses = [_features(part) for part in re.split(r"[，、；。,.!?]|随后|之后|接着|然后", description)]
    if len(clauses) < 2:
        return 0.
    positions = []
    for step in steps:
        counts = [len(step & clause) for clause in clauses]
        score = max(counts)
        if not score or counts.count(score) != 1:
            return 0.
        positions.append(counts.index(score))
    if len(set(positions)) != len(positions):
        return 0.
    return .025 if positions == sorted(positions) else -.025


# Normalize only visual concepts, never captions or the text returned to readers.
_CONCEPTS = (
    ("抬手", "举起手", "抬起手", "举手", "举起右手", "抬起右手", "举起左手", "抬起左手"),
    ("双手", "两只手", "两手"), ("手臂", "胳膊"), ("双臂", "两只胳膊", "两条手臂"),
    ("张开", "展开", "张开了"), ("头顶", "头上方"), ("仰头", "仰起头", "抬头", "仰起脸"),
    ("低头", "垂首", "低下头"), ("回头", "回首", "回过头"), ("转身", "转过身"),
    ("闭眼", "闭上眼睛", "闭着眼睛", "双眼紧闭", "闭目", "双眼闭起", "双目紧闭", "闭着眼", "合上双眼", "闭上眼"),
    ("睁眼", "睁开眼睛", "睁开双眼"), ("微笑", "浅笑", "面带笑容"),
    ("挥剑", "挥动长剑", "挥动剑"), ("长剑", "宝剑"), ("挥刀", "挥动长刀"),
    ("跑过", "奔跑", "跑动", "奔向", "冲过去"), ("跃起", "跳起", "跳起来"),
    ("悬浮", "漂浮", "飘浮", "浮空", "飘在", "漂在"), ("爆炸", "炸开", "炸出", "爆开"),
    ("碎片", "碎块", "碎屑"), ("光点", "光粒"), ("闪电", "电弧", "雷电", "电光"),
    ("火焰", "烈焰", "火光"), ("旋涡", "漩涡"), ("旋转", "转动"),
    ("俯拍", "俯视", "从上往下", "从上面拍", "俯瞰"), ("仰拍", "仰视", "从下往上", "从下面拍"),
    ("背影", "背对镜头", "背身", "背向镜头"), ("拉远", "远拉", "后拉", "镜头后退"),
    ("巨型", "巨大", "巨大的", "很大的", "超大", "庞大"), ("圆环", "圆圈", "环形"),
    ("台阶", "阶梯", "楼梯", "石阶"), ("柱子", "圆柱", "石柱", "立柱"), ("帷幕", "帘幕", "幕布"),
    ("红毯", "红地毯"), ("卡牌", "纸牌", "方牌", "扑克牌"),
    ("光球", "光团", "发光的球"), ("圆球", "球体", "小球"), ("发光", "发亮", "闪着光"),
    ("双眼", "眼睛", "眼眸"), ("帽子", "礼帽", "檐帽"), ("头冠", "王冠", "皇冠"),
    ("蓝焰", "蓝火", "蓝火焰"), ("红焰", "红火焰"), ("红光", "红亮光"),
    ("交叉", "相交", "交叠"), ("持剑", "握剑", "拿剑"), ("拔剑", "抽剑"),
    ("长枪", "长矛"), ("冲刺", "冲向", "冲来", "冲过来", "冲出去"), ("俯身", "弯腰", "低着身子"),
    ("列车", "火车"), ("飞船", "星舰"), ("机械", "机器"), ("铠甲", "盔甲", "装甲"),
    ("少女", "女孩子", "女生", "女孩"), ("男子", "男生", "男人", "男性"),
    ("女子", "女性", "女人"), ("男孩", "男孩子", "男童"), ("两人", "两个人", "二人", "双人"),
)
_EQUIV = {word: group[0] for group in _CONCEPTS for word in group}
_EQUIV_RE = re.compile("|".join(sorted(_EQUIV, key=len, reverse=True)))
_HAIR = re.compile(r"([银金黄红粉紫蓝灰白黑棕绿青橙])色?(?:的)?(?:头发|长发|短发|发丝|发)")
_COLOUR = re.compile(r"([银金黄红粉紫蓝灰白黑棕绿青橙])色(?:的)?")
_GENERIC = set("画面 镜头 背景 前景 右侧 左侧 中央 中间 一名 一位 一个 一只 一条 一双 一团 一道 一个 两个 前方 身后 左边 右边 出现 站在 空中 位于 旁边 身边 面前 上方 下方 后面 下面 上面 一些 只有 然后 随后".split())


@lru_cache(maxsize=8192)
def _concept_text(value: str) -> str:
    value = _HAIR.sub(r"\1发", value)
    value = _COLOUR.sub(r"\1", value)
    return _EQUIV_RE.sub(lambda match: _EQUIV[match[0]], value)


def _features(value: str) -> set[str]:
    return {w for w in search_tokens(_concept_text(value)).split() if len(w) >= 2} - _GENERIC


_FILLER = frozenset("的了一是个有在和就把让着上下面从被来去都那这只里到也看她他它我像想还先后向前人很旁边中出又然后两画场景位于出现镜头身过正好不大时多")
_COLORS = frozenset("红橙黄绿青蓝紫黑白灰粉金银棕")


def _rerank(ranked: list, query: str, has_vector: bool) -> None:
    """Combine independent details, discounting generic words and long prose."""
    if not ranked:
        return
    cues = _features(query)
    chars = set(_compact(_STOP_WORDS.sub(" ", query))) - _FILLER
    # Single characters can refine an existing phrase or vector match.
    if len(chars) < 4:
        chars.clear()
    counts = Counter()
    nearby = defaultdict(list)
    matches = []
    for _, row in ranked:
        visual = row["description"] + " " + (row["people"] or "")
        text = _concept_text(visual)
        found = {word for word in cues if word in text}
        if has_vector or found:
            found.update(chars.intersection(visual))
        matches.append(found)
        counts.update(found)
        nearby[row["video_id"]].append((row["time_ms"], found, row["similarity"]))
    weights = {w: min(4., math.log1p(len(ranked) / n)) for w, n in counts.items()}

    def evidence(words: set[str]) -> float:
        return sum((1. if len(w) > 1 else .66 if w in _COLORS else .50)
                   * weights[w] ** .65 for w in sorted(words))

    for i, ((score, row), found) in enumerate(zip(ranked, matches)):
        support = set()
        similarity = row["similarity"]
        corroboration = similarity - .12
        for ms, words, sim in nearby[row["video_id"]]:
            if abs(ms - row["time_ms"]) <= 2000:
                support.update(words)
                if ms != row["time_ms"]:
                    corroboration = max(corroboration, sim)
        length = min(140, len(row["description"]))
        strength = (evidence(found) + .35 * evidence(support - found)) / (1 + .004 * (length - 60))
        detail = strength / (strength + 9)
        if has_vector and similarity and chars:
            # Combine phrase coverage with visible colours and rarer fragments.
            # A single colour by itself is not sufficient evidence.
            fragments = sum(weights[w] ** .7 * (.65 if w in _COLORS else .15)
                            for w in sorted(found) if len(w) == 1) if len(found) >= 2 else 0.
            lexical = 5 * detail + fragments + .1 * (len(found) + len(support))
            # A long caption and a long clip both get more chances at accidental matches.
            score += .016 * (lexical - .017 * length)
            score += .05 * (corroboration - similarity)
        elif not has_vector and chars:
            score += .009 * strength
        else:
            score += .020 * detail
        ranked[i] = score, row


def _story_targets(story_path: Path | None, snapshot: str, rows: list[dict]) -> dict[int, dict]:
    if not story_path or not snapshot:
        return {}
    candidates = {}
    for row in rows:
        if not row["story_target"]:
            continue
        try:
            target = json.loads(row["story_target"])
            if target["snapshot"] == snapshot and all(
                isinstance(target[key], str) and target[key] for key in ("line_id", "mission_id", "script")
            ):
                candidates[row["frame_id"]] = target
        except (TypeError, ValueError, KeyError):
            continue
    if not candidates:
        return {}
    ids = list(dict.fromkeys(target["line_id"] for target in candidates.values()))
    placeholders = ",".join("?" for _ in ids)
    with db_connect(story_path, readonly=True) as connection:
        found = {
            row["id"]: row for row in connection.execute(
                "SELECT l.id,l.mission_id,l.script,m.name FROM lines l JOIN missions m ON m.id=l.mission_id "
                f"WHERE l.id IN ({placeholders})", ids
            )
        }
    verified = {}
    for frame_id, target in candidates.items():
        row = found.get(target["line_id"])
        if row and row["mission_id"] == target["mission_id"] and row["script"] == target["script"]:
            verified[frame_id] = {
                "line_id": row["id"], "mission_id": row["mission_id"], "script": row["script"],
                "snapshot": snapshot, "mission_name": row["name"],
                "location": target.get("location", "caption"),
            }
    return verified


def _representatives(rows: list[dict]) -> list[dict]:
    """Prefer distinct moments before filling remaining slots with adjacent frames."""
    hits = [rows[0]]
    # Include an independent semantic alternative when literal overlap is misleading.
    alternatives = sorted(rows[1:], key=lambda row: -row["similarity"])
    for candidates, spacing, maximum in ((alternatives, 750, 2), (rows, 750, 3), (rows, 0, 3)):
        for row in candidates:
            if len(hits) >= maximum:
                break
            if any(row["frame_id"] == hit["frame_id"] or abs(hit["time_ms"] - row["time_ms"]) < spacing
                   or (row["people"] == hit["people"] and _compact(row["description"]) == _compact(hit["description"]))
                   for hit in hits):
                continue
            hits.append(row)
    return hits


def filter_options(release: Release, story_path: Path | None, snapshot: str) -> dict:
    with db_connect(release.database, readonly=True) as con:
        versions = [r[0] for r in con.execute("SELECT DISTINCT version FROM videos WHERE version != ''")]
        characters = {person for row in con.execute("SELECT people FROM frames UNION SELECT people FROM actions")
                      for person in (row[0] or "").split()}
        links = con.execute("SELECT min(id) AS frame_id,story_target FROM frames "
                            "WHERE story_target IS NOT NULL GROUP BY story_target").fetchall()
    verified = _story_targets(story_path, snapshot, links)
    missions = {t["mission_id"]: t["mission_name"] for t in verified.values()}
    return dict(cg_revision=release.revision, snapshot=snapshot, characters=sorted(characters),
                versions=sorted(versions, key=lambda v: (tuple(map(int, re.findall(r"\d+", v))), v), reverse=True),
                missions=[dict(mission_id=k, mission_name=v) for k, v in sorted(missions.items())])


def _hit(row, targets):
    return dict(image_key=row["image_key"], time_ms=row["time_ms"], match_kind=row["kind"],
                description=row["description"], people=(row["people"] or "").split(),
                evidence_start_ms=row["start_ms"], evidence_end_ms=row["end_ms"],
                story_target=targets.get(row["frame_id"]))


def timeline(release: Release, video_id: str, story_path: Path | None, snapshot: str) -> dict | None:
    with db_connect(release.database, readonly=True) as con:
        video = con.execute("SELECT video_id,filename,version,duration_ms FROM videos WHERE video_id=?",
                            (video_id,)).fetchone()
        if not video:
            return None
        rows = con.execute(
            "SELECT id AS frame_id,time_ms,image_key,description,people,caption,story_target,"
            "'frame' AS kind,NULL AS start_ms,NULL AS end_ms FROM frames WHERE video_id=? ORDER BY time_ms,id",
            (video_id,),
        ).fetchall()
    targets = _story_targets(story_path, snapshot, rows)
    return dict(**dict(video), cg_revision=release.revision, snapshot=snapshot,
                frames=[dict(_hit(row, targets), caption=row["caption"] or "") for row in rows])


def _character_filter_terms(character: str, release: Release) -> list[str]:
    norm = character.strip().replace("·", "•").replace("・", "•")
    if not norm:
        return []
    terms = [norm]
    compact = _compact(norm)
    if compact not in release.people:
        alias_map = dict(release.form_aliases)
        if compact in alias_map:
            person, form = alias_map[compact]
            form_label = f"{person}•{form}"
            if _compact(form_label) in release.people:
                terms.append(form_label)
            elif person in release.people:
                terms.append(person)
        canonical = ALIASES.get(norm) or ALIASES.get(compact)
        if canonical and canonical not in terms and len(terms) == 1:
            terms.append(canonical.replace("·", "•").replace("・", "•"))
    return list(dict.fromkeys(term.lower() for term in terms))


def _scope(con, release, character, version, mission_id, story_path, snapshot):
    """Restrict both indices before top-k, including the specific linked frame in a compilation."""
    if not any((character, version, mission_id)):
        return {}
    clauses, args = [], []
    if version:
        clauses.append("v.version=?")
        args.append(version)
    if mission_id:
        links = con.execute(
            "SELECT id AS frame_id,story_target FROM frames WHERE story_target IS NOT NULL "
            "AND CASE WHEN json_valid(story_target) THEN json_extract(story_target,'$.mission_id') END=?",
            (mission_id,)
        ).fetchall()
        verified = _story_targets(story_path, snapshot, links)
        if not verified:
            return {"frame": [], "action": []}
        clauses.append("f.id IN (SELECT value FROM json_each(?))")
        args.append(json.dumps(list(verified)))
    if character:
        # Names in the build include the general character alongside a known form.
        char_terms = _character_filter_terms(character, release)
        expr = "instr(' ' || lower(replace(replace({source}.people,'·','•'),'・','•')) || ' ', ?) > 0"
        clauses.append("(" + " OR ".join(expr for _ in char_terms) + ")")
        args.extend(" " + term + " " for term in char_terms)
    where = " AND ".join(clauses)
    result = {}
    for kind, source in (("frame", "f"), ("action", "a")):
        join = "JOIN actions a ON a.frame_id=f.id" if kind == "action" else ""
        result[kind] = [r[0] for r in con.execute(
            f"SELECT {source}.id FROM frames f JOIN videos v ON v.video_id=f.video_id {join} "
            f"WHERE {where.format(source=source)} ORDER BY {source}.id", args)]
    return result


def _browse(con, scope, story_path, snapshot):
    # Keep a small selection spread across each clip, including action-only identities.
    groups = defaultdict(list)
    for kind, ids in scope.items():
        for offset in range(0, len(ids), 800):
            for row in _rows(con, kind, ids[offset:offset + 800]):
                row.update(kind=kind, similarity=0.)
                groups[row["video_id"]].append(row)
    representatives = []
    for rows in groups.values():
        rows.sort(key=lambda r: (r["time_ms"], r["frame_id"]))
        representatives.append(_representatives([rows[0], rows[len(rows)//2], rows[-1], *rows]))
    representatives.sort(key=lambda g: (g[0]["filename"], g[0]["video_id"]))
    return _pack(representatives, story_path, snapshot), False


def search(release: Release, query: str, vector: list[float] | None, story_path: Path | None, snapshot: str,
           *, character: str = "", version: str = "", mission_id: str = "") -> tuple[list[dict], bool]:
    # Search the two vector tables independently. Cap the merged SQL
    # parameter list below 999 even on older SQLite builds.
    limit = 480 if vector is not None else 120
    lexical_limit = 150 if vector is not None else limit
    normalized = normalize_text(query)
    primary_terms = _query_terms(normalized)
    all_terms = set().union(*(_query_terms(item) for item in expand_query(normalized)))
    if len(primary_terms) > 1:
        all_terms.update(_features(normalized))
    forms = _form_terms(normalized, release)
    for person, form in forms:
        all_terms.update(_query_terms(person))
        all_terms.update(_query_terms(form))
    synonyms = set()
    if vector is None:
        # Older indexes store literal descriptions. Retrieve both directions
        # of a visual synonym even when there is no other shared phrase.
        concepts = _concept_text(normalized)
        for group in _CONCEPTS:
            if group[0] in concepts:
                synonyms.update(group)
    # FTS stores bigrams. Check the full phrase below before awarding a hit.
    retrieval_terms = all_terms | {word[:2] for word in synonyms}
    compact_query = _compact(normalized)
    # Some names also describe common effects. Keep them searchable,
    # but do not grant the extra identity bonus for a visual description.
    requested = {p for p in release.people if p in compact_query and p not in {"火花", "归寂"}}
    requested = {p for p in requested if not any(p != other and p in other for other in requested)}
    detail = compact_query
    for person, form in forms:
        detail = detail.replace(person, "").replace(form, "")
    detail_terms = _query_terms(detail)
    if vector is not None:
        scale = max(abs(value) for value in vector)
        blob = sqlite_vec.serialize_float32([value / scale for value in vector])
    else:
        blob = None
    # Chinese unigram and bigram membership is a substring check. Avoid
    # segmenting and sorting every full description on each search.
    terms = all_terms | detail_terms
    chinese_only = all(re.fullmatch(r"[\u3400-\u9fff]{1,2}", term) for term in terms)
    alias_terms = all_terms - primary_terms
    ranked = []
    truncated = False
    with db_connect(release.database, readonly=True) as connection:
        scope = _scope(connection, release, character, version, mission_id, story_path, snapshot)
        if not query.strip():
            return _browse(connection, scope, story_path, snapshot)
        # Both indexes use the same encoder. Compare cosine similarities across
        # them so the nearest action cannot outrank a much closer still by default.
        neighbors = {kind: _vector_candidates(connection, table, blob, release.stats[kind + "_count"],
                                              limit + 1, scope.get(kind))
                     for kind, (_, _, table) in _LISTS.items()}
        best = max((max(values.values()) for values in neighbors.values() if values), default=0.)
        # Absolute cutoff calibrated for BGE-M3 only. Preserve explicit lexical hits
        # such as short names and alternative forms even with weak embeddings.
        floor = .52 if release.embedding.get("model", "").lower().endswith("bge-m3") else 0.
        cutoff = max(floor, best - .065)
        # Keep a few lower-scoring visual details for the gallery when a broader
        # action has absorbed the highest similarity scores for the same clip.
        supplementary = max(floor - .025, best - .12)
        for kind, (_, fts_table, _) in _LISTS.items():
            lexical = _lexical_candidates(connection, fts_table, retrieval_terms, lexical_limit + 1, scope.get(kind))
            semantic = {idx: similarity for idx, similarity in neighbors[kind].items()
                        if similarity >= (supplementary if best >= floor else cutoff)}
            truncated |= len(lexical) > lexical_limit or len(semantic) > limit
            for row in _rows(connection, kind, list(dict.fromkeys([*lexical[:lexical_limit], *list(semantic)[:limit]]))):
                row["kind"] = kind
                visual = " ".join((row["description"], row["people"] or "",
                                   " ".join(_visual_aliases(row["description"]))))
                names = [_compact(name) for name in (row["people"] or "").split()]
                if compact_query in {"星", "穹"} and compact_query not in names:
                    continue
                caption = row["caption"] or ""
                if chinese_only:
                    visual_words = {t for t in terms if t in visual}
                    caption_words = {t for t in primary_terms if t in caption} if caption else set()
                else:
                    visual_words = set(search_tokens(visual).split())
                    caption_words = set(search_tokens(caption).split())
                visual_matches = len(primary_terms & visual_words)
                alias_matches = len(alias_terms & visual_words)
                if synonyms and not (visual_matches or alias_matches):
                    alias_matches = int(any(word in visual for word in synonyms))
                caption_matches = len(primary_terms & caption_words)
                similarity = semantic.get(row["id"])
                visual_coverage = min(1., (visual_matches + .6 * alias_matches) / max(len(primary_terms), 1))
                caption_coverage = caption_matches / max(len(primary_terms), 1)
                if blob and similarity is None and max(visual_coverage, caption_coverage) < .35 and not (
                        forms and any(person in (row["people"] or "") for person, _ in forms) and not detail_terms):
                    continue
                score = .056 + .27 * (similarity - cutoff) if similarity is not None else 0.
                score += (.006 if blob else .02) * visual_coverage + .004 * caption_coverage
                row["similarity"] = similarity or 0.
                row["supplementary"] = (similarity is not None and similarity < min(cutoff, max(.6, best - .10)) and
                                        max(visual_coverage, caption_coverage) < .35)
                if not score:
                    continue
                if visual_matches and compact_query in _compact(visual):
                    score += .01
                if requested:
                    score += .021 * len(requested.intersection(names)) / len(requested)
                if compact_query in names:
                    # Name-only searches favor a clear view over a crowd or a partial silhouette.
                    score += .015 / len(names)
                    if re.search("头顶|下半身|半遮|虚化|背影", row["description"]):
                        score -= .004
                    if kind == "frame" and re.search("近景|特写|正面", row["description"]):
                        score += .003
                exact_forms = _form_matches(row["people"] or "", forms)
                detail_coverage = len(detail_terms & visual_words) / len(detail_terms) if detail_terms else 1.
                if exact_forms and detail_coverage >= .5:
                    score += .04 * exact_forms
                if kind == "action":
                    score += _ordered_match(normalized, row["description"])
                ranked.append((score, row))
    _rerank(ranked, normalized, bool(blob))
    if blob and len(primary_terms) >= 4:
        # Cap the length correction: long scenes should still win on evidence.
        penalty = {v: .009 * math.log(max(12, min(n, 140)) / 40) for v, n in release.frame_counts.items()}
        ranked = [(score - penalty.get(row["video_id"], 0.), row) for score, row in ranked]
    ranked.sort(key=lambda item: (
        -item[0], item[1]["video_id"], item[1]["time_ms"], item[1]["kind"], item[1]["id"],
    ))
    videos = defaultdict(list)
    for _, row in ranked:
        videos[row["video_id"]].append(row)
    representatives = [_representatives(rows) for rows in videos.values()
                       if any(not row["supplementary"] for row in rows)]
    return _pack(representatives, story_path, snapshot), truncated


def _pack(representatives, story_path, snapshot):
    targets = _story_targets(story_path, snapshot, [row for rows in representatives for row in rows])
    return [
        {
            "video_id": group[0]["video_id"], "filename": group[0]["filename"], "version": group[0]["version"],
            "hits": [_hit(hit, targets) for hit in group],
        } for group in representatives
    ]
