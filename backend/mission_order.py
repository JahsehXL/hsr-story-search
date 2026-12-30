"""Compute and store official HSR mission workflow DAG ordering across dialogue scripts."""
from __future__ import annotations

import gzip
import json
import re
import sqlite3
import zipfile
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


VALID_PERF_TYPES = frozenset({"A", "C", "CG", "D", "DS", "E"})
LEVEL_GROUP_PATTERN = re.compile(
    r"Config/LevelOutput/(?:SharedRuntimeGroup|RuntimeGroup)/Groups_P\d+_F(\d+)/LevelGroup_P\d+_F\1_G(\d+)\.json$"
)
GROUP_GRAPH_PATTERN = re.compile(r"Config/Level/GroupGraph/F(\d+)/Group_F\1_G(\d+)\.json$")
MISSION_INFO_PATTERN = re.compile(r"Config/Level/Mission/(\d+)/MissionInfo_\1(?:\.partial)?\.json$")
STAGE_BG_TALK_PATTERN = re.compile(r"Config/Level/SubLevelGraph/StageBgTalk_(\d+)\.json$")
BATTLE_PERFORM_PATTERN = re.compile(r"Story/BattlePerformance/(\d+)/BattlePerform[^/]+\.json$")
# StageWin clips and replay-only performances without their own graph event.
# Full script paths avoid collisions between video, dialogue and submission IDs.
CAPTION_AFTER = {
    "Story/BattlePerformance/10307040/BattlePerform1030704001.json":
        ("Config/Level/Mission/1033807/Act/Act103380725.json", .5),
    "Story/BattlePerformance/20431080/BattlePerform2043108002.json":
        ("Config/Level/Mission/1040408/Act/Act104040813.json", .5),
    "Config/Level/Mission/1040504/Act/Act104050438.json":
        ("Story/Discussion/Mission/1040504/DS104050426.json", .5),
    "Config/Level/Mission/1043707/Act/Act104370707.json":
        ("Config/Level/Mission/1043707/Act/Act104370706.json", .5),
    "Config/Level/Mission/1043708/Act/Act104370898.json":
        ("Config/Level/Mission/1043708/Act/Act104370899.json", .5),
    "Config/Level/Mission/1054307/Act/Act105430702.json":
        ("Recovered/Mission/1054307/1530708.json", .5),
    "Config/Level/Mission/1054417/Act/Act105441713.json":
        ("Config/Level/Mission/1054417/Act/Act105441712.json", .5),
    "Config/Level/Mission/1054417/Act/Act105441715.json":
        ("Story/Mission/1054417/Story105441706.json", .5),
    "Config/Level/Mission/1054703/Act/Act105470317.json":
        ("Story/Mission/1054703/Story105470316.json", .25),
    "Config/Level/Mission/1054703/Act/Act105470318.json":
        ("Story/Mission/1054703/Story105470316.json", .5),
}
TALK_SENTENCE_SIGNAL = re.compile(r"TalkSentence_(\d+)")
PERFORMANCE_FILE_PID = re.compile(r"(?:Act|DS|Story)(\d{9})\.json$")
NESTED_GRAPH_KEYS = ("DialoguePath", "LevelGraph", "TaskListTemplatePath", "InitLevelGraph", "JsonPath", "BattlePerformPath")
OPTIONAL_SUB_MISSION = "optional_sub_mission"
VOICE_TASKS = {"PlayVoice", "PlayVoice_Single", "PlayVoice_Sequence"}


def ensure_script_order_schema(conn: sqlite3.Connection) -> None:
    """Create the optional cross-script ordering table if missing."""
    conn.execute(
        """CREATE TABLE IF NOT EXISTS script_order(
            mission_id TEXT NOT NULL,
            script TEXT NOT NULL,
            rank REAL NOT NULL,
            source TEXT NOT NULL DEFAULT 'mission_graph',
            PRIMARY KEY(mission_id, script)
        )"""
    )


def _extract_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    if isinstance(value, dict):
        fixed = value.get("FixedValue")
        if isinstance(fixed, dict):
            return _extract_int(fixed.get("Value"))
        if "Value" in value:
            return _extract_int(value.get("Value"))
    return None


def mission_talk_range(task: dict) -> range:
    """Resolve a static, bounded PlayMissionTalk range."""
    start_value, end_value = task.get("StartSentenceID"), task.get("EndSentenceID")
    if any(isinstance(value, dict) and value.get("IsDynamic") for value in (start_value, end_value)):
        return range(0)
    start = _extract_int(start_value)
    end = _extract_int(end_value) if end_value is not None else start
    if start is None or end is None or start < 1 or not 0 <= end - start <= 200:
        return range(0)
    return range(start, end + 1)


def voice_sentence_map(records: list[dict]) -> dict[str, str | None]:
    """Use authored VoiceID links and leave ambiguous recordings unresolved."""
    sentences: dict[str, str | None] = {}
    for row in records:
        if (sid := row.get("TalkSentenceID")) is not None and (voice_id := row.get("VoiceID")):
            key = str(voice_id)
            if sentences.setdefault(key, str(sid)) != str(sid):
                sentences[key] = None
    return sentences


def voice_sentence_ids(task: dict, sentences: dict[str, str | None]) -> list[str]:
    voice_ids = task.get("VoiceIDs") or (task.get("VoiceID"),)
    return [sid for voice_id in voice_ids if (sid := sentences.get(str(voice_id))) is not None]


def municipal_chat_sentence_ids(data: object) -> list[str]:
    """Traverse a MunicipalChatConfig graph in dialogue node order and return TalkSentenceIDs."""
    if not isinstance(data, dict):
        return []
    nodes: dict[str, dict] = {}
    node_order: list[str] = []
    for entry in data.get("NodeList") or ():
        if not isinstance(entry, dict):
            continue
        name = entry.get("MunicipalNodeName")
        if not isinstance(name, str) or not name or name in nodes:
            continue
        nodes[name] = entry
        node_order.append(name)
    if not node_order:
        return []

    visited: set[str] = set()
    ordered_nodes: list[dict] = []

    def drain(seed: object) -> None:
        if not isinstance(seed, str) or seed not in nodes or seed in visited:
            return
        queue = deque([seed])
        while queue:
            name = queue.popleft()
            if name in visited or name not in nodes:
                continue
            visited.add(name)
            node = nodes[name]
            ordered_nodes.append(node)
            for trans in node.get("TransitionList") or ():
                if isinstance(trans, dict):
                    nxt = trans.get("MunicipalNodeName")
                    if isinstance(nxt, str) and nxt in nodes and nxt not in visited:
                        queue.append(nxt)

    drain(data.get("StartNodeName"))
    for fallback in node_order:
        drain(fallback)

    sids: list[str] = []
    for node in ordered_nodes:
        for action in node.get("ActionList") or ():
            if not isinstance(action, dict):
                continue
            atype = str(action.get("$type", "")).rsplit(".", 1)[-1]
            if atype and not atype.endswith("MunicipalChatActionTalk") and "TalkSentenceID" not in action:
                continue
            sid = _extract_int(action.get("TalkSentenceID"))
            if sid and sid > 0:
                sids.append(str(sid))
    return sids


def _read_records(value: object) -> list[dict]:
    if isinstance(value, dict):
        return list(value.values())
    if isinstance(value, list):
        return value
    return []


