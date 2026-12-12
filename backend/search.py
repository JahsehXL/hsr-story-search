"""Keyword and typo-tolerant candidate retrieval over the dialogue dataset."""

from __future__ import annotations

import random
import re
from collections import defaultdict
from functools import lru_cache, partial
from pathlib import Path

from rapidfuzz.distance import LCSseq
from rapidfuzz.fuzz import partial_ratio

from .data import dialogue_origin, normalize_text, open_db, search_tokens, version_sort_key
from .version_metadata import normalize_name


ALIASES = {
    "老杨": "瓦尔特", "杨叔": "瓦尔特",
    "三月": "三月七", "小三月": "三月七", "巡猎三月": "三月七",
    "饮月君": "丹恒", "饮月": "丹恒", "小青龙": "丹恒", "丹恒•饮月": "丹恒",
    "鸟叔": "星期日", "周日哥": "星期日", "周天哥": "星期日",
    "大黑塔": "黑塔",
    "卡妈": "卡芙卡",
    "萨姆": "流萤",
    "忘归人": "停云",
    "阿刃": "刃",
    "小桂子": "桂乃芬",
    "符太卜": "符玄", "太卜": "符玄",
    "神君": "景元", "将军": "景元",
    "大守护者": "布洛妮娅", "鸭鸭": "布洛妮娅",
    "公司": "星际和平公司", "列车组": "星穹列车",
    "阮梅": "阮•梅",
}

KNOWN_ENTITIES = (
    "星际和平公司", "星核猎手", "星穹列车", "匹诺康尼", "翁法罗斯", "二相乐园", "贝洛伯格", "空间站",
    "开拓者", "星期日", "知更鸟", "三月七", "瓦尔特", "卡芙卡", "大黑塔", "螺丝咕姆", "布洛妮娅",
    "杰帕德", "加拉赫", "黑天鹅", "阿格莱雅", "那刻夏", "赛飞儿", "海瑟音", "刻律德菈", "长夜月",
    "大丽花", "不死途", "桂乃芬", "丹恒", "姬子", "帕姆", "流萤", "银狼", "黑塔", "景元", "符玄",
    "白露", "彦卿", "镜流", "罗刹", "停云", "藿藿", "飞霄", "椒丘", "貊泽", "灵砂", "云璃", "希儿",
    "克拉拉", "桑博", "佩拉", "卢卡", "玲可", "花火", "黄泉", "砂金", "米沙", "翡翠", "波提欧",
    "乱破", "缇宝", "万敌", "遐蝶", "风堇", "白厄", "昔涟", "爻光", "火花", "银枝", "托帕", "素裳",
    "青雀", "雪衣", "寒鸦", "阿哈", "欢愉", "仙舟", "罗浮",
)

SCENE_LOCATIONS = ("匹诺康尼", "翁法罗斯", "二相乐园", "贝洛伯格", "空间站", "仙舟", "罗浮")
NON_SPEAKER_ENTITIES = {*SCENE_LOCATIONS, "开拓者", "星际和平公司", "星核猎手", "星穹列车", "欢愉"}

STOPWORD_PATTERN = re.compile(
    r"关于|为什么|怎么|什么|如何|哪里|哪个|时候|地方|告诉|讨论|争论|对话|剧情|故事|台词|"
    r"交谈|聊天|说话|说出|说到|说起|提到|那一段|这一段|那句话|这句话|那段|这段|那句|这句|一段|一句|"
    r"拿出|放出|展示|展现|发挥|使用|"
    r"她的|他的|我的|你的|他们|她们|我们|你们|自己|可以|因为|所以|但是|然后|如果|或者|以及|还有|"
    r"就是|不是|没有|一个|一些|这个|那个|这些|那些|用出|使出|[的了和与跟同在于是有把被向对给让叫去来到从往着过吗呢吧啊呀么]"
)

_SYNONYM_GROUPS = (
    ("实力", "力量", "本事", "能力"),
    ("真相", "秘密"),
    ("游乐园", "乐园"),
    ("争论", "争执", "吵架"),
    ("唤醒", "苏醒", "叫醒"),
    ("打架", "战斗", "交手", "比试"),
)
TERM_SYNONYMS: dict[str, tuple[str, ...]] = {
    term: tuple(other for other in group if other != term)
    for group in _SYNONYM_GROUPS
    for term in group
}


def _term_match_score(term: str, haystack: str) -> float:
    if term in haystack:
        return 1.0
    if any(alt in haystack for alt in TERM_SYNONYMS.get(term, ())):
        return 0.85
    return 0.0


def _fts_term_group(term: str) -> str:
    tokens = list(dict.fromkeys(
        t[:2] for t in (term, *TERM_SYNONYMS.get(term, ())) if len(t) >= 2
    ))
    quoted = ['"' + token.replace('"', '""') + '"' for token in tokens]
    return quoted[0] if len(quoted) == 1 else "(" + " OR ".join(quoted) + ")"