class _SourceReader:
    """Read raw game JSON configs uniformly from an unpacked directory or ZIP archive."""

    def __init__(self, source: Path | str):
        self.source = Path(source).resolve()
        self._zip: zipfile.ZipFile | None = None
        self._prefix = ""
        self._zip_names: set[str] = set()
        self._dir_root: Path | None = None
        self._cache: dict[str, dict | list | None] = {}

    def __enter__(self) -> _SourceReader:
        if self.source.is_file() and zipfile.is_zipfile(self.source):
            self._zip = zipfile.ZipFile(self.source)
            namelist = self._zip.namelist()
            self._zip_names = set(namelist)
            top_dirs = {name.split("/", 1)[0] for name in namelist if "/" in name}
            if len(top_dirs) == 1:
                candidate = next(iter(top_dirs)) + "/"
                if any(
                    f"{candidate}{marker}/" in self._zip_names or any(n.startswith(f"{candidate}{marker}/") for n in namelist[:200])
                    for marker in ("ExcelOutput", "Config")
                ):
                    self._prefix = candidate
                else:
                    # Fallback check across full namelist when top entries are other folders
                    if any(n.startswith(f"{candidate}ExcelOutput/") or n.startswith(f"{candidate}Config/") for n in namelist):
                        self._prefix = candidate
        elif self.source.is_dir():
            root = self.source
            if not (root / "ExcelOutput").is_dir() and not (root / "Config").is_dir():
                children = [
                    child for child in root.iterdir()
                    if child.is_dir() and ((child / "ExcelOutput").is_dir() or (child / "Config").is_dir())
                ]
                if len(children) == 1:
                    root = children[0]
            self._dir_root = root
        else:
            raise ValueError(f"找不到有效的数据源目录或 ZIP 压缩包：{self.source}")
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        if self._zip is not None:
            self._zip.close()
            self._zip = None

    @staticmethod
    def _norm(rel: str) -> str:
        return str(rel).lstrip("/").replace("\\", "/")

    def exists(self, rel: str) -> bool:
        norm = self._norm(rel)
        if not norm:
            return False
        if self._zip is not None:
            return (self._prefix + norm) in self._zip_names
        assert self._dir_root is not None
        return (self._dir_root / norm).is_file()

    def read_json(self, rel: str) -> dict | list | None:
        norm = self._norm(rel)
        if not norm:
            return None
        if norm in self._cache:
            return self._cache[norm]
        raw_text: str | None = None
        if self._zip is not None:
            key = self._prefix + norm
            if key in self._zip_names:
                try:
                    raw_text = self._zip.read(key).decode("utf-8-sig")
                except (KeyError, UnicodeDecodeError, zipfile.BadZipFile):
                    raw_text = None
        else:
            assert self._dir_root is not None
            target = (self._dir_root / norm).resolve()
            if target.is_relative_to(self._dir_root.resolve()) and target.is_file():
                try:
                    raw_text = target.read_text(encoding="utf-8-sig")
                except (OSError, UnicodeDecodeError):
                    raw_text = None
        parsed: dict | list | None = None
        if raw_text is not None:
            try:
                value = json.loads(raw_text)
                if isinstance(value, (dict, list)):
                    parsed = value
            except ValueError:
                parsed = None
        self._cache[norm] = parsed
        return parsed

    def iter_config_paths(self) -> Iterator[str]:
        if self._zip is not None:
            plen = len(self._prefix)
            for full in self._zip_names:
                rel = full[plen:] if self._prefix and full.startswith(self._prefix) else full
                if rel.endswith(".json") and (
                    rel.startswith(("Config/Level/", "Config/LevelOutput/", "Story/BattlePerformance/"))
                ):
                    yield rel
            return
        assert self._dir_root is not None
        for sub in (
            "Config/Level/Mission",
            "Config/Level/GroupGraph",
            "Config/Level/SubLevelGraph",
            "Config/LevelOutput",
            "Story/BattlePerformance",
        ):
            base = self._dir_root / sub
            if not base.is_dir():
                continue
            for path in base.rglob("*.json"):
                if path.is_file():
                    yield path.relative_to(self._dir_root).as_posix()