def _extract_content_terms(query: str) -> list[str]:
    text = query.lower()
    terms: list[str] = []
    has_entity = False
    for ent in KNOWN_ENTITIES:
        if ent in text:
            terms.append(ent)
            has_entity = True
            text = re.sub(re.escape(ent) + r"(?:[说讲问喊劝](?=[\u3400-\u9fff]{2,}))?", " ", text)
    cleaned = STOPWORD_PATTERN.sub(" ", text)
    for part in re.findall(r"[\u3400-\u9fff]+|[a-z0-9]+", cleaned):
        if len(part) >= 2:
            if (len(part) > 4 or (has_entity and len(part) == 4)) and re.fullmatch(r"[\u3400-\u9fff]+", part):
                for idx in range(0, len(part) - 1, 2):
                    terms.append(part[idx:idx + 2])
                if len(part) % 2 == 1:
                    terms.append(part[-2:])
            else:
                terms.append(part)
    return list(dict.fromkeys(t for t in terms if len(t) >= 2))


def _compact(text: str) -> str:
    return "".join(re.findall(r"[\u3400-\u9fff]+|[a-z0-9]+", text.lower()))


def _scene_description(terms: list[str]) -> tuple[list[str], list[str]]:
    actors = [term for term in terms if term in KNOWN_ENTITIES and term not in NON_SPEAKER_ENTITIES]
    topics = [term for term in terms if term not in KNOWN_ENTITIES]
    return actors, topics if len(actors) >= 2 and len(topics) >= 1 else []


def _scene_line_evidence(actors: list[str], topics: list[str], raw_text: str, speakers: set[str] | list[str]) -> int:
    """Rate single-line co-occurrence of scene actors and topic terms (3 strongest, 0 none)."""
    if not topics or len(actors) < 2 or not all(any(speaker.startswith(actor) for speaker in speakers) for actor in actors):
        return 0
    level = 0
    for raw_line in raw_text.split("\n"):
        spk, ltxt = raw_line.split("：", 1) if "：" in raw_line else ("", raw_line)
        lcompact = _compact(ltxt)
        all_topics = all(_term_match_score(term, lcompact) > 0 for term in topics)
        any_topic = any(_term_match_score(term, lcompact) > 0 for term in topics)
        spk_actor = next((actor for actor in actors if spk.startswith(actor)), None)
        addressed_other = bool(spk_actor and any(actor != spk_actor and actor in lcompact for actor in actors))
        if all_topics and addressed_other:
            return 3
        if all_topics:
            level = max(level, 2)
        elif any_topic and addressed_other:
            level = max(level, 1)
    return level


def semantic_context_bonus(content_terms: list[str], text: str, mission: dict, speakers: set[str]) -> float:
    """Use balanced phrase coverage and explicit scene evidence when ranking descriptions."""
    if not content_terms:
        return 0.0
    haystack = _compact(" ".join((text, mission.get("mission_name", ""), mission.get("chapter", ""), mission.get("world", ""))))
    coverage = sum(_term_match_score(term, haystack) for term in content_terms) / len(content_terms)
    actors = [term for term in content_terms if term in KNOWN_ENTITIES and term not in NON_SPEAKER_ENTITIES]
    actor_coverage = sum(any(speaker.startswith(actor) for speaker in speakers) for actor in actors) / len(actors) if actors else 0.0
    locations = [term for term in content_terms if term in SCENE_LOCATIONS]
    world = _compact(mission.get("world", ""))
    location_coverage = sum(location in world for location in locations) / len(locations) if locations else 0.0
    scene_actors, topics = _scene_description(content_terms)
    evidence = _scene_line_evidence(scene_actors, topics, text, speakers)
    scene_extra = {3: 0.08, 2: 0.045}.get(evidence, 0.0)
    # A single action word cannot outweigh all actors and the scene location.
    return 0.10 * coverage + 0.06 * actor_coverage + 0.05 * location_coverage + scene_extra


def _subterms(text: str) -> list[str]:
    terms: list[str] = []
    for run in re.findall(r"[\u3400-\u9fff]+|[a-z0-9]+", text.lower()):
        if re.fullmatch(r"[\u3400-\u9fff]+", run) and len(run) > 2:
            for length in (4, 3, 2):
                if len(run) >= length:
                    terms.extend(run[index:index + length] for index in range(len(run) - length + 1))
        else:
            terms.append(run)
    return list(dict.fromkeys(terms))


def expand_query(query: str) -> list[str]:
    values = [normalize_text(query)]
    for alias, canonical in sorted(ALIASES.items(), key=lambda item: -len(item[0])):
        if alias in values[0] and canonical not in values[0]:
            replacement = values[0].replace(alias, canonical)
            if replacement not in values:
                values.append(replacement)
    return values