def _reviewed_48_order(mid: str, scripts: list[str]) -> dict[str, tuple[float, str]]:
    """Use client-group + BWIKI verified scene order for 4.8 main story once performance scripts exist."""
    reviewed_main: dict[str, list[str]] = {
        "1054800": [
            "Config/Level/Mission/1054800/Act/Act105480099.json",
            "Story/Discussion/Mission/1054800/DS105480000.json",
            "Recovered/Mission/1054800/1580001.json",
            "Config/Level/Mission/1054804/Act/Act105480417.json",
            "Config/Level/Mission/1054804/Act/Act105480416.json",
            "Story/Discussion/Mission/1054800/DS105480002.json::timeline-1580002",
            "Story/Discussion/Mission/1054800/DS105480003.json::timeline-1580003",
            "Story/Discussion/Mission/1054800/DS105480004.json::timeline-1580004",
            "Config/Level/Mission/1054800/Act/Act105480005.json",
            "Story/Discussion/Mission/1054800/DS105480006.json::timeline-1580006",
            "Config/Level/Mission/1054800/Act/Act105480008.json",
            "Config/Level/Mission/1054800/Act/Act105480009.json",
            "Config/Level/Mission/1054800/Act/Act105480010.json",
            "Config/Level/Mission/1054800/Act/Act105480011.json",
            "Config/Level/Mission/1054800/Act/Act105480013.json",
            "Config/Level/Mission/1054800/Act/Act105480007.json",
            "Story/Discussion/Mission/1054800/DS105480021.json::timeline-1580021",
            "Story/Mission/1054800/Story105480014.json",
            "Story/Discussion/Mission/1054800/DS105480015.json",
            "Config/Level/Mission/1054800/Act/Act105480016.json",
            "Story/Discussion/Mission/1054800/DS105480017.json",
            "Story/Discussion/Mission/1054800/DS105480018.json",
            "Config/Level/Mission/1054800/Act/Act105480020.json",
            "Story/Discussion/Mission/1054800/DS105480019.json",
        ],
        "1054802": [
            "Story/Discussion/Mission/1054802/DS105480200.json",
            "Recovered/Mission/1054802/1580201.json",
            "Story/Discussion/Mission/1054802/DS105480205.json",
            "Recovered/Mission/1054802/1580202.json",
            "Recovered/Mission/1054802/1580203.json",
            "Recovered/Mission/1054802/1580204.json",
            "Recovered/Mission/1054802/1580206.json",
            "Story/Discussion/Mission/1054802/DS105480207.json",
            "Story/Mission/1054802/Story105480250.json",
            "Recovered/Mission/1054802/1580208.json",
            "Recovered/Mission/1054802/1580209.json",
            "Story/Discussion/Mission/1054802/DS105480210.json",
            "Recovered/Mission/1054802/1580211.json",
            "Recovered/Mission/1054802/1580212.json",
            "Story/Discussion/Mission/1054802/DS105480213.json",
            "Story/Discussion/Mission/1054802/DS105480214.json",
            "Story/Discussion/Mission/1054802/DS105480214.json::timeline-1580214",
            "Story/Discussion/Mission/1054802/DS105480215.json::timeline-1580215",
            "Story/Discussion/Mission/1054802/DS105480216.json",
            "Recovered/Mission/1054802/1580217.json",
            "Recovered/Mission/1054802/1580218.json",
            "Recovered/Mission/1054802/1580219.json",
            "Story/Discussion/Mission/1054802/DS105480221.json",
            "Recovered/Mission/1054802/1580220.json",
            "Recovered/Mission/1054802/1580222.json",
            "Story/Discussion/Mission/1054802/DS105480223.json",
            "Recovered/Mission/1054802/1580224.json",
            "Recovered/Mission/1054802/1580225.json",
            "Recovered/Mission/1054802/1580226.json",
            "Recovered/Mission/1054802/1580227.json",
            "Story/Discussion/Mission/1054802/DS105480230.json",
            "Recovered/Mission/1054802/1580231.json",
            "Recovered/Mission/1054802/1580228.json",
            "Recovered/Mission/1054802/1580229.json",
            "Recovered/Mission/1054802/1580232.json",
            "Story/Discussion/Mission/1054802/DS105480233.json::timeline-1580233",
            "Story/Discussion/Mission/1054802/DS105480235.json",
            "Recovered/Mission/1054802/1580236.json",
            "Recovered/Mission/1054802/1580238.json",
            "Story/Discussion/Mission/1054802/DS105480237.json::timeline-1580237",
            "Story/Discussion/Mission/1054802/DS105480242.json",
            "Recovered/Mission/1054802/1580243.json",
            "Recovered/Mission/1054802/1580239.json",
            "Recovered/Mission/1054802/1580240.json",
            "Recovered/Mission/1054802/1580241.json",
            "Recovered/Mission/1054802/1580244.json",
            "Recovered/Mission/1054802/1580415.json",
            "Story/Discussion/Mission/1054802/DS105480260.json",
            "Story/Discussion/Mission/1054802/DS105480261.json",
            "Story/Discussion/Mission/1054802/DS105480246.json::timeline-1580246",
        ],
        "1054803": [
            "Story/Discussion/Mission/1054803/DS105480300.json",
            "Recovered/Mission/1054803/1580301.json",
            "Config/Level/Mission/1054803/Act/Act105480302.json",
            "Story/Mission/1054803/Story105480303.json",
            "Story/Discussion/Mission/1054803/DS105480304.json",
            "Story/Mission/1054803/Story105480320.json",
            "Config/Level/Mission/1054803/Act/Act105480305.json",
            "Recovered/Mission/1054803/1580306.json",
            "Recovered/Mission/1054803/1580307.json",
            "Config/Level/Mission/1054803/Act/Act105480308.json",
            "Story/Mission/1054803/Story105480309.json",
            "Story/Discussion/Mission/1054803/DS105480310.json",
            "Story/Discussion/Mission/1054803/DS105480311.json",
            "Story/Discussion/Mission/1054803/DS105480312.json",
            "Recovered/Mission/1054803/1580313.json",
            "Story/Discussion/Mission/1054803/DS105480315.json",
            "Story/Discussion/Mission/1054803/DS105480314.json",
            "Story/Discussion/Mission/1054803/DS105480318.json",
            "Story/Discussion/Mission/1054803/DS105480316.json",
            "Config/Level/Mission/1054803/Act/Act105480317.json",
        ],
        "1054804": [
            "Story/Discussion/Mission/1054804/DS105480400.json",
            "Story/Discussion/Mission/1054804/DS105480401.json",
            "Story/Discussion/Mission/1054804/DS105480403.json::timeline-1580403",
            "Config/Level/Mission/1054804/Act/Act105480419.json",
            "Story/Discussion/Mission/1054804/DS105480404.json",
            "Story/Mission/1054804/Story105480405.json::timeline-1580405",
            "Story/Mission/1054804/Story105480406.json::timeline-1580406",
            "Story/Discussion/Mission/1054804/DS105480407.json",
            "Config/Level/Mission/1054804/Act/Act105480408.json",
        ],
        "8048117": [
            "Message/Mission/8048117/Message1510001.json",
            "Config/Level/Mission/8048117/Mission_804811702.json",
            "Story/Discussion/Mission/8048117/DS804811701.json",
            "Config/Level/Mission/8048117/Act/Act804811702.json",
            "Story/Discussion/Mission/8048117/DS804811703.json",
            "Story/Mission/8048117/Story804811704.json",
            "Config/Level/Mission/8048117/Act/Act804811739.json",
            "Story/Discussion/Mission/8048117/DS804811705.json",
            "Story/Discussion/Mission/8048117/DS804811706.json",
            "Story/Discussion/Mission/8048117/DS804811707.json",
            "Verified/Mission/8048117/8411710.json",
            "Story/Discussion/Mission/8048117/DS804811708.json::timeline-8411708",
            "Config/Level/Mission/8048117/Act/Act804811709.json",
            "Story/Discussion/Mission/8048117/DS804811711.json",
            "Story/Discussion/Mission/8048117/DS804811712.json",
            "Story/Discussion/Mission/8048117/DS804811713.json",
            "Story/Discussion/Mission/8048117/DS804811714.json",
            "Config/Level/Mission/8048117/Act/Act804811715.json",
            "Story/Discussion/Mission/8048117/DS804811716.json::timeline-8411716",
            "Story/Discussion/Mission/8048117/DS804811717.json",
            "Story/Discussion/Mission/8048117/DS804811718.json",
            "Story/Discussion/Mission/8048117/DS804811719.json",
            "Story/Mission/8048117/Story804811720.json",
            "Story/Discussion/Mission/8048117/DS804811721.json",
            "Story/Discussion/Mission/8048117/DS804811722.json::timeline-8411722",
            "Story/Discussion/Mission/8048117/DS804811723.json",
        ],
        "8048120": [
            "Story/Discussion/Mission/8048117/DS804811724.json",
            "Story/Discussion/Mission/8048117/DS804811725.json",
            "Story/Discussion/Mission/8048117/DS804811726.json",
        ],
        "8048121": [
            "Story/Discussion/Mission/8048117/DS804811727.json",
            "Story/Discussion/Mission/8048117/DS804811728.json",
            "Story/Discussion/Mission/8048117/DS804811729.json",
            "Story/Discussion/Mission/8048117/DS804811730.json",
            "Story/Discussion/Mission/8048117/DS804811731.json::timeline-8411731",
            "Story/Mission/8048117/Story804811732.json",
            "Config/Level/Mission/8048117/Act/Act804811733.json",
            "Story/Discussion/Mission/8048117/DS804811734.json",
        ],
        "8048118": [
            "Verified/Mission/8048118/8411735.json",
            "Message/Mission/8048118/Message1510101.json",
            "Story/Discussion/Mission/8048117/DS804811736.json",
            "Story/Discussion/Mission/8048117/DS804811737.json",
            "Story/Discussion/Mission/8048117/DS804811738.json::timeline-8411738",
            "Config/Level/Mission/8048117/Act/Act804811740.json",
        ],
        "8048119": [
            "Story/Discussion/Mission/8048117/DS804811744.json",
            "Story/Discussion/Mission/8048117/DS804811745.json",
            "Story/Discussion/Mission/8048117/DS804811746.json",
            "Story/Discussion/Mission/8048117/DS804811747.json",
            "Config/Level/Mission/8048117/Act/Act804811750.json",
            "Config/Level/Mission/8048117/Act/Act804811753.json",
        ],
    }
    reviewed_optional: dict[str, list[str]] = {
        "1054802": ["Recovered/Mission/1054802/1580414.json"],
        "8048117": [
            "Story/Discussion/Mission/8048117/DS804811740.json",
            "Story/Discussion/Mission/8048117/DS804811741.json",
            "Story/Discussion/Mission/8048117/DS804811742.json",
            "Config/Level/Mission/8048117/Act/Act804811748.json",
            "Config/Level/Mission/5014801/Act/Act501480100.json",
            "Config/Level/Mission/8048117/Act/Act804811749.json",
            "Config/Level/Mission/8048117/Act/Act804811751.json",
            "Config/Level/Mission/8048117/Act/Act804811752.json",
            "Story/Discussion/Mission/8048117/DS804811754.json",
            "Config/Level/Mission/8048117/Act/Act804811755.json",
            "Config/Level/Mission/8048117/Act/Act804811758.json",
            "Config/Level/Mission/8048117/Act/Act804811759.json",
            "Config/Level/Mission/8048117/Act/Act804811760.json",
        ],
        "8048120": [
            "Story/Discussion/Mission/8048117/DS804811743.json",
            "Config/Level/Mission/8048117/Act/Act804811761.json",
        ],
        "8048121": [
            "Config/Level/Mission/8048117/Act/Act804811756.json",
            "Config/Level/Mission/8048117/Act/Act804811762.json",
            "Config/Level/Mission/8048117/Act/Act804811763.json",
            "Config/Level/Mission/8048117/Act/Act804811764.json",
        ],
        "8048118": [
            "Config/Level/Mission/8048117/Act/Act804811765.json",
            "Config/Level/Mission/8048117/Act/Act804811766.json",
        ],
    }
    if mid not in reviewed_main:
        return {}
    script_set = set(scripts)
    present_main = [sc for sc in reviewed_main[mid] if sc in script_set]
    present_opt = [sc for sc in reviewed_optional.get(mid, ()) if sc in script_set]
    # Only activate when real DS/Story performance scripts are present (not early recovered-only export).
    if not any(sc.startswith("Story/") for sc in (*present_main, *present_opt)):
        return {}
    ranks: dict[str, tuple[float, str]] = {
        sc: (float(i), "reviewed_48_order") for i, sc in enumerate(present_main, 1)
    }
    opt_rank = float(len(present_main)) + 1.0
    for sc in present_opt:
        if sc not in ranks:
            ranks[sc] = (opt_rank, OPTIONAL_SUB_MISSION)
            opt_rank += 1.0
    return ranks