def filter_sql(filters: dict, alias: str = "m", chunk_alias: str = "c", *,
               line_speaker: bool = False, browse: bool = False) -> tuple[str, list]:
    clauses: list[str] = [f"{chunk_alias}.script!='unlinked'", f"{chunk_alias}.mission_id!='unlinked'"]
    args: list = []
    for singular, plural, column in (("world", "worlds", "world"), ("type", "types", "type"),
                                      ("version", "versions", "version"), ("mission_id", "mission_ids", "id")):
        value = filters.get(plural) or filters.get(singular)
        if value:
            values = value if isinstance(value, list) else [value]
            if singular == "version" and "unknown" in values:
                values = ["" if item == "unknown" else item for item in values]
            clauses.append(f"{alias}.{column} IN ({','.join('?' for _ in values)})")
            args.extend(str(item) for item in values)
    expanded = _expand_character_filter(filters)
    if expanded:
        character_only = browse and not args
        speaker = f"trim({chunk_alias}.speaker)" if line_speaker else "fl.speaker"
        speaker_clauses = [f"{speaker} IN ({','.join('?' for _ in expanded)})"]
        args.extend(expanded)
        for candidate in expanded:
            escaped = candidate.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            speaker_clauses.append(f"{speaker} LIKE ? ESCAPE '\\'")
            args.append(f"{escaped}%")
        condition = "(" + " OR ".join(speaker_clauses) + ")"
        if line_speaker:
            clauses.append(condition)
        elif character_only:
            # With no selective outer query, scan speakers once instead of probing every chunk.
            clauses.append(f"{chunk_alias}.id IN (SELECT fl.chunk_id FROM lines fl WHERE {condition})")
        else:
            clauses.append(f"EXISTS(SELECT 1 FROM lines fl WHERE fl.chunk_id={chunk_alias}.id AND {condition})")
    return (" AND " + " AND ".join(clauses) if clauses else ""), args


def _snippet(text: str, query: str) -> str:
    clean = normalize_text(text)
    if len(clean) <= 190:
        return clean
    match = clean.lower().find(query.lower())
    if match < 0:
        for token in _subterms(query):
            match = clean.lower().find(token)
            if match >= 0:
                break
    start = max(0, match - 50) if match >= 0 else 0
    return ("…" if start else "") + clean[start:start + 185] + ("…" if start + 185 < len(clean) else "")


def _expand_character_filter(filters: dict | None) -> list[str]:
    if not filters:
        return []
    character = filters.get("characters") or filters.get("character")
    if not character:
        return []
    raw_values = character if isinstance(character, list) else [character]
    expanded: list[str] = []
    for item in raw_values:
        clean = str(item).strip()
        if not clean:
            continue
        canonical = ALIASES.get(clean, clean)
        for candidate in (clean, canonical):
            if candidate and candidate not in expanded:
                expanded.append(candidate)
    return expanded


def _speaker_matches_filter(speaker: str, expanded_chars: list[str]) -> bool:
    if not expanded_chars:
        return True
    spk = (speaker or "").strip()
    return any(spk == c or spk.startswith(c) for c in expanded_chars)


_RANDOM_TEXT_LETTERS = re.compile(r"[^\W\d_]")
_RANDOM_PLACEHOLDERS = {"占位", "占位符", "占位文本", "测试文本", "测试对白", "暂无文本", "暂无对白", "placeholder", "todo", "null", "none", "undefined"}


def _substantive_dialogue(text: str) -> bool:
    letters = _RANDOM_TEXT_LETTERS.findall(text.lower())
    return len(letters) >= 3 and len(set(letters)) >= 2 and "".join(letters) not in _RANDOM_PLACEHOLDERS


def random_dialogue(path: Path | str, filters: dict, recent_line_ids: list[str]) -> dict | None:
    condition, args = filter_sql(filters, chunk_alias="l", line_speaker=True)
    sql = f"""SELECT coalesce(l.chunk_id, 0) chunk_id,l.id line_id,l.mission_id,l.script,l.branch,
        l.sentence_id,l.speaker,l.text display_text,l.search_text text,l.kind,
        m.name mission_name,m.chapter,m.world,m.type,m.version,m.version_status
        FROM lines l JOIN missions m ON m.id=l.mission_id
        WHERE l.kind='dialogue' AND trim(l.speaker, ' ' || char(9, 10, 13, 12288))<>''
        AND length(trim(l.text))>=12{condition}"""
    with open_db(path) as conn:
        conn.create_function("substantive_dialogue", 1, _substantive_dialogue, deterministic=True)

        def draw(extra: str, order: str, extra_args: list[str]):
            params = [*args, *extra_args]
            tail = f" ORDER BY {order}RANDOM() LIMIT 1"
            # A uniform subset followed by a uniform draw keeps all eligible lines
            # equally likely. Sparse filters and exhausted history use the full query.
            if not order:
                low, high = conn.execute(
                    "SELECT (SELECT min(rowid) FROM lines), (SELECT max(rowid) FROM lines)"
                ).fetchone()
                size = 256 if filters else 16
                if low is not None and size < high - low < 2**63 - 1:
                    sample = random.sample(range(low, high + 1), size)
                    marks = ",".join("?" for _ in sample)
                    row = conn.execute(
                        sql + extra + f" AND l.rowid IN ({marks})" + tail, [*params, *sample],
                    ).fetchone()
                    if row is not None and _substantive_dialogue(row["text"]):
                        return row
            candidate = conn.execute(sql + extra + tail, params).fetchone()
            if candidate is not None and not _substantive_dialogue(candidate["text"]):
                # Rejection keeps the draw uniform among meaningful lines. The
                # slower SQL check only runs when the first candidate is noise.
                candidate = conn.execute(
                    sql + extra + " AND substantive_dialogue(l.search_text)" + tail, params,
                ).fetchone()
            return candidate

        if recent_line_ids:
            placeholders = ",".join("?" for _ in recent_line_ids)
            row = draw(f" AND l.search_text NOT IN (SELECT search_text FROM lines WHERE id IN ({placeholders}))",
                       "", recent_line_ids)
            if row is None:
                # A narrow filter can exhaust the history. Prefer a different quote
                # from the most recent draw while keeping every filter in the query.
                row = draw("", "l.search_text IS (SELECT search_text FROM lines WHERE id=?), ", recent_line_ids[:1])
        else:
            row = draw("", "", [])
    if row is None:
        return None
    result = {**dict(row), "match_type": "random", "score": 0}
    if origin := dialogue_origin(result["script"], result["sentence_id"]):
        result["dialogue_origin"] = origin
    return result


def _results(conn, ids: list[int], query: str, allow_fuzzy: bool = False, filters: dict | None = None,
             *, scores_by_chunk: dict[int, tuple[float, str, str]] | None = None, scorer=None) -> list[dict]:
    if not ids:
        return []
    expanded_chars = _expand_character_filter(filters)
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(f"""SELECT c.id chunk_id,c.mission_id,c.script,c.branch,c.text,
        m.name mission_name,m.chapter,m.world,m.type,m.version,m.version_status,m.version_source
        FROM chunks c JOIN missions m ON m.id=c.mission_id WHERE c.id IN ({placeholders})
        AND c.script!='unlinked' AND c.mission_id!='unlinked'""", ids).fetchall()
    lines_by_chunk = defaultdict(list)
    for line in conn.execute(f"""SELECT chunk_id,id,sentence_id,speaker,text,search_text,kind
        FROM lines WHERE chunk_id IN ({placeholders}) ORDER BY chunk_id,position""", ids):
        lines_by_chunk[line["chunk_id"]].append(line)
    results = []
    scorer = scorer or _Scorer(allow_fuzzy)
    variants = expand_query(query) if query else [""]
    words_by_variant = {v: re.findall(r"[\u3400-\u9fff]+|[a-z0-9]+", v.lower()) for v in variants}
    content_by_variant = {variant: _extract_content_terms(variant) for variant in variants}
    terms_by_variant = {v: terms or _subterms(v) for v, terms in content_by_variant.items()}
    topics_by_variant = {variant: _scene_description(terms)[1] for variant, terms in content_by_variant.items()}
    for row in rows:
        item = dict(row)
        lines = lines_by_chunk.get(item["chunk_id"], ())
        line_scores = []
        for idx, line in enumerate(lines):
            spk_ok = 1 if _speaker_matches_filter(line["speaker"], expanded_chars) else 0
            line_compact = _compact(line["search_text"])
            substantive = 1 if len(line_compact) >= 3 else 0
            if not query:
                line_scores.append((spk_ok, 0.0, 0, 0, substantive, -idx))
                continue
            scores = []
            line_text_lower = line["search_text"].lower()
            speaker_compact = _compact(line["speaker"])
            for variant in variants:
                score, match_type, _ = scorer.line(variant, line["search_text"])
                exact_text = match_type == "exact"
                if not score:
                    full_score = scorer.fields(variant, {"text": line["search_text"], "speaker": line["speaker"]})[0]
                    score = full_score * (0.6 if substantive else 0.2)
                words = words_by_variant[variant]
                topics = topics_by_variant[variant]
                topic_line = bool(topics) and all(_term_match_score(term, line_compact) > 0 for term in topics)
                coverage = sum(len(word) for word in words if word in line_text_lower or word in line_compact)
                text_sub_cov = sum(len(term) * _term_match_score(term, line_compact) for term in terms_by_variant[variant])
                speaker_cov = sum(len(word) for word in words if word in speaker_compact) if substantive else 0
                # The character filter selects a scene. A literal quote still
                # anchors to the line that contains it, even in a multi-speaker scene.
                scores.append((exact_text, spk_ok, topic_line, score, coverage, text_sub_cov, substantive, speaker_cov, -idx))
            line_scores.append(max(scores))
        match = lines[max(range(len(lines)), key=line_scores.__getitem__)] if lines else None
        item["line_id"] = match["id"] if match else ""
        item["sentence_id"] = match["sentence_id"] if match else ""
        if match and (origin := dialogue_origin(item["script"], match["sentence_id"])):
            item["dialogue_origin"] = origin
        item["speaker"] = match["speaker"] if match else ""
        item["text"] = _snippet(match["search_text"] if match else item["text"], query)
        if match and len(match["text"]) <= 350:
            item["display_text"] = match["text"]
        item["kind"] = match["kind"] if match else "dialogue"
        if scores_by_chunk is not None:
            item["score"], item["match_type"], item["matched_field"] = scores_by_chunk[item["chunk_id"]]
        elif not query:
            item["matched_field"] = "speaker" if expanded_chars else "metadata"
            item["match_type"] = "exact"
            item["score"] = 1.0
        else:
            fields = {
                "text": match["search_text"] if match else "",
                "speaker": item["speaker"], "mission": item["mission_name"],
                "metadata": item["world"] + " " + item["chapter"] + " " + (item["version"] or ""),
            }
            best_match = max((scorer.fields(variant, fields) for variant in variants), key=lambda value: value[0])
            item["matched_field"] = best_match[2]
            item["match_type"] = "keyword"
            item["score"] = 0.0
        results.append(item)
    by_id = {item["chunk_id"]: item for item in results}
    return [by_id[identifier] for identifier in ids if identifier in by_id]