def _early_48_order(mid: str, scripts: list[str]) -> dict[str, tuple[float, str]]:
    """Only use the first 4.8 export's grouping until real scene scripts arrive."""
    # Partial mission graph ranks pull isolated hints ahead of the opening scenes.
    # Require the exact recovered groups, with the previous chapter recap first.
    slots = {
        "1054800": set(range(22)) - {5, 12},
        "1054802": set(range(47)) - {34},
        "1054803": set(range(17)) - {2, 5, 8},
        "1054804": {0, 1, 3, 4, 5, 6, 7, 14, 15, 16, 17, 19},
    }
    if mid not in slots:
        return {}
    expected = [f"Recovered/Mission/{mid}/158{mid[-2:]}{slot:02d}.json" for slot in sorted(slots[mid])]
    if mid == "1054800":
        expected.insert(0, "Config/Level/Mission/1054800/Act/Act105480099.json")
    if set(scripts) != set(expected):
        return {}
    return {sc: (float(i), "provisional_48") for i, sc in enumerate(expected, 1)}


class _MissionOrderBuilder:
    def __init__(self, reader: _SourceReader, voice_sentences: dict[str, str | None] | None = None):
        self.reader = reader
        self.perf_map: dict[tuple[str, str], str] = {}
        self.pid_to_paths: dict[str, set[str]] = defaultdict(set)
        self.raid_to_mids: dict[int, list[str]] = defaultdict(list)
        self.mission_chapters: dict[str, int] = {}
        self.stage_graphs: dict[int, list[str]] = defaultdict(list)
        self.lg_index: dict[tuple[int, int], list[str]] = defaultdict(list)
        self.gg_index: dict[tuple[int, int], str] = {}
        self.mission_infos: dict[str, dict] = {}
        self.voice_sentences = voice_sentences if voice_sentences is not None else voice_sentence_map(
            _read_records(reader.read_json("ExcelOutput/TalkSentenceConfig.json")),
        )
        self._load_indexes()

    def _load_indexes(self) -> None:
        for row in _read_records(self.reader.read_json("ExcelOutput/MainMission.json")):
            if not isinstance(row, dict):
                continue
            mid_val = row.get("MainMissionID")
            cid = _extract_int(row.get("ChapterID"))
            if mid_val is not None and cid:
                self.mission_chapters[str(mid_val)] = cid

        for ptype in VALID_PERF_TYPES:
            for row in _read_records(self.reader.read_json(f"ExcelOutput/Performance{ptype}.json")):
                if not isinstance(row, dict):
                    continue
                pid = str(row.get("PerformanceID", ""))
                pp = str(row.get("PerformancePath", "")).replace("\\", "/")
                if pid and pp:
                    self.perf_map[(ptype, pid)] = pp
                    self.pid_to_paths[pid].add(pp)

        for row in _read_records(self.reader.read_json("ExcelOutput/PerformanceVideo.json")):
            if not isinstance(row, dict):
                continue
            pid = str(row.get("PerformanceID", ""))
            pp = str(row.get("PerformancePath", "")).replace("\\", "/")
            if pid and pp:
                self.perf_map[("PlayVideo", pid)] = pp

        for row in _read_records(self.reader.read_json("ExcelOutput/RaidConfig.json")):
            if not isinstance(row, dict):
                continue
            rid = _extract_int(row.get("RaidID"))
            if rid is None:
                continue
            for mid in row.get("MainMissionIDList") or ():
                mid_str = str(mid)
                if mid_str not in self.raid_to_mids[rid]:
                    self.raid_to_mids[rid].append(mid_str)

        mission_info_files: dict[str, list[str]] = defaultdict(list)
        for rel in self.reader.iter_config_paths():
            if match := LEVEL_GROUP_PATTERN.fullmatch(rel):
                self.lg_index[(int(match[1]), int(match[2]))].append(rel)
            elif match := GROUP_GRAPH_PATTERN.fullmatch(rel):
                self.gg_index[(int(match[1]), int(match[2]))] = rel
            elif match := MISSION_INFO_PATTERN.fullmatch(rel):
                mission_info_files[match[1]].append(rel)
            elif match := STAGE_BG_TALK_PATTERN.fullmatch(rel):
                self.stage_graphs[int(match[1])].append(rel)
            elif match := BATTLE_PERFORM_PATTERN.fullmatch(rel):
                self.stage_graphs[int(match[1])].append(rel)

        for rels in self.lg_index.values():
            rels.sort()
        for rels in self.stage_graphs.values():
            rels.sort()

        for mid, rels in mission_info_files.items():
            start_ids: list[int] = []
            finish_ids: list[int] = []
            sm_by_id: dict[int, dict] = {}
            for rel in sorted(rels, key=lambda item: item.endswith(".partial.json")):
                data = self.reader.read_json(rel)
                if not isinstance(data, dict):
                    continue
                for raw in data.get("StartSubMissionList") or ():
                    val = _extract_int(raw)
                    if val is not None and val not in start_ids:
                        start_ids.append(val)
                for raw in data.get("FinishSubMissionList") or ():
                    val = _extract_int(raw)
                    if val is not None and val not in finish_ids:
                        finish_ids.append(val)
                for sm in data.get("SubMissionList") or ():
                    if isinstance(sm, dict):
                        smid = _extract_int(sm.get("ID"))
                        if smid is not None:
                            sm_by_id[smid] = sm
            if not sm_by_id:
                continue
            self.mission_infos[mid] = {"start": start_ids, "finish": finish_ids, "sms": sm_by_id}
            for sm in sm_by_id.values():
                floor = _extract_int(sm.get("LevelFloorID"))
                if floor is not None and floor >= 40000000:
                    raid_id = floor // 1000
                    if mid not in self.raid_to_mids[raid_id]:
                        self.raid_to_mids[raid_id].append(mid)

    @staticmethod
    def _topo_order_submissions(mi: dict) -> tuple[list[int], dict[int, set[int]], dict[int, set[int]]]:
        sms: dict[int, dict] = mi["sms"]
        sm_ids = set(sms.keys())
        start_set = set(mi["start"]) & sm_ids
        preds: dict[int, set[int]] = defaultdict(set)
        succs: dict[int, set[int]] = defaultdict(set)
        for smid, sm in sms.items():
            if sm.get("TakeType") in ("AnySequence", "MultiSequence"):
                for raw in sm.get("TakeParamIntList") or ():
                    pred = _extract_int(raw)
                    if pred is not None and pred in sm_ids and pred != smid:
                        preds[smid].add(pred)
                        succs[pred].add(smid)

        indeg = {smid: len(preds[smid]) for smid in sm_ids}
        depth: dict[int, int] = {}
        queue: deque[int] = deque()
        for smid in sorted(sm_ids):
            if indeg[smid] == 0:
                depth[smid] = 0
                queue.append(smid)
        topo_seq: list[int] = []
        while queue:
            u = queue.popleft()
            topo_seq.append(u)
            for v in sorted(succs[u]):
                depth[v] = max(depth.get(v, 0), depth[u] + 1)
                indeg[v] -= 1
                if indeg[v] == 0:
                    queue.append(v)

        max_depth = max(depth.values(), default=0)
        for smid in sorted(sm_ids):
            if smid not in depth:
                depth[smid] = max_depth + 1
                topo_seq.append(smid)

        must_finished: dict[int, set[int]] = {}
        may_finished: dict[int, set[int]] = {}
        for u in topo_seq:
            ps = preds[u]
            if not ps:
                must_finished[u] = set()
                may_finished[u] = set()
                continue
            may_set: set[int] = set()
            pred_must_sets: list[set[int]] = []
            for p in ps:
                may_set.add(p)
                may_set.update(may_finished.get(p, ()))
                pred_must_sets.append({p} | must_finished.get(p, set()))
            may_finished[u] = may_set
            if sms[u].get("TakeType") == "AnySequence" and len(pred_must_sets) > 1:
                # AnySequence with multiple predecessors only requires one to finish.
                must_finished[u] = set.intersection(*pred_must_sets)
            else:
                must_finished[u] = set.union(*pred_must_sets)

        def sort_key(smid: int) -> tuple[int, int, int]:
            if smid in start_set:
                tier = 0
            elif preds[smid] or succs[smid] or sms[smid].get("TakeType") == "Auto":
                tier = 1
            else:
                tier = 2
            return (depth[smid], tier, smid)

        return sorted(sm_ids, key=sort_key), must_finished, may_finished

    @staticmethod
    def _eval_enable_cond(
        cond_obj: object,
        active_sm: int,
        must_finished: dict[int, set[int]],
        mission_sm_ids: set[int],
    ) -> bool:
        if not isinstance(cond_obj, dict):
            return True
        conds = cond_obj.get("Conditions")
        if not conds:
            return True
        op = str(cond_obj.get("Operation", "And"))
        results: list[bool] = []
        for cond in conds:
            if not isinstance(cond, dict):
                continue
            if cond.get("Type") == "SubMission":
                cid = _extract_int(cond.get("ID"))
                if cid is None or cid not in mission_sm_ids:
                    results.append(True)
                    continue
                phase = str(cond.get("Phase", "Accept"))
                if phase in ("Accept", "Started"):
                    results.append(cid == active_sm)
                elif phase == "Finish":
                    results.append(cid in must_finished[active_sm])
                else:
                    results.append(True)
            else:
                results.append(True)
        if not results:
            return True
        return any(results) if op == "Or" else all(results)

    @classmethod
    def _eval_predicate(
        cls,
        pred: object,
        active_sm: int,
        must_finished: dict[int, set[int]],
        may_finished: dict[int, set[int]],
        mission_sm_ids: set[int],
    ) -> bool | None:
        if not isinstance(pred, dict):
            return None
        ptype = str(pred.get("$type", "")).rsplit(".", 1)[-1]
        if ptype == "ByCompareSubMissionState":
            cid = _extract_int(pred.get("SubMissionID"))
            if cid is None or cid not in mission_sm_ids:
                return None
            state = str(pred.get("SubMissionState", ""))
            inverse = bool(pred.get("Inverse", False))
            if state in ("Started", "Accept"):
                res: bool | None = cid == active_sm
            elif state == "Finish":
                if cid in must_finished[active_sm]:
                    res = True
                elif cid == active_sm or active_sm in may_finished[cid]:
                    res = False
                else:
                    return None
            elif state == "None":
                if cid == active_sm or cid in must_finished[active_sm]:
                    res = False
                elif active_sm in may_finished[cid]:
                    res = True
                else:
                    return None
            else:
                return None
            return (not res) if inverse else res
        if ptype == "ByAnd":
            subs = [
                cls._eval_predicate(sub, active_sm, must_finished, may_finished, mission_sm_ids)
                for sub in (pred.get("PredicateList") or ())
            ]
            if any(item is False for item in subs):
                return False
            if subs and all(item is True for item in subs):
                return True
            return None
        if ptype == "ByAny":
            subs = [
                cls._eval_predicate(sub, active_sm, must_finished, may_finished, mission_sm_ids)
                for sub in (pred.get("PredicateList") or ())
            ]
            if any(item is True for item in subs):
                return True
            if subs and all(item is False for item in subs):
                return False
            return None
        if ptype == "ByNot":
            sub = cls._eval_predicate(pred.get("Predicate"), active_sm, must_finished, may_finished, mission_sm_ids)
            return None if sub is None else (not sub)
        return None

    def _collect_events_from_graph(
        self,
        rel: object,
        mid: str,
        active_sm: int,
        must_finished: dict[int, set[int]],
        may_finished: dict[int, set[int]],
        mission_sm_ids: set[int],
        events: list[tuple[str, str]],
        visited_graphs: set[tuple[str, int]],
    ) -> None:
        if not rel or not isinstance(rel, str):
            return
        norm = _SourceReader._norm(rel)
        visit_key = (norm, active_sm)
        if visit_key in visited_graphs:
            return
        visited_graphs.add(visit_key)
        data = self.reader.read_json(norm)
        if not isinstance(data, dict):
            return

        def walk(node: object) -> None:
            if isinstance(node, list):
                for item in node:
                    walk(item)
                return
            if not isinstance(node, dict):
                return
            node_type = str(node.get("$type", "")).rsplit(".", 1)[-1]
            if node_type == "PredicateTaskList":
                verdict = self._eval_predicate(
                    node.get("Predicate"), active_sm, must_finished, may_finished, mission_sm_ids
                )
                if verdict is True:
                    walk(node.get("SuccessTaskList"))
                elif verdict is False:
                    walk(node.get("FailedTaskList"))
                else:
                    walk(node.get("SuccessTaskList"))
                    walk(node.get("FailedTaskList"))
                return
            if node_type == "SwitchCase":
                matched_definite = False
                for case in node.get("TaskList") or ():
                    if not isinstance(case, dict):
                        continue
                    verdict = self._eval_predicate(
                        case.get("Predicate"), active_sm, must_finished, may_finished, mission_sm_ids
                    )
                    if verdict is True:
                        walk(case.get("SuccessTaskList"))
                        matched_definite = True
                        break
                    if verdict is None:
                        walk(case.get("SuccessTaskList"))
                if not matched_definite:
                    walk(node.get("DefaultTask"))
                return

            if node_type in ("TriggerPerformance", "NONAIBLAJKA"):
                pid_int = _extract_int(node.get("PerformanceID") if node_type == "TriggerPerformance" else node.get("HNPDLANHONH"))
                ptype = str(node.get("PerformanceType", "") if node_type == "TriggerPerformance" else node.get("DNGFHOEACBI", ""))
                if pid_int is not None and ptype == "PlayVideo":
                    pp = self.perf_map.get(("PlayVideo", str(pid_int)))
                    if pp:
                        events.append(("perf_path", pp))
                # Ignore other non-dialogue performance types so video IDs never collide with Act IDs.
                elif pid_int is not None and (not ptype or ptype in VALID_PERF_TYPES):
                    pid = str(pid_int)
                    pp = self.perf_map.get((ptype, pid))
                    if pp:
                        events.append(("perf_path", pp))
                    else:
                        for candidate in sorted(self.pid_to_paths.get(pid, ())):
                            events.append(("perf_path", candidate))
                    if not pp or PERFORMANCE_FILE_PID.search(pp):
                        events.append(("perf_id", pid))
            elif node_type == "PlayMunicipalChat":
                cfg_path = node.get("NewMunicipalChatConfigPath")
                if isinstance(cfg_path, str) and cfg_path.endswith(".json"):
                    events.extend(("sid", sid) for sid in municipal_chat_sentence_ids(self.reader.read_json(cfg_path)))
            elif node_type in ("PlayMissionTalk", "PlayAndWaitSimpleTalk", "PlaySimpleTalk"):
                has_sentences = False
                for item in node.get("SimpleTalkList") or ():
                    if isinstance(item, dict):
                        sid_int = _extract_int(item.get("TalkSentenceID"))
                        if sid_int:
                            events.append(("sid", str(sid_int)))
                            has_sentences = True
                if node_type == "PlayMissionTalk" and not has_sentences:
                    events.extend(("sid", str(sid)) for sid in mission_talk_range(node))
            elif node_type == "PlayNPCBubbleTalk":
                for item in node.get("BubbleTalkInfoList") or ():
                    if isinstance(item, dict):
                        sid_int = _extract_int(item.get("TalkSentenceID"))
                        if sid_int:
                            events.append(("sid", str(sid_int)))
            elif node_type == "PlayNPCSingleBubbleTalk" or node_type == "PlayMultiVoiceTalk":
                sid_int = _extract_int(node.get("TalkSentenceID"))
                if sid_int:
                    events.append(("sid", str(sid_int)))
            elif node_type == "PerformanceTransition":
                if node.get("TextEnabled", True):
                    sid_int = _extract_int(node.get("TalkSentenceID"))
                    if sid_int:
                        events.append(("sid", str(sid_int)))
            elif node_type in VOICE_TASKS:
                events.extend(("sid", sid) for sid in voice_sentence_ids(node, self.voice_sentences))
            elif node_type in ("WaitCustomString", "TriggerCustomString"):
                cs = node.get("CustomString")
                val = cs.get("Value") if isinstance(cs, dict) else None
                if val and isinstance(val, str):
                    if match := TALK_SENTENCE_SIGNAL.search(val):
                        events.append(("sid", match[1]))
                    if node_type == "WaitCustomString":
                        talk_rel = f"Config/Level/Mission/{mid}/Talk/{val}.json"
                        if self.reader.exists(talk_rel):
                            self._collect_events_from_graph(
                                talk_rel, mid, active_sm, must_finished, may_finished, mission_sm_ids, events, visited_graphs
                            )

            for key in NESTED_GRAPH_KEYS:
                nested = node.get(key)
                if isinstance(nested, str) and nested.endswith(".json"):
                    self._collect_events_from_graph(
                        nested, mid, active_sm, must_finished, may_finished, mission_sm_ids, events, visited_graphs
                    )

            for key, value in node.items():
                if key == "Predicate" or key in NESTED_GRAPH_KEYS:
                    continue
                if isinstance(value, (dict, list)):
                    walk(value)

        walk(data.get("OnInitSequece"))
        walk(data.get("OnStartSequece"))

    @staticmethod
    def _optional_submissions(mi: dict, may_finished: dict[int, set[int]]) -> set[int]:
        sms = mi["sms"]
        protected = set(mi["start"]) | set(mi["finish"])
        optional: set[int] = set()
        for smid, sm in sms.items():
            cancelled: set[int] = set()
            for action in sm.get("FinishActionList") or ():
                if not isinstance(action, dict) or action.get("FinishActionType") != "delSubMission":
                    continue
                for value in action.get("FinishActionPara") or ():
                    target = _extract_int(value)
                    if target in sms and target != smid and target not in protected and sms[target].get("IsCanDelete"):
                        cancelled.add(target)
            if not cancelled:
                continue
            # A chain removed together is optional only where no remaining sub-mission depends on it.
            required = set().union(*(ancestors for target, ancestors in may_finished.items() if target not in cancelled))
            optional.update(cancelled - required)
        return optional

    def _collect_mission_events(
        self, mid: str, visited_mids: set[str] | None = None,
    ) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
        if visited_mids is None:
            visited_mids = set()
        if mid in visited_mids or mid not in self.mission_infos:
            return [], []
        visited_mids.add(mid)
        mi = self.mission_infos[mid]
        ordered_sms, must_finished, may_finished = self._topo_order_submissions(mi)
        sm_ids = set(mi["sms"])
        optional = self._optional_submissions(mi, may_finished)

        sm_group_pairs: dict[int, list[tuple[int, int]]] = {}
        group_ref_count: dict[tuple[int, int], int] = defaultdict(int)
        for smid in ordered_sms:
            sm = mi["sms"][smid]
            pairs: list[tuple[int, int]] = []
            floor = _extract_int(sm.get("LevelFloorID"))
            if floor is not None:
                for raw_gid in sm.get("GroupIDList") or ():
                    gid = _extract_int(raw_gid)
                    if gid is not None:
                        pair = (floor, gid)
                        if pair not in pairs:
                            pairs.append(pair)
            if not pairs:
                wp_gid = _extract_int(sm.get("WayPointGroupID"))
                wp_floor = _extract_int(sm.get("WayPointFloorID")) or floor
                if wp_floor is not None and wp_gid is not None:
                    pairs.append((wp_floor, wp_gid))
            sm_group_pairs[smid] = pairs
            for pair in pairs:
                group_ref_count[pair] += 1

        ordinary_events: list[tuple[str, str]] = []
        optional_events: list[tuple[str, str]] = []
        events = ordinary_events
        visited_graphs: set[tuple[str, int]] = set()

        def emit_graph(rel: object, active_sm: int) -> None:
            self._collect_events_from_graph(
                rel, mid, active_sm, must_finished, may_finished, sm_ids, events, visited_graphs
            )

        def emit_raid(raid_id: int) -> None:
            for raid_mid in self.raid_to_mids.get(raid_id, ()):
                ordinary, extra = self._collect_mission_events(raid_mid, visited_mids)
                events.extend(ordinary)
                optional_events.extend(extra)

        def walk_pairs(target_pairs: list[tuple[int, int]], active_sm: int) -> None:
            for fl, gid in target_pairs:
                for lg_rel in self.lg_index.get((fl, gid), ()):
                    lg = self.reader.read_json(lg_rel)
                    if not isinstance(lg, dict):
                        continue
                    for gkey in ("LevelGraph", "InitLevelGraph"):
                        emit_graph(lg.get(gkey), active_sm)
                    for coll_key in ("NPCList", "PropList", "AnchorList", "MonsterList"):
                        for obj in lg.get(coll_key) or ():
                            if not isinstance(obj, dict):
                                continue
                            dlg = obj.get("Dialog")
                            if isinstance(dlg, dict) and self._eval_enable_cond(
                                dlg.get("EnableCondition"), active_sm, must_finished, sm_ids
                            ):
                                emit_graph(dlg.get("LevelGraph"), active_sm)
                                for pack in dlg.get("PackList") or ():
                                    if isinstance(pack, dict) and self._eval_enable_cond(
                                        pack.get("EnableCondition"), active_sm, must_finished, sm_ids
                                    ):
                                        emit_graph(pack.get("InitLevelGraph"), active_sm)
                            emit_graph(obj.get("InitLevelGraph"), active_sm)
                emit_graph(self.gg_index.get((fl, gid)), active_sm)

        for smid in sorted(ordered_sms, key=optional.__contains__):
            events = optional_events if smid in optional else ordinary_events
            sm = mi["sms"][smid]
            pairs = sm_group_pairs[smid]
            unique_pairs = [pair for pair in pairs if group_ref_count[pair] == 1]
            shared_pairs = [pair for pair in pairs if group_ref_count[pair] > 1]

            mj = sm.get("MissionJsonPath")
            mj_waits_talk = False
            if isinstance(mj, str) and mj:
                mj_data = self.reader.read_json(mj)
                if isinstance(mj_data, dict):
                    seqs = [
                        seq for seq in (mj_data.get("OnStartSequece") or ())
                        if isinstance(seq, dict) and seq.get("TaskList")
                    ]
                    if seqs and all(
                        any(
                            isinstance(task, dict) and str(task.get("$type", "")).endswith("WaitCustomString")
                            for task in seq["TaskList"]
                        )
                        for seq in seqs
                    ):
                        mj_waits_talk = True

            if mj and not mj_waits_talk:
                emit_graph(mj, smid)
            if sm.get("FinishType") == "RaidFinishedAndTransfer":
                param_int = _extract_int(sm.get("ParamInt1"))
                if param_int:
                    emit_raid(param_int)
                    if param_int >= 40000000:
                        emit_raid(param_int // 1000)
            walk_pairs(unique_pairs, smid)
            if sm.get("FinishType") in ("StageWin", "BattleWinWithCustomValue"):
                stage_id = _extract_int(sm.get("ParamInt1"))
                if stage_id:
                    for stage_rel in self.stage_graphs.get(stage_id, ()):
                        emit_graph(stage_rel, smid)
            if mj and mj_waits_talk:
                emit_graph(mj, smid)
            walk_pairs(shared_pairs, smid)
        return ordinary_events, optional_events

    def _is_sibling(self, mid: str, src_mid: str) -> bool:
        if mid == src_mid:
            return True
        chap = self.mission_chapters.get(mid)
        if chap and chap == self.mission_chapters.get(src_mid):
            return True
        return len(mid) >= 5 and len(src_mid) >= 5 and mid[:5] == src_mid[:5]

    @staticmethod
    def _mid_sort_val(mid: str) -> tuple[int, str]:
        return (int(mid), mid) if mid.isdigit() else (0, mid)

    def compute(self, conn: sqlite3.Connection) -> tuple[dict[str, dict[str, tuple[float, str]]], int, int]:
        mission_scripts: dict[str, list[str]] = defaultdict(list)
        script_sids: dict[tuple[str, str], set[str]] = defaultdict(set)
        for mid, script, sid in conn.execute(
            "SELECT mission_id, script, sentence_id FROM lines WHERE mission_id!='unlinked' AND script!='unlinked'"
        ):
            script_sids[(mid, script)].add(sid)
        for mid, script in conn.execute(
            "SELECT DISTINCT mission_id, script FROM lines WHERE mission_id!='unlinked' AND script!='unlinked'"
        ):
            mission_scripts[mid].append(script)

        own_maps: dict[str, tuple[dict[str, int], dict[str, int], dict[str, int], dict[str, int]]] = {}
        ordinary_counts: dict[str, int] = {}
        global_path_hits: dict[str, list[tuple[str, int]]] = defaultdict(list)
        global_pid_hits: dict[str, list[tuple[str, int]]] = defaultdict(list)
        global_sid_hits: dict[str, list[tuple[str, int]]] = defaultdict(list)

        for src_mid in sorted(self.mission_infos):
            ordinary, optional = self._collect_mission_events(src_mid)
            events = ordinary + optional
            if not events:
                continue
            ordinary_counts[src_mid] = len(ordinary)
            path_rank: dict[str, int] = {}
            pid_rank: dict[str, int] = {}
            sid_rank: dict[str, int] = {}
            p7_rank: dict[str, int] = {}
            for idx, (kind, val) in enumerate(events, 1):
                if kind == "perf_path":
                    if val not in path_rank:
                        path_rank[val] = idx
                        global_path_hits[val].append((src_mid, idx))
                elif kind == "perf_id":
                    if val not in pid_rank:
                        pid_rank[val] = idx
                        global_pid_hits[val].append((src_mid, idx))
                elif kind == "sid":
                    if val not in sid_rank:
                        sid_rank[val] = idx
                        if not val.startswith("1000000"):
                            global_sid_hits[val].append((src_mid, idx))
                    if len(val) == 9 and val.isdigit() and not val.startswith("1000000"):
                        p7_rank.setdefault(val[:7], idx)
            own_maps[src_mid] = (path_rank, pid_rank, sid_rank, p7_rank)

        total_missions = len(mission_scripts)
        total_scripts = sum(len(items) for items in mission_scripts.values())
        orders: dict[str, dict[str, tuple[float, str]]] = {}

        for mid, scripts in mission_scripts.items():
            if mid.startswith("10548") or mid in {"8048117", "8048118", "8048119", "8048120", "8048121"}:
                if reviewed := _reviewed_48_order(mid, scripts):
                    orders[mid] = reviewed
                    continue
                if mid.startswith("10548") and (provisional := _early_48_order(mid, scripts)):
                    orders[mid] = provisional
                    continue
            # 《死亡蕉社》的并行关卡组会把第六幕排到第二幕前。仅在十幕齐全时
            # 使用已核对的配音顺序，保留其他来源及后续新增脚本的任务图排序。
            if mid == "1034212":
                clips = [f"Story/Discussion/Mission/{mid}/DS{mid}{slot:02d}.json" for slot in range(1, 11)]
                if set(scripts) == set(clips) and all(
                    sid.startswith("103447") for sc in clips for sid in script_sids[mid, sc]
                ):
                    orders[mid] = {sc: (float(i), "reviewed_voice_order") for i, sc in enumerate(clips, 1)}
                    continue
            raw_ranks: dict[str, tuple[bool, int, tuple[int, str], int]] = {}
            own = own_maps.get(mid)
            mid_key = self._mid_sort_val(mid)

            for sc in scripts:
                base_sc = sc.split("::timeline-")[0]
                file_pid_match = PERFORMANCE_FILE_PID.search(base_sc)
                file_pid = file_pid_match[1] if file_pid_match else ""
                sids = script_sids[(mid, sc)]

                own_rank: int | None = None
                if own is not None:
                    path_rank, pid_rank, sid_rank, p7_rank = own
                    own_rank = path_rank.get(base_sc)
                    if own_rank is None and file_pid:
                        own_rank = pid_rank.get(file_pid)
                    if own_rank is None:
                        hits = [sid_rank[s] for s in sids if s in sid_rank]
                        if hits:
                            own_rank = min(hits)
                    if own_rank is None and (sc.startswith("Recovered/") or "::timeline-" in sc):
                        p7_hits = [p7_rank[s[:7]] for s in sids if len(s) == 9 and s.isdigit() and s[:7] in p7_rank]
                        if p7_hits:
                            own_rank = min(p7_hits)

                if own_rank is not None:
                    raw_ranks[sc] = (own_rank > ordinary_counts[mid], 0, (0, ""), own_rank)
                    continue

                sibling_cands = [item for item in global_path_hits.get(base_sc, ()) if self._is_sibling(mid, item[0])]
                if not sibling_cands and file_pid:
                    sibling_cands = [item for item in global_pid_hits.get(file_pid, ()) if self._is_sibling(mid, item[0])]
                if not sibling_cands:
                    for s in sids:
                        if s in global_sid_hits:
                            sibling_cands.extend(item for item in global_sid_hits[s] if self._is_sibling(mid, item[0]))
                if sibling_cands:
                    best_src, best_rank = min(sibling_cands, key=lambda item: (
                        item[1] > ordinary_counts[item[0]], self._mid_sort_val(item[0]), item[1],
                    ))
                    tier = -1 if self._mid_sort_val(best_src) < mid_key else 1
                    raw_ranks[sc] = (best_rank > ordinary_counts[best_src], tier, self._mid_sort_val(best_src), best_rank)

            if raw_ranks:
                ordered = sorted(raw_ranks.items(), key=lambda item: (item[1], item[0]))
                orders[mid] = {
                    sc: (float(index), OPTIONAL_SUB_MISSION if key[0] else "mission_graph")
                    for index, (sc, key) in enumerate(ordered, 1)
                }
                for sc in scripts:
                    if sc in raw_ranks or sc not in CAPTION_AFTER:
                        continue
                    anchor, offset = CAPTION_AFTER[sc]
                    if anchor in raw_ranks and orders[mid][anchor][1] == "mission_graph":
                        orders[mid][sc] = (orders[mid][anchor][0] + offset, "reviewed_caption_order")
        return orders, total_missions, total_scripts


def compute_mission_script_orders(
    source: Path | str, conn: sqlite3.Connection, *, voice_sentences: dict[str, str | None] | None = None,
) -> tuple[dict[str, dict[str, tuple[float, str]]], int, int]:
    """Compute per-mission script order ranks from raw source dir or archive ZIP."""
    with _SourceReader(source) as reader:
        return _MissionOrderBuilder(reader, voice_sentences).compute(conn)


def _write_script_order_rows(
    conn: sqlite3.Connection,
    rows: list[tuple[str, str, float, str]],
    stats: dict,
) -> dict:
    ensure_script_order_schema(conn)
    # Callers may pass a DatasetConnection whose __exit__ closes the connection; commit explicitly instead of `with conn:`.
    try:
        conn.execute("DELETE FROM script_order")
        conn.executemany(
            "INSERT INTO script_order(mission_id, script, rank, source) VALUES(?,?,?,?)",
            rows,
        )
        conn.execute(
            "INSERT OR REPLACE INTO info(key,value) VALUES('mission_script_order_stats',?)",
            (json.dumps(stats, ensure_ascii=False),),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return stats


def apply_mission_script_orders(
    source: Path | str, conn: sqlite3.Connection, *, voice_sentences: dict[str, str | None] | None = None,
) -> dict:
    """Compute and persist per-mission script ranks in `script_order` without altering lines/vectors."""
    orders, total_missions, total_scripts = compute_mission_script_orders(source, conn, voice_sentences=voice_sentences)
    rows = [
        (mid, script, rank, origin)
        for mid in sorted(orders)
        for script, (rank, origin) in sorted(orders[mid].items(), key=lambda item: item[1][0])
    ]
    stats = {
        "missions": len(orders),
        "scripts": len(rows),
        "optional_scripts": sum(row[3] == OPTIONAL_SUB_MISSION for row in rows),
        "total_missions": total_missions,
        "total_scripts": total_scripts,
        "source": "mission_graph",
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    return _write_script_order_rows(conn, rows, stats)


def export_script_orders(conn: sqlite3.Connection, output: Path | str) -> dict:
    """Export stored `script_order` rows as compact JSON or `.json.gz`."""
    ensure_script_order_schema(conn)
    rows = [
        [row[0], row[1], float(row[2]), row[3]]
        for row in conn.execute("SELECT mission_id, script, rank, source FROM script_order ORDER BY mission_id, rank, script")
    ]
    info_row = conn.execute("SELECT value FROM info WHERE key='mission_script_order_stats'").fetchone()
    stats = json.loads(info_row[0]) if info_row else {
        "missions": len({r[0] for r in rows}),
        "scripts": len(rows),
        "source": "mission_graph",
    }
    payload = json.dumps({"stats": stats, "rows": rows}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    target = Path(output).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.suffix == ".gz":
        with gzip.open(target, "wb") as stream:
            stream.write(payload)
    else:
        target.write_bytes(payload)
    return {"output": str(target), "bytes": target.stat().st_size, "rows": len(rows), "stats": stats}


def import_script_orders(conn: sqlite3.Connection, payload_path: Path | str) -> dict:
    """Import an exported `.json` or `.json.gz` `script_order` payload into `conn`."""
    source = Path(payload_path).resolve()
    if not source.is_file():
        raise ValueError(f"找不到脚本顺序数据文件：{source}")
    if source.suffix == ".gz":
        with gzip.open(source, "rb") as stream:
            data = json.loads(stream.read().decode("utf-8"))
    else:
        data = json.loads(source.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
        raise ValueError("脚本顺序数据格式无效")
    rows = [
        (str(item[0]), str(item[1]), float(item[2]), str(item[3]) if len(item) > 3 else "mission_graph")
        for item in data["rows"]
    ]
    base_stats = data.get("stats") if isinstance(data.get("stats"), dict) else {}
    total_missions = conn.execute(
        "SELECT count(DISTINCT mission_id) FROM lines WHERE mission_id!='unlinked' AND script!='unlinked'"
    ).fetchone()[0]
    total_scripts = conn.execute(
        "SELECT count(DISTINCT mission_id || ':' || script) FROM lines WHERE mission_id!='unlinked' AND script!='unlinked'"
    ).fetchone()[0]
    stats = {
        **base_stats,
        "missions": len({row[0] for row in rows}),
        "scripts": len(rows),
        "optional_scripts": sum(row[3] == OPTIONAL_SUB_MISSION for row in rows),
        "total_missions": total_missions,
        "total_scripts": total_scripts,
        "source": base_stats.get("source", "mission_graph"),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    return _write_script_order_rows(conn, rows, stats)