def _fuzzy_similarity(query: str, value: str) -> float:
    if not query or not value:
        return 0.0
    sim = partial_ratio(query, value)
    if len(value) < len(query):
        sim *= len(value) / len(query)
    return sim


def _query_features(query: str):
    query = query.lower()
    words = re.findall(r"[\u3400-\u9fff]+|[a-z0-9]+", query)
    query_compact = "".join(words)
    has_punct = any(not ch.isalnum() and not ch.isspace() and not ("\u3400" <= ch <= "\u9fff") for ch in query)
    content_terms = _extract_content_terms(query) if len(query_compact) >= 5 else []
    return query, words, query_compact, has_punct, content_terms


def _field_text(raw: str) -> tuple[str, str]:
    value = normalize_text(raw).lower()
    return value, _compact(value)


class _Scorer:
    """Share work between ranking, character checks and anchor selection for one query."""

    def __init__(self, allow_fuzzy: bool):
        self.fields = partial(_score_fields, allow_fuzzy=allow_fuzzy,
                              features=lru_cache(64)(_query_features), prepare=lru_cache(4096)(_field_text))
        self.line = lru_cache(8192)(partial(_score_line, allow_fuzzy=allow_fuzzy, score=self.fields))


def _score_fields(query: str, fields: dict[str, str], allow_fuzzy: bool = False, *,
                  features=_query_features, prepare=_field_text) -> tuple[float, str, str]:
    """Keep scene text ahead of names and avoid fuzzy matches on inherited metadata."""
    best = (0.0, "keyword", "text")
    if not query:
        return best
    query, words, query_compact, has_punct, content_terms = features(query)
    exact_weights = {"text": 300.0, "speaker": 280.0, "mission": 220.0, "metadata": 170.0}
    compact_fields = {}
    for field, raw_value in fields.items():
        value, value_compact = prepare(raw_value)
        compact_fields[field] = value_compact
        # A chunk can contain consecutive lines from different speakers. Keep
        # their boundaries when deciding whether it contains a literal quote.
        lines = raw_value.splitlines() if field == "text" and "\n" in raw_value else ()
        if query in value and (not lines or any(query in normalize_text(line).lower() for line in lines)):
            if field == "text":
                return (exact_weights[field], "exact", field)
            candidate = (exact_weights[field], "exact", field)
        elif (
            len(query_compact) >= 2 and (len(words) == 1 or has_punct)
            and query_compact in value_compact
            and (not lines or any(query_compact in _compact(normalize_text(line)) for line in lines))
        ):
            candidate = (exact_weights[field] - 5.0, "exact", field)
        elif words and all(word in value or word in value_compact for word in words):
            candidate = (exact_weights[field] - 30.0, "keyword", field)
        elif allow_fuzzy and field in {"text", "speaker", "mission"} and len(query) >= 3 and words:
            similarity = max(_fuzzy_similarity(query, value), _fuzzy_similarity(query_compact, value_compact) if query_compact else 0.0)
            # A single shared character is insufficient evidence for a fuzzy hit.
            threshold = 65 if len(query) >= 4 else 75
            if similarity < threshold:
                continue
            candidate = (similarity + {"text": 95, "speaker": 80, "mission": 45}[field], "fuzzy", field)
        else:
            continue
        if candidate[0] > best[0]:
            best = candidate
    if best[0] == 0.0 and len(words) > 1:
        combined_compact = " ".join(compact_fields.values())
        if all(word in combined_compact for word in words):
            if any(word in compact_fields.get("text", "") for word in words):
                best = (255.0, "keyword", "text")
            elif any(word in compact_fields.get("speaker", "") for word in words):
                best = (235.0, "keyword", "speaker")
            elif any(word in compact_fields.get("mission", "") for word in words):
                best = (195.0, "keyword", "mission")
            else:
                best = (150.0, "keyword", "metadata")
    if best[0] and best[1] != "fuzzy":
        return best
    has_known_entity = len(words) >= 2 and any(term in KNOWN_ENTITIES for term in content_terms)
    if (len(words) == 1 and len(words[0]) >= 5) or has_known_entity:
        if len(content_terms) >= 2:
            combined_compact = " ".join(compact_fields.values())
            text_and_mission = compact_fields.get("text", "") + " " + compact_fields.get("mission", "")
            term_scores = {t: _term_match_score(t, combined_compact) for t in content_terms}
            matched_terms = [t for t, s in term_scores.items() if s > 0]
            weighted_ratio = sum(term_scores.values()) / len(content_terms)
            topic_terms = [t for t in content_terms if t not in KNOWN_ENTITIES]
            actor_terms = [t for t in content_terms if t in KNOWN_ENTITIES and t not in NON_SPEAKER_ENTITIES]
            topic_score_sum = sum(_term_match_score(t, text_and_mission) for t in topic_terms)
            actor_hits = sum(1 for t in actor_terms if t in combined_compact)
            topic_ok = (not topic_terms) or topic_score_sum > 0
            actor_ok = (not actor_terms) or actor_hits > 0
            if topic_ok and actor_ok and (len(matched_terms) == len(content_terms) or (len(content_terms) >= 3 and len(matched_terms) >= 2 and weighted_ratio >= 0.65)):
                text_hits = sum(1 for t in matched_terms if _term_match_score(t, compact_fields.get("text", "")) > 0)
                actor_ratio = (actor_hits / len(actor_terms)) if actor_terms else 1.0
                topic_ratio = (topic_score_sum / len(topic_terms)) if topic_terms else 1.0
                base = (225.0 + weighted_ratio * 15.0 + topic_ratio * 18.0 + actor_ratio * 14.0) if text_hits > 0 else (185.0 + weighted_ratio * 15.0 + actor_ratio * 10.0)
                target_field = "text" if text_hits > 0 else ("speaker" if any(t in compact_fields.get("speaker", "") for t in matched_terms) else "mission")
                best = (base, "keyword", target_field)
    return best


def _score_line(query: str, text: str, allow_fuzzy: bool, score) -> tuple[float, str, str]:
    match = score(query, {"text": text})
    if not allow_fuzzy or (match[0] > 0 and match[1] != "fuzzy"):
        return match
    compact_query = _compact(query)
    if not re.fullmatch(r"[\u3400-\u9fff]{8,}", compact_query):
        return match
    compact_text = _compact(text)
    query_pairs = list(zip(compact_query, compact_query[1:]))
    text_pairs = list(zip(compact_text, compact_text[1:]))
    coverage = LCSseq.similarity(query_pairs, text_pairs) / len(query_pairs)
    if coverage >= 0.6:
        # Reward multiple fragments in order within one line over a short partial match.
        return (195.0 + 30.0 * coverage, "fuzzy", "text")
    return match


def _relevance_tier(match_type: str, matched_field: str, score: float) -> int:
    if match_type == "exact" and matched_field in {"text", "speaker", "mission"}:
        return 4
    if match_type == "keyword" and matched_field == "text" and score >= 260.0:
        return 3
    if match_type in {"exact", "keyword"}:
        return 2
    return 1


def _mission_key(name: str) -> str:
    norm = normalize_name(name).lower()
    # Punctuation-only names must still match literally.
    return re.sub(r"[\s·•・,，:：!！?？]+", "", norm) or norm


@lru_cache(maxsize=4)
def _mission_ids_by_title(path: str, mtime_ns: int, size: int) -> dict[str, list[str]]:
    titles = defaultdict(list)
    with open_db(path) as conn:
        for mid, name in conn.execute("SELECT id,name FROM missions"):
            titles[_mission_key(name)].append(mid)
    return dict(titles)


def matching_missions(path: Path | str, query: str, filters: dict | None = None, limit: int = 5) -> list[dict]:
    key = _mission_key(normalize_text(query).strip("《》「」『』\"'“”‘’ "))
    if not key:
        return []
    target = Path(path).resolve()
    stat = target.stat()
    ids = _mission_ids_by_title(str(target), stat.st_mtime_ns, stat.st_size).get(key)
    if not ids:
        return []
    condition, filter_args = filter_sql(filters or {})
    type_priority = {"开拓任务": 0, "Gap": 1, "开拓续闻": 1, "同行任务": 2, "支线任务": 3}
    placeholders = ",".join("?" for _ in ids)
    with open_db(target) as conn:
        rows = conn.execute(
            f"""SELECT m.id, m.name, m.chapter, m.world, m.type, m.version, m.version_status
                FROM missions m WHERE m.id IN ({placeholders})
                AND EXISTS (SELECT 1 FROM chunks c WHERE c.mission_id=m.id {condition})""",
            [*ids, *filter_args],
        )
        matched = [dict(row) for row in rows]
        matched.sort(
            key=lambda m: (
                -version_sort_key(m.get("version", ""))[0],
                -version_sort_key(m.get("version", ""))[1],
                type_priority.get(m.get("type", ""), 4),
                m["id"],
            )
        )
        results: list[dict] = []
        for m in matched[:max(1, min(limit, 20))]:
            line_count = conn.execute(
                "SELECT count(*) FROM lines WHERE mission_id=? AND script!='unlinked'",
                (m["id"],),
            ).fetchone()[0]
            results.append({
                "mission_id": m["id"],
                "mission_name": m["name"],
                "chapter": m["chapter"],
                "world": m["world"],
                "type": m["type"],
                "version": m["version"],
                "version_status": m["version_status"],
                "line_count": line_count,
                "exact": True,
            })
        return results


def lexical_search(path: Path | str, query: str, filters: dict | None = None, limit: int = 100,
                   *, allow_fuzzy: bool = False) -> list[dict]:
    query = normalize_text(query)[:500]
    filters = filters or {}
    limit = max(1, min(limit, 500))
    condition, filter_args = filter_sql(filters, browse=not query)
    if not query:
        if not any(bool(v) for v in filters.values()):
            return []
        with open_db(path) as conn:
            rows = conn.execute(f"""SELECT c.id FROM chunks c JOIN missions m ON m.id=c.mission_id
                WHERE 1=1 {condition}
                ORDER BY CAST(substr(m.version, 1, instr(m.version || '.', '.') - 1) AS INTEGER) DESC,
                CAST(substr(m.version, instr(m.version || '.', '.') + 1) AS INTEGER) DESC,
                CASE WHEN m.type='开拓任务' THEN 0 WHEN m.type='Gap' THEN 1 WHEN m.type='同行任务' THEN 2 WHEN m.type='支线任务' THEN 3 ELSE 4 END,
                m.id DESC, c.id ASC LIMIT ?""", filter_args + [limit]).fetchall()
            ordered = [r[0] for r in rows]
            return _results(conn, ordered, "", False, filters)
    variants = expand_query(query)
    descriptions = [_scene_description(_extract_content_terms(variant)) for variant in variants]
    scorer = _Scorer(allow_fuzzy)
    expanded_chars = _expand_character_filter(filters)
    candidates: dict[int, tuple[float, str, str]] = {}
    versions_by_id: dict[int, tuple[int, int]] = {}
    fts_ranks: dict[int, float] = {}
    with open_db(path) as conn:
        candidate_ids: set[int] = set()
        revision = conn.execute("SELECT CAST(value AS INTEGER) FROM info WHERE key='importer_version'").fetchone()
        indexed = revision is not None and revision[0] >= 15
        for variant in variants:
            escaped = variant.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{escaped}%"
            # A literal Chinese match must contain its indexed characters and pairs. Keep LIKE for
            # order and punctuation, and look up titles independently of the FTS context.
            literal_terms = re.findall(r"[\u3400-\u9fff]{1,2}", variant)[:8] if indexed else []
            restriction = ""
            params = []
            if literal_terms:
                restriction = """ AND c.id IN (
                    SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ?
                    UNION ALL
                    SELECT id FROM chunks WHERE mission_id IN (
                        SELECT id FROM missions WHERE name LIKE ? ESCAPE '\\' OR version = ?
                    ))"""
                params = [" AND ".join(dict.fromkeys(literal_terms)), pattern, variant]
            rows = conn.execute(f"""SELECT c.id FROM chunks c JOIN missions m ON m.id=c.mission_id
                WHERE (c.text LIKE ? ESCAPE '\\' OR m.name LIKE ? ESCAPE '\\' OR m.version = ?) {condition}{restriction}
                ORDER BY CAST(substr(m.version, 1, instr(m.version || '.', '.') - 1) AS INTEGER) DESC,
                CAST(substr(m.version, instr(m.version || '.', '.') + 1) AS INTEGER) DESC,
                CASE WHEN c.text LIKE ? ESCAPE '\\' THEN 0 ELSE 1 END,c.id LIMIT ?""",
                [pattern, pattern, variant, *filter_args, *params, pattern, max(200, limit * 2)]).fetchall()
            for row in rows:
                candidate_ids.add(row[0])
            tokens = search_tokens(variant).split()
            # Longer terms carry more information than common single characters.
            tokens.sort(key=lambda token: (-len(token), token))
            tokens = tokens[:48]
            if not tokens:
                continue
            bigrams = [token for token in tokens if len(token) >= 2][:16]
            if len(bigrams) >= 2 and not allow_fuzzy:
                and_expr = " AND ".join('"' + token.replace('"', '""') + '"' for token in bigrams)
                and_rows = conn.execute(f"""SELECT c.id,bm25(chunks_fts) rank FROM chunks_fts
                    JOIN chunks c ON c.id=chunks_fts.rowid JOIN missions m ON m.id=c.mission_id
                    WHERE chunks_fts MATCH ? {condition} ORDER BY rank LIMIT ?""",
                    [and_expr] + filter_args + [max(250, limit * 3)]).fetchall()
                for row in and_rows:
                    candidate_ids.add(row["id"])
                    fts_ranks[row["id"]] = min(fts_ranks.get(row["id"], 0.0), float(row["rank"]))
            content_terms = _extract_content_terms(variant)
            if len(content_terms) >= 2:
                ct_groups = [_fts_term_group(t) for t in content_terms if len(t) >= 2][:8]
                ct_hits = 0
                if len(ct_groups) >= 2:
                    ct_expr = " AND ".join(ct_groups)
                    ct_rows = conn.execute(f"""SELECT c.id,bm25(chunks_fts) rank FROM chunks_fts
                        JOIN chunks c ON c.id=chunks_fts.rowid JOIN missions m ON m.id=c.mission_id
                        WHERE chunks_fts MATCH ? {condition} ORDER BY rank LIMIT ?""",
                        [ct_expr] + filter_args + [max(250, limit * 3)]).fetchall()
                    ct_hits = len(ct_rows)
                    for row in ct_rows:
                        candidate_ids.add(row["id"])
                        fts_ranks[row["id"]] = min(fts_ranks.get(row["id"], 0.0), float(row["rank"]))
                if len(ct_groups) >= 3 and ct_hits < limit:
                    actors = [t for t in content_terms if t in KNOWN_ENTITIES]
                    topics = [t for t in content_terms if t not in KNOWN_ENTITIES]
                    if actors and topics:
                        actor_expr = " AND ".join(_fts_term_group(a) for a in actors[:4])
                        for topic in topics[:4]:
                            partial_expr = actor_expr + " AND " + _fts_term_group(topic)
                            partial_rows = conn.execute(f"""SELECT c.id,bm25(chunks_fts) rank FROM chunks_fts
                                JOIN chunks c ON c.id=chunks_fts.rowid JOIN missions m ON m.id=c.mission_id
                                WHERE chunks_fts MATCH ? {condition} ORDER BY rank LIMIT 100""",
                                [partial_expr] + filter_args).fetchall()
                            for row in partial_rows:
                                candidate_ids.add(row["id"])
                                fts_ranks[row["id"]] = min(fts_ranks.get(row["id"], 0.0), float(row["rank"]))
            or_tokens = bigrams if (len(bigrams) >= 2 and not allow_fuzzy) else tokens
            expression = " OR ".join('"' + token.replace('"', '""') + '"' for token in or_tokens)
            rows = conn.execute(f"""SELECT c.id,bm25(chunks_fts) rank FROM chunks_fts
                JOIN chunks c ON c.id=chunks_fts.rowid JOIN missions m ON m.id=c.mission_id
                WHERE chunks_fts MATCH ? {condition} ORDER BY rank LIMIT ?""",
                [expression] + filter_args + [max(250, limit * 3)]).fetchall()
            for row in rows:
                candidate_ids.add(row["id"])
                fts_ranks[row["id"]] = min(fts_ranks.get(row["id"], 0.0), float(row["rank"]))
        if not candidate_ids:
            return []
        placeholders = ",".join("?" for _ in candidate_ids)
        rows = conn.execute(f"""SELECT c.id,c.text,m.name,m.world,m.chapter,m.type,m.version,
            (SELECT group_concat(search_text,'\n') FROM lines WHERE chunk_id=c.id) body,
            (SELECT group_concat(DISTINCT speaker) FROM lines WHERE chunk_id=c.id) speakers
            FROM chunks c JOIN missions m ON m.id=c.mission_id WHERE c.id IN ({placeholders})""", list(candidate_ids)).fetchall()
        for row in rows:
            body_text = row["body"] or ""
            fields = {"text": body_text, "speaker": row["speakers"] or "", "mission": row["name"], "metadata": row["world"] + " " + row["chapter"] + " " + (row["version"] or "")}
            score, match_type, matched_field = max((scorer.fields(variant, fields) for variant in variants), key=lambda value: value[0])
            if not score and not allow_fuzzy:
                continue
            lines = body_text.split("\n")
            line_scores = (scorer.line(variant, line) for variant in variants for line in lines if line)
            if allow_fuzzy:
                line_match = max(line_scores, key=lambda value: value[0], default=(0.0, "keyword", "text"))
                if line_match[0] > score:
                    score, match_type, matched_field = line_match
                strong_line = line_match[0] >= 265.0
            else:
                strong_line = any(value[0] >= 265.0 for value in line_scores)
            if score > 0:
                char_bonus = 0.0
                if expanded_chars:
                    for raw_line in (row["text"] or "").split("\n"):
                        if "：" in raw_line:
                            spk, ltxt = raw_line.split("：", 1)
                            if _speaker_matches_filter(spk, expanded_chars):
                                if any(scorer.line(variant, ltxt)[0] > 0 for variant in variants):
                                    char_bonus = 35.0
                                    break
                scene_bonus = 0.0
                speakers = fields["speaker"].split(",")
                raw_text = row["text"] or ""
                for actors, topics in descriptions:
                    scene_bonus = max(scene_bonus, {3: 20.0, 2: 12.0, 1: 6.0, 0: 0.0}[_scene_line_evidence(actors, topics, raw_text, speakers)])
                    if scene_bonus >= 20.0:
                        break
                type_bonus = 1.5 if row["type"] and row["type"] != "其他任务" else 0.0
                bonus = (4.0 if strong_line else 0.0) + char_bonus + scene_bonus + type_bonus + min(3.9, max(0.0, -fts_ranks.get(row["id"], 0.0)) * 0.15)
                candidates[row["id"]] = (score + bonus, match_type, matched_field)
                versions_by_id[row["id"]] = version_sort_key(row["version"])
        def _lex_sort_key(identifier: int) -> tuple:
            sc, mtype, mfield = candidates[identifier]
            tier = _relevance_tier(mtype, mfield, sc)
            ver_maj, ver_min = versions_by_id[identifier]
            if tier == 4:
                return (-tier, -ver_maj, -ver_min, -sc, identifier)
            return (-tier, -int(sc // 8), -ver_maj, -ver_min, -sc, identifier)
        ordered = sorted(candidates, key=_lex_sort_key)[:limit]
        return _results(conn, ordered, query, allow_fuzzy, filters, scores_by_chunk=candidates, scorer=scorer)
