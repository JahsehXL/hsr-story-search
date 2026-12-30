"""Build a traceable Chinese dialogue dataset from expanded game JSON files."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
import unicodedata
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timezone
from functools import cache, lru_cache
from pathlib import Path
from typing import Callable

from .mission_order import (
    LEVEL_GROUP_PATTERN, MISSION_INFO_PATTERN, OPTIONAL_SUB_MISSION, VALID_PERF_TYPES, VOICE_TASKS,
    _extract_int, apply_mission_script_orders, ensure_script_order_schema, mission_talk_range,
    municipal_chat_sentence_ids, voice_sentence_ids, voice_sentence_map,
)
from .version_metadata import load_metadata, normalize_name


SCHEMA_VERSION = 1
IMPORTER_VERSION = 17
VIDEO_CAPTIONS = Path(__file__).parent / "resources" / "video_captions.json"
QTE_INTRO_SCRIPT = "Config/Level/Mission/1054703/Act/Act105470317.json"
QTE_PANEL = "UI/Talk/Qte/QTEPanel_CS_Chap05_Act641.prefab"
SCENE_CONTEXTS = Path(__file__).parent / "resources" / "scene_contexts.json"
DIALOGUE_ORIGINS = Path(__file__).parent / "resources" / "dialogue_origins.json"
MISSION_TRIGGER_PATTERN = "Config/Level/Mission/*/Mission_*.json"
SCRIPT_PATTERNS = (MISSION_TRIGGER_PATTERN, "Config/Level/Mission/*/Act/*.json",
                   "Story/Discussion/Mission/*/*.json", "Story/Mission/*/*.json")
TYPE_NAMES = {"Main": "开拓任务", "Branch": "支线任务", "Companion": "同行任务", "Daily": "每日任务"}
TAG_PATTERN = re.compile(r"</?(?:color|size|b|i|it|u|s|align|alpha|voffset|font|material|link|noparse|unbreak|unbreakable|icon)(?=[\s=>])[^>]*>", re.I)
RUBY_PATTERN = re.compile(r"\{RUBY_B#([^}]*)\}(.*?)\{RUBY_E#\}")
TEXTJOIN_PATTERN = re.compile(r"\{TEXTJOIN#(\d+)\}")
VERIFIED_SCENES = (
    # 雅利洛-Ⅵ「躲得过初一，躲不过十五」，与布洛妮娅对峙及战后对白。
    # TalkSentenceConfig carries the dialogue, but the exported scripts omit its references.
    ("1010301", "Verified/Mission/1010301/2011106.json", (
        201110501, 201110502, 201110503, 201110504, 201110505, 201110506, 201110507,
        201110508, 201110510, 201110511, 201110512, 201110513, 201110514, 201110515,
        201110601, 201110602, 201110603, 201110604, 201110605,
    )),
    # 4.8 活动《「嗯呢」乐园交响》：GroupGraph 内 PlayMissionTalk 对白（G109 电视广告 / G143 回旋开场）。
    ("8048117", "Verified/Mission/8048117/8411710.json", (841171000, 841171001, 841171002)),
    ("8048118", "Verified/Mission/8048118/8411735.json", (841173500,)),
)
VERIFIED_SCRIPT_OWNERS = {
    # The game packages these performances under the preceding mission's asset directory.
    "Story/Discussion/Mission/1032801/DS103280108.json": "1032802",
    "Story/Mission/1032801/Story103280110.json": "1032802",
    # 4.8: optional Express dialogues before departure live under 1054804/Act.
    "Config/Level/Mission/1054804/Act/Act105480416.json": "1054800",
    "Config/Level/Mission/1054804/Act/Act105480417.json": "1054800",
    # 4.8 活动《「嗯呢」乐园交响》五章（8048117 序奏 -> 8048120 变奏 -> 8048121 协奏 -> 8048118 回旋 -> 8048119 尾声）。
    "Config/Level/Mission/5014801/Act/Act501480100.json": "8048117",
    "Story/Discussion/Mission/8048117/DS804811724.json": "8048120",
    "Story/Discussion/Mission/8048117/DS804811725.json": "8048120",
    "Story/Discussion/Mission/8048117/DS804811726.json": "8048120",
    "Story/Discussion/Mission/8048117/DS804811743.json": "8048120",
    "Config/Level/Mission/8048117/Act/Act804811761.json": "8048120",
    "Story/Discussion/Mission/8048117/DS804811727.json": "8048121",
    "Story/Discussion/Mission/8048117/DS804811728.json": "8048121",
    "Story/Discussion/Mission/8048117/DS804811729.json": "8048121",
    "Story/Discussion/Mission/8048117/DS804811730.json": "8048121",
    "Story/Discussion/Mission/8048117/DS804811731.json": "8048121",
    "Story/Mission/8048117/Story804811732.json": "8048121",
    "Config/Level/Mission/8048117/Act/Act804811733.json": "8048121",
    "Story/Discussion/Mission/8048117/DS804811734.json": "8048121",
    "Config/Level/Mission/8048117/Act/Act804811756.json": "8048121",
    "Config/Level/Mission/8048117/Act/Act804811762.json": "8048121",
    "Config/Level/Mission/8048117/Act/Act804811763.json": "8048121",
    "Config/Level/Mission/8048117/Act/Act804811764.json": "8048121",
    "Story/Discussion/Mission/8048117/DS804811736.json": "8048118",
    "Story/Discussion/Mission/8048117/DS804811737.json": "8048118",
    "Story/Discussion/Mission/8048117/DS804811738.json": "8048118",
    "Config/Level/Mission/8048117/Act/Act804811740.json": "8048118",
    "Config/Level/Mission/8048117/Act/Act804811765.json": "8048118",
    "Config/Level/Mission/8048117/Act/Act804811766.json": "8048118",
    "Story/Discussion/Mission/8048117/DS804811744.json": "8048119",
    "Story/Discussion/Mission/8048117/DS804811745.json": "8048119",
    "Story/Discussion/Mission/8048117/DS804811746.json": "8048119",
    "Story/Discussion/Mission/8048117/DS804811747.json": "8048119",
    "Config/Level/Mission/8048117/Act/Act804811750.json": "8048119",
    "Config/Level/Mission/8048117/Act/Act804811753.json": "8048119",
}
VERIFIED_TIMELINES = {
    "1380110": ("1033801", "Story/Discussion/Mission/1033801/DS103380110.json"),
    # 4.8 《「祂」的盲点》：返回收容间途中及同义配音变体（前缀 15804xx）。
    "1580414": ("1054802", ""),
    "1580415": ("1054802", ""),
    # 4.8 活动《「嗯呢」乐园交响》全部 41 段 DS/Story timeline 归属（8048117-8048121）。
    "8411701": ("8048117", "Story/Discussion/Mission/8048117/DS804811701.json"),
    "8411703": ("8048117", "Story/Discussion/Mission/8048117/DS804811703.json"),
    "8411704": ("8048117", "Story/Mission/8048117/Story804811704.json"),
    "8411705": ("8048117", "Story/Discussion/Mission/8048117/DS804811705.json"),
    "8411706": ("8048117", "Story/Discussion/Mission/8048117/DS804811706.json"),
    "8411707": ("8048117", "Story/Discussion/Mission/8048117/DS804811707.json"),
    "8411708": ("8048117", "Story/Discussion/Mission/8048117/DS804811708.json"),
    "8411711": ("8048117", "Story/Discussion/Mission/8048117/DS804811711.json"),
    "8411712": ("8048117", "Story/Discussion/Mission/8048117/DS804811712.json"),
    "8411713": ("8048117", "Story/Discussion/Mission/8048117/DS804811713.json"),
    "8411714": ("8048117", "Story/Discussion/Mission/8048117/DS804811714.json"),
    "8411716": ("8048117", "Story/Discussion/Mission/8048117/DS804811716.json"),
    "8411717": ("8048117", "Story/Discussion/Mission/8048117/DS804811717.json"),
    "8411718": ("8048117", "Story/Discussion/Mission/8048117/DS804811718.json"),
    "8411719": ("8048117", "Story/Discussion/Mission/8048117/DS804811719.json"),
    "8411720": ("8048117", "Story/Mission/8048117/Story804811720.json"),
    "8411721": ("8048117", "Story/Discussion/Mission/8048117/DS804811721.json"),
    "8411722": ("8048117", "Story/Discussion/Mission/8048117/DS804811722.json"),
    "8411723": ("8048117", "Story/Discussion/Mission/8048117/DS804811723.json"),
    "8411740": ("8048117", "Story/Discussion/Mission/8048117/DS804811740.json"),
    "8411741": ("8048117", "Story/Discussion/Mission/8048117/DS804811741.json"),
    "8411742": ("8048117", "Story/Discussion/Mission/8048117/DS804811742.json"),
    "8411754": ("8048117", "Story/Discussion/Mission/8048117/DS804811754.json"),
    "8411724": ("8048120", "Story/Discussion/Mission/8048117/DS804811724.json"),
    "8411725": ("8048120", "Story/Discussion/Mission/8048117/DS804811725.json"),
    "8411726": ("8048120", "Story/Discussion/Mission/8048117/DS804811726.json"),
    "8411743": ("8048120", "Story/Discussion/Mission/8048117/DS804811743.json"),
    "8411727": ("8048121", "Story/Discussion/Mission/8048117/DS804811727.json"),
    "8411728": ("8048121", "Story/Discussion/Mission/8048117/DS804811728.json"),
    "8411729": ("8048121", "Story/Discussion/Mission/8048117/DS804811729.json"),
    "8411730": ("8048121", "Story/Discussion/Mission/8048117/DS804811730.json"),
    "8411731": ("8048121", "Story/Discussion/Mission/8048117/DS804811731.json"),
    "8411732": ("8048121", "Story/Mission/8048117/Story804811732.json"),
    "8411734": ("8048121", "Story/Discussion/Mission/8048117/DS804811734.json"),
    "8411736": ("8048118", "Story/Discussion/Mission/8048117/DS804811736.json"),
    "8411737": ("8048118", "Story/Discussion/Mission/8048117/DS804811737.json"),
    "8411738": ("8048118", "Story/Discussion/Mission/8048117/DS804811738.json"),
    "8411744": ("8048119", "Story/Discussion/Mission/8048117/DS804811744.json"),
    "8411745": ("8048119", "Story/Discussion/Mission/8048117/DS804811745.json"),
    "8411746": ("8048119", "Story/Discussion/Mission/8048117/DS804811746.json"),
    "8411747": ("8048119", "Story/Discussion/Mission/8048117/DS804811747.json"),
    # 《火车大劫案》共有三段过场。源脚本存在，台词见任务实录。
    "1032302": ("1032301", "Story/Mission/1032301/Story103230102.json"),
    "1032303": ("1032301", "Story/Mission/1032301/Story103230103.json"),
    "1032304": ("1032301", "Story/Discussion/Mission/1032301/DS103230104.json"),
    # 《落水猴》实录可确认任务归属。教孩子唱歌这段的演出位置待核。
    "1034378": ("1034204", ""),
    "1034386": ("1034204", "Story/Discussion/Mission/1034204/DS103430086.json"),
    # These 2.4 scenes have their own performance graphs. Compressed IDs can
    # accidentally match 2.5 performance IDs and point at unrelated graphs.
    "2220305": ("2022003", "Story/Discussion/Mission/2022003/DS202200305.json"),
    "2220401": ("2022004", "Story/Discussion/Mission/2022004/DS202200401.json"),
    "2220501": ("2022005", "Story/Discussion/Mission/2022005/DS202200501.json"),
    "2220502": ("2022005", "Story/Discussion/Mission/2022005/DS202200502.json"),
    "2220503": ("2022005", "Story/Discussion/Mission/2022005/DS202200503.json"),
    "2220504": ("2022005", "Story/Discussion/Mission/2022005/DS202200504.json"),
    "2220505": ("2022005", "Story/Mission/2022005/Story202200505.json"),
    "2220506": ("2022005", "Config/Level/Mission/2022005/Act/Act202200506.json"),
    "2220602": ("2022006", "Story/Mission/2022006/Story202200602.json"),
    "2220604": ("2022006", "Story/Discussion/Mission/2022006/DS202200604.json"),
}
# Exact clips only. The ranges are inclusive, in playback order, and may split a
# sentence prefix across performances. Never infer adjacent IDs from these ranges.
REVIEWED_CLIPS = {
    # 助蕉 71 的配音 111–112、118–119 分别位于两段对话的前后。
    "Story/Discussion/Mission/1034212/DS103421201.json": ((103447011, 103447017),),
    "Story/Discussion/Mission/1034212/DS103421202.json": ((103447911, 103447912),),
    "Story/Discussion/Mission/1034212/DS103421203.json": ((103447111, 103447121),),
    "Story/Discussion/Mission/1034212/DS103421204.json": ((103447913, 103447914), (103447211, 103447214)),
    "Story/Discussion/Mission/1034212/DS103421205.json": ((103447311, 103447321),),
    "Story/Discussion/Mission/1034212/DS103421206.json": ((103447411, 103447427),),
    "Story/Discussion/Mission/1034212/DS103421207.json": ((103447511, 103447512),),
    "Story/Discussion/Mission/1034212/DS103421208.json": ((103447611, 103447611),),
    "Story/Discussion/Mission/1034212/DS103421209.json": ((103447711, 103447712),),
    "Story/Discussion/Mission/1034212/DS103421210.json": ((103447811, 103447815),),
    # 螺丝咕姆和黑塔的对话，第二幕加入「赞达尔」。
    "Story/Discussion/Mission/1043715/DS104371501.json": ((146791301, 146791322),),
    "Story/Discussion/Mission/1043715/DS104371502.json": ((146791401, 146791416),),
    # 飞霄与驭空。222070310–312 是人物介绍。
    "Story/Mission/2022007/Story202200701.json": ((222070102, 222070105),),
    "Story/Discussion/Mission/2022007/DS202200702.json": ((222070202, 222070224),),
    "Story/Discussion/Mission/2022007/DS202200703.json": ((222070302, 222070309),),
}
VERIFIED_TIMELINE_INSERTS = {
    # 《异乡异客》：黄泉在谈及「似曾相识」之后的共用收尾。
    "Story/Mission/1034109/Story10341091602.playable": range(103424001, 103424008),
    # 4.8 《无有一事来自空无》：联络真珠前姬子的三句开场白（避免被冗余 Act105480021 抢占）。
    "Story/Discussion/Mission/1054800/DS10548001701.playable": range(158001700, 158001703),
    # 4.8 《「祂」的盲点》：传送落单前后（中间插入丹恒短信 1509601）及 G78/G79 拆分版补全。
    "Story/Discussion/Mission/1054802/DS10548021401.playable": range(158021400, 158021404),
    "Story/Discussion/Mission/1054802/DS10548021402.playable": range(158021404, 158021407),
    "Story/Discussion/Mission/1054802/DS10548026001.playable": range(158024500, 158024502),
    "Story/Discussion/Mission/1054802/DS10548026002.playable": range(158024503, 158024505),
    "Story/Discussion/Mission/1054802/DS10548026003.playable": range(158024506, 158024508),
    "Story/Discussion/Mission/1054802/DS10548026004.playable": range(158024509, 158024511),
    "Story/Discussion/Mission/1054802/DS10548026101.playable": (158024511,),
    "Story/Discussion/Mission/1054802/DS10548026102.playable": range(158024514, 158024526),
    # 4.8 《24帧的生命》：电影院下半部续映（G91 + 配音连续性 chapter6_4_watchmaker）。
    "Story/Discussion/Mission/1054803/DS10548031801.playable": (
        *range(158031459, 158031500),
        *range(600000107, 600000111),
    ),
    # 4.8 活动《「嗯呢」乐园交响》：跨段通用台词 600000116–121 及 *99 尾段旁白精确落位。
    "Story/Discussion/Mission/8048117/DS80481171734.playable": (600000116, 600000117),
    "Story/Discussion/Mission/8048117/DS80481171735.playable": (600000120, 600000121),
    "Story/Discussion/Mission/8048117/DS80481173010.playable": (*range(841173058, 841173067), 841173099),
    "Story/Mission/8048117/Story80481170408.playable": (*range(841170430, 841170433), 841170499),
}
# WaitCustomString terminal labels whose TalkSentenceID belongs to a subsequent split scene.
VERIFIED_SKIP_WAIT_SENTENCES = {
    ("Story/Discussion/Mission/1054802/DS105480260.json", "TalkSentence_158024511"),
}
# Reviewed in-mission SMS sections: timeline-inserted or Act-triggered MessageSectionIDs.
VERIFIED_TIMELINE_MESSAGES = {
    # Inserted right after DS10548021401.playable and before DS10548021402.playable.
    "Story/Discussion/Mission/1054802/DS10548021401.playable": ("1509601", "post_msg:1509601"),
}
VERIFIED_ACT_MESSAGES = {
    "Config/Level/Mission/8048117/Act/Act804811740.json": "1510201",
}
# Reviewed standalone mission-level SMS sections: (mission_id, synthetic_script, section_id).
VERIFIED_MISSION_MESSAGES = (
    ("8048117", "Message/Mission/8048117/Message1510001.json", "1510001"),
    ("8048118", "Message/Mission/8048118/Message1510101.json", "1510101"),
)
# Cross-script conditional edges: (src_script, src_node, dst_script).
VERIFIED_CROSS_SCRIPT_EDGES = (
    # 《24帧的生命》：选择「入座观看」进入电影院（DS105480314 -> DS105480318），选择解说则跳过。
    (
        "Story/Discussion/Mission/1054803/DS105480315.json",
        "TalkSentence_ToFullCG",
        "Story/Discussion/Mission/1054803/DS105480314.json",
    ),
    (
        "Story/Discussion/Mission/1054803/DS105480314.json",
        "ALL_TALK_END",
        "Story/Discussion/Mission/1054803/DS105480318.json",
    ),
    # 《仿佛昔日又重来》：选择「前往无名域」进 405，选择「再犹豫片刻」进 406，随后汇合至 407。
    (
        "Story/Discussion/Mission/1054804/DS105480404.json",
        "TalkSentence_158040403",
        "Story/Mission/1054804/Story105480405.json::timeline-1580405",
    ),
    (
        "Story/Discussion/Mission/1054804/DS105480404.json",
        "TalkSentence_158040409",
        "Story/Mission/1054804/Story105480406.json::timeline-1580406",
    ),
)
# Option hubs that unlock a target node once all distinct options have been asked.
VERIFIED_EXHAUSTED_EDGES = (
    ("Story/Discussion/Mission/1054803/DS105480310.json", "Option_338", "SelectedAll"),
)
# Option follow-ups that return to the option hub so the player can keep asking or advance.
VERIFIED_LOOP_RETURN_EDGES = (
    ("Story/Discussion/Mission/1054802/DS105480216.json", "TalkSentence_158021631", "Option_268"),
    ("Story/Discussion/Mission/1054802/DS105480235.json", "TalkSentence_158023515", "Option_39_1"),
    ("Story/Discussion/Mission/1054802/DS105480235.json", "TalkSentence_158023519", "Option_39_1"),
    ("Story/Discussion/Mission/1054802/DS105480235.json", "TalkSentence_158023523", "Option_39_1"),
    ("Story/Discussion/Mission/1054803/DS105480310.json", "TalkSentence_158031015", "Option_338"),
    ("Story/Discussion/Mission/1054803/DS105480310.json", "TalkSentence_158031017", "Option_338"),
    ("Story/Discussion/Mission/1054803/DS105480310.json", "TalkSentence_158031019", "Option_338"),
    ("Story/Discussion/Mission/1054803/DS105480318.json", "TalkSentence_600000112", "Option_542"),
)
# Legacy or alternate scripts superseded by active level-group performances in reader view.
VERIFIED_SUPERSEDED_SCRIPTS = {
    "Config/Level/Mission/1054800/Act/Act105480021.json": ("Story/Discussion/Mission/1054800/DS105480017.json",),
    "Story/Discussion/Mission/1054802/DS105480245.json": (
        "Story/Discussion/Mission/1054802/DS105480260.json",
        "Story/Discussion/Mission/1054802/DS105480261.json",
    ),
    "Story/Mission/1054803/Story105480321.json": ("Story/Mission/1054803/Story105480320.json",),
    "Story/Mission/1054803/Story105480322.json": ("Story/Mission/1054803/Story105480320.json",),
}
VERIFIED_SCENE_LABELS = {
    "Story/Discussion/Mission/2022005/DS202200503.json::timeline-2220503": "比试结果 · 彦卿获胜",
    "Story/Discussion/Mission/2022005/DS202200504.json::timeline-2220504": "比试结果 · 云璃获胜",
    "Config/Level/Mission/2022005/Act/Act202200506.json::timeline-2220506": "比试中的战斗对白",
    # 4.8 《无有一事来自空无》 / 《二重身》
    "Config/Level/Mission/1054800/Act/Act105480099.json": "前情回顾",
    "Config/Level/Mission/1054804/Act/Act105480417.json": "可选对话 · 丹恒与三月七",
    "Config/Level/Mission/1054804/Act/Act105480416.json": "可选对话 · 姬子",
    "Story/Discussion/Mission/1054800/DS105480006.json::timeline-1580006": "二重身 · 梦境",
    "Config/Level/Mission/1054800/Act/Act105480007.json": "可选调查 · 广播新闻",
    "Story/Discussion/Mission/1054800/DS105480015.json": "返回列车",
    "Config/Level/Mission/1054800/Act/Act105480016.json": "可选 · 调查桌上的咖啡",
    "Config/Level/Mission/1054800/Act/Act105480020.json": "可选 · 听听姬子的想法",
    # 4.8 《「祂」的盲点》
    "Recovered/Mission/1054802/1580225.json": "可选 · 管道外的三月七",
    "Recovered/Mission/1054802/1580243.json": "战斗对白 · 记忆空间",
    "Recovered/Mission/1054802/1580414.json": "同义配音变体",
    # 4.8 《24帧的生命》
    "Recovered/Mission/1054803/1580306.json": "战斗对白 · 击败「沉眠」",
    "Story/Discussion/Mission/1054803/DS105480314.json": "观影路线 · 《米哈伊尔的半生》",
    "Story/Discussion/Mission/1054803/DS105480318.json": "观影续映 · 第三幕《篝火》",
    # 4.8 《仿佛昔日又重来》
    "Story/Discussion/Mission/1054804/DS105480403.json::timeline-1580403": "可选 · 听听卡芙卡的想法",
    "Config/Level/Mission/1054804/Act/Act105480419.json": "可选 · 再次与卡芙卡交谈",
    "Story/Mission/1054804/Story105480405.json::timeline-1580405": "路线分歧 · 前往无名域",
    "Story/Mission/1054804/Story105480406.json::timeline-1580406": "路线分歧 · 再犹豫片刻",
    # 4.8 活动《「嗯呢」乐园交响》
    "Message/Mission/8048117/Message1510001.json": "短信 · 三月七（序奏开场）",
    "Config/Level/Mission/5014801/Act/Act501480100.json": "可选 · 鲨牙布「危局强袭战」",
    "Message/Mission/8048118/Message1510101.json": "短信 · 艾莲",
    "Config/Level/Mission/8048117/Act/Act804811740.json": "短信 · 三月七（回旋尾声）",
}
VERIFIED_SCENE_ORDER = {
    "Config/Level/Mission/2022005/Act/Act202200506.json::timeline-2220506": 202200502.5,
    "Story/Discussion/Mission/1032301/DS103230104.json::timeline-1032304": 103230102.5,
    "Story/Discussion/Mission/1032601/DS103260107.json::timeline-1032607": 103260104.5,
}
VERIFIED_BATTLE_OWNERS = {"20332072": "1036105", "20431070": "1040408"}
# StageWin -> StageBgTalk -> BattlePlayVideo. Only import the reviewed video task.
BATTLE_CAPTIONS = {
    "Story/BattlePerformance/10307040/BattlePerform1030704001.json": ("1033807", 3760),
    "Story/BattlePerformance/20431080/BattlePerform2043108002.json": ("1040408", 4390),
}
NARRATIVE_TYPES = {"开拓任务", "Gap", "同行任务"}
SINGLE_SENTENCE_TASKS = {"PlayMultiVoiceTalk", "PerformanceTransition", "PlayScreenTransfer", "PerformanceEndBlackText"}
TALK_LIST_TASKS = {"PlayAndWaitSimpleTalk", "PlaySimpleTalk", "PlayMissionTalk", "PlayAndWaitRogueSimpleTalk", "PlayRogueSimpleTalk"}
OPTION_LIST_TASKS = {"PlayOptionTalk", "PlayRogueOptionTalk", "ConvincePlayOptionTalk"}
EXTRA_DIALOGUE_TASKS = {"PlayFullScreenTransfer", "PlayNPCBubbleTalk", "PlayNPCSingleBubbleTalk", "PlayOrigamiTraceTalk", "PlayMunicipalChat"}
DIALOGUE_TASK_TYPES = SINGLE_SENTENCE_TASKS | TALK_LIST_TASKS | OPTION_LIST_TASKS | EXTRA_DIALOGUE_TASKS | VOICE_TASKS
CONTAINER_TASK_KEYS: dict[str, tuple[str, ...]] = {
    "PredicateTaskList": ("SuccessTaskList", "FailedTaskList"),
    "RandomConfig": ("TaskList",),
    "SequenceConfig": ("TaskList",),
    "SelectorConfig": ("TaskList",),
    "ScrTrfActTaskList": ("TaskList",),
    "PlaySequenceDialogue": ("Dialogues",),
    "PropSetupTrigger": ("OnTriggerEnter",),
    "NpcSetupTrigger": ("OnTriggerEnter",),
    "PropSetupUITrigger": ("ButtonCallback",),
    "PropStateExecute": ("Execute",),
    "AddFinishMissionData_ConsumeItem": ("OnSubmitConfirm", "OnSubmitCancel"),
    "ConsumeMissionItemPerformance": ("OnSubmitConfirm", "OnSubmitCancel"),
    "ConsumeOrigamiItem": ("OnSubmitConfirm", "OnSubmitCancel"),
    "WaitGroupEvent": ("OnEvent",),
    "WaitPhotoGraphResult": ("OnSuccess",),
    "WaitMissionCustomValueChange": ("OnChange",),
    "WaitFloorCustomValueChange": ("OnChange",),
    "WaitFloorCustomValueChangeV2": ("OnChange",),
    "WaitFloorSavedValueChangeV2": ("OnChange",),
    "ShowEnvBuffDialog": ("OnCancel",),
    "HeliobusSNSQuickPost": ("OnPost",),
    "NpcToPlayerDistanceTrigger": ("FarTask",),
    "PlayFullScreenTransfer": ("Action",),
}
MUTUALLY_EXCLUSIVE_PAIR_KEYS: dict[str, tuple[str, str]] = {
    "PredicateTaskList": ("SuccessTaskList", "FailedTaskList"),
    "AddFinishMissionData_ConsumeItem": ("OnSubmitConfirm", "OnSubmitCancel"),
    "ConsumeMissionItemPerformance": ("OnSubmitConfirm", "OnSubmitCancel"),
    "ConsumeOrigamiItem": ("OnSubmitConfirm", "OnSubmitCancel"),
}
PERFORMANCE_NAME = re.compile(r"(?:Act|DS|Story)(\d{9})\.json")
PACKED_STORY_MISSION = re.compile(r"([12])0([345])[34](\d{3})")


def normalize_text(text: str) -> str:
    text = RUBY_PATTERN.sub(r"\2（\1）", text)
    text = TAG_PATTERN.sub("", text)
    text = re.sub(r"\{(?:F|M)#([^}]*)\}(?=\{[FM]#)", r"\1 ", text)
    text = re.sub(r"\{(?:F|M)#([^}]*)\}", r"\1", text)
    text = text.replace("{NICKNAME}", "开拓者").replace("\\n", "\n")
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text)).strip()


def search_tokens(text: str) -> str:
    """Emit character and bigram terms so Chinese short queries work with FTS5."""
    tokens: set[str] = set()
    for run in re.findall(r"[\u3400-\u9fff]+|[a-zA-Z0-9_]+", text.lower()):
        if re.fullmatch(r"[\u3400-\u9fff]+", run):
            tokens.update(run)
            tokens.update(run[index:index + 2] for index in range(len(run) - 1))
        else:
            tokens.add(run)
    return " ".join(sorted(tokens))


def xxhash64(data: bytes, seed: int = 0) -> int:
    """Standard unsigned 64-bit xxHash64 matching TextMap speaker hashes."""
    p1 = 11400714785074694791
    p2 = 14029467366897019727
    p3 = 1609587929392839161
    p4 = 9650029242287828579
    p5 = 2870177450012600261
    mask = 0xFFFFFFFFFFFFFFFF

    def rotl(x: int, r: int) -> int:
        return ((x << r) | (x >> (64 - r))) & mask

    def rd(acc: int, lane: int) -> int:
        return (rotl((acc + lane * p2) & mask, 31) * p1) & mask

    def merge(acc: int, val: int) -> int:
        return (((acc ^ rd(0, val)) * p1) + p4) & mask

    length = len(data)
    pos = 0
    if length >= 32:
        v1 = (seed + p1 + p2) & mask
        v2 = (seed + p2) & mask
        v3 = seed & mask
        v4 = (seed - p1) & mask
        while pos <= length - 32:
            v1 = rd(v1, int.from_bytes(data[pos:pos + 8], "little"))
            v2 = rd(v2, int.from_bytes(data[pos + 8:pos + 16], "little"))
            v3 = rd(v3, int.from_bytes(data[pos + 16:pos + 24], "little"))
            v4 = rd(v4, int.from_bytes(data[pos + 24:pos + 32], "little"))
            pos += 32
        h = (rotl(v1, 1) + rotl(v2, 7) + rotl(v3, 12) + rotl(v4, 18)) & mask
        h = merge(merge(merge(merge(h, v1), v2), v3), v4)
    else:
        h = (seed + p5) & mask
    h = (h + length) & mask
    while pos <= length - 8:
        h = (rotl(h ^ rd(0, int.from_bytes(data[pos:pos + 8], "little")), 27) * p1 + p4) & mask
        pos += 8
    if pos <= length - 4:
        h = (rotl(h ^ ((int.from_bytes(data[pos:pos + 4], "little") * p1) & mask), 23) * p2 + p3) & mask
        pos += 4
    while pos < length:
        h = (rotl(h ^ ((data[pos] * p5) & mask), 11) * p1) & mask
        pos += 1
    h = ((h ^ (h >> 33)) * p2) & mask
    h = ((h ^ (h >> 29)) * p3) & mask
    return h ^ (h >> 32)


class DatasetConnection(sqlite3.Connection):
    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


def open_db(path: Path | str, readonly: bool = True) -> sqlite3.Connection:
    target = Path(path).resolve()
    if readonly:
        conn = sqlite3.connect(target.as_uri() + "?mode=ro", uri=True, timeout=30, factory=DatasetConnection)
    else:
        conn = sqlite3.connect(target, timeout=30, factory=DatasetConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def read_records(path: Path) -> list[dict]:
    if not path.exists():
        return []
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    return list(value.values()) if isinstance(value, dict) else value


def create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE missions(id TEXT PRIMARY KEY,name TEXT NOT NULL,chapter TEXT NOT NULL,
            world TEXT NOT NULL,type TEXT NOT NULL,version TEXT NOT NULL DEFAULT '',
            version_source TEXT NOT NULL DEFAULT '',version_status TEXT NOT NULL DEFAULT 'unknown');
        CREATE TABLE lines(id TEXT PRIMARY KEY,mission_id TEXT NOT NULL,script TEXT NOT NULL,
            sequence INTEGER NOT NULL,position INTEGER NOT NULL,sentence_id TEXT NOT NULL,
            speaker TEXT NOT NULL,text TEXT NOT NULL,search_text TEXT NOT NULL,kind TEXT NOT NULL,
            branch TEXT NOT NULL,trigger TEXT NOT NULL,chunk_id INTEGER);
        CREATE TABLE chunks(id INTEGER PRIMARY KEY,stable_id TEXT UNIQUE NOT NULL,
            mission_id TEXT NOT NULL,script TEXT NOT NULL,sequence INTEGER NOT NULL,branch TEXT NOT NULL,
            text TEXT NOT NULL,input_text TEXT NOT NULL,content_hash TEXT NOT NULL,line_ids TEXT NOT NULL);
        CREATE TABLE chunk_lines(chunk_id INTEGER NOT NULL,line_id TEXT NOT NULL,
            PRIMARY KEY(chunk_id,line_id));
        CREATE TABLE edges(script TEXT NOT NULL,source TEXT NOT NULL,target TEXT NOT NULL,kind TEXT NOT NULL);
        CREATE TABLE recalls(id TEXT PRIMARY KEY,mission_id TEXT NOT NULL,name TEXT NOT NULL,
            performance_id TEXT NOT NULL,verified INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE info(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE VIRTUAL TABLE chunks_fts USING fts5(terms, tokenize='unicode61');
        CREATE INDEX line_mission ON lines(mission_id,script,sequence,position);
        CREATE INDEX line_sentence ON lines(sentence_id);
        CREATE INDEX line_chunk ON lines(chunk_id);
        CREATE INDEX chunk_mission ON chunks(mission_id);
        CREATE INDEX chunk_hash ON chunks(content_hash);
        CREATE INDEX chunk_line_reverse ON chunk_lines(line_id);
        CREATE INDEX edge_script ON edges(script);
    """)
    ensure_script_order_schema(conn)


class DatasetBuilder:
    def __init__(self, root: Path, conn: sqlite3.Connection, baseline: Path | None = None):
        self.root = root
        self.conn = conn
        self.texts: dict[str, str] = {}
        for name in ("TextMapCHS.json", "TextMapMainCHS.json"):
            path = root / "TextMap" / name
            if path.exists():
                self.texts.update(json.loads(path.read_text(encoding="utf-8-sig")))
        self.sentences: dict[str, dict] = {}
        self.sentence_speaker_hashes: dict[str, str] = {}
        self.text_joins: dict[str, str] = {}
        self.voice_sentences: dict[str, str | None] = {}
        self.voice_lines: set[tuple[str, str]] = set()
        self.used_sentences: set[str] = set()
        self.missions: dict[str, dict] = {}
        self.raw_main_missions: dict[str, dict] = {}
        self.unnamed_main_missions: set[str] = set()
        self.mission_chapters: dict[str, str] = {}
        self.main_mission_ids: set[str] = set()
        self.worlds_by_id: dict[str, str] = {}
        self.script_map_worlds: dict[str, set[str]] = defaultdict(set)
        self.mission_map_worlds: dict[str, set[str]] = defaultdict(set)
        self.perf_plane_ids: dict[str, set[str]] = defaultdict(set)
        self.perf_actor_hashes: dict[str, set[str]] = {}
        self.video_captions: dict[str, str] = {}
        self.message_items: dict[str, dict[int, dict]] = defaultdict(dict)
        self.message_starts: dict[str, list[int]] = {}
        self.message_contacts: dict[str, str] = {}
        self.caption_fallbacks = json.loads(VIDEO_CAPTIONS.read_text(encoding="utf-8"))
        self.verified_missions: dict[str, dict] = {}
        self.unresolved_sentences = 0
        self.chunk_count = 0
        self.line_count = 0
        self.referenced_performance: dict[str, set[str]] = {}
        self.performance_owners: dict[str, str] = {}
        self.mission_graph_owners: dict[str, set[str]] = defaultdict(set)
        self.ownership_conflicts: dict[str, list[str]] = {}
        self.contextual_script_owners: dict[str, str] = {}
        self.reviewed_scene_contexts: dict[str, dict] = {}
        self.performance_paths: dict[str, set[str]] = defaultdict(set)
        self.timeline_conflicts: dict[str, list[str]] = {}
        self.unverified_timeline_groups: dict[str, dict] = {}
        self.timeline_scripts: dict[str, str] = {}
        self.play_timeline_scripts: dict[str, str] = {}
        self.reviewed_clips: set[str] = set()
        self.timeline_recovery_tiers: dict[str, int] = defaultdict(int)
        self.world_audit_conflicts: list[dict] = []
        self.caption_stats: dict[str, int] = {
            "videos": 0,
            "lines": 0,
            "missing_caption_path": 0,
            "missing_caption_file": 0,
            "missing_caption_text": 0,
            "fallback_mismatch": 0,
            "qte_unrecognized": 0,
        }
        self.caption_issues: list[dict] = []
        self._seen_video_cues: set[tuple[str, int, str]] = set()
        self.mission_perf_sentences: dict[str, set[str]] = defaultdict(set)
        self.baseline_inputs: dict[tuple[str, str], str | None] = {}
        self.preserved_embedding_inputs = 0
        if baseline is not None:
            with open_db(baseline) as previous:
                if previous.execute("SELECT 1 FROM info WHERE key='embedding'").fetchone():
                    for row in previous.execute("SELECT mission_id,text,input_text FROM chunks"):
                        key = (row["mission_id"], row["text"])
                        if self.baseline_inputs.setdefault(key, row["input_text"]) != row["input_text"]:
                            self.baseline_inputs[key] = None

    def resolve(self, value: object) -> str:
        if isinstance(value, dict):
            value = value.get("Hash", "")
        return self.texts.get(str(value), "")

    def _resolve_text_joins(self, text: str) -> str:
        if "{TEXTJOIN#" not in text:
            return text
        return TEXTJOIN_PATTERN.sub(lambda match: self.text_joins.get(match[1], match[0]), text)

    def load_metadata(self) -> None:
        self.verified_missions = {entry["id"]: entry for entry in load_metadata()}
        chapters = {str(row["ID"]): row for row in read_records(self.root / "ExcelOutput/MissionChapterConfig.json")}
        worlds = {str(row["ID"]): self.resolve(row.get("WorldName")) for row in read_records(self.root / "ExcelOutput/WorldDataConfig.json")}
        self.worlds_by_id = worlds
        join_items = {
            str(row["TextJoinItemID"]): self.resolve(row.get("TextJoinText"))
            for row in read_records(self.root / "ExcelOutput/TextJoinItem.json")
            if row.get("TextJoinItemID") is not None
        }
        self.text_joins = {
            str(row["TextJoinID"]): value
            for row in read_records(self.root / "ExcelOutput/TextJoinConfig.json")
            if row.get("TextJoinID") is not None
            and (value := join_items.get(str(row.get("DefaultItem", "")), ""))
        }
        for row in read_records(self.root / "ExcelOutput/MainMission.json"):
            mission_id = str(row["MainMissionID"])
            self.main_mission_ids.add(mission_id)
            if row.get("ChapterID") is not None:
                self.mission_chapters[mission_id] = str(row["ChapterID"])
            if not row.get("Name"):
                self.unnamed_main_missions.add(mission_id)
            chapter = chapters.get(str(row.get("ChapterID")), {})
            details = {
                "name": self.resolve(row.get("Name")),
                "chapter": self.resolve(chapter.get("ChapterName")),
                "world": worlds.get(str(row.get("WorldID")), "") or self.resolve(chapter.get("StageName")),
                "type": TYPE_NAMES.get(row.get("Type", ""), row.get("Type", "其他任务")),
            }
            for key in ("name", "chapter", "world"):
                details[key] = TAG_PATTERN.sub("", details[key])
            if mission_id in {"2021801", "2021802", "2021803"}:  # 《假面双人舞》
                details["world"] = "匹诺康尼"
            elif mission_id == "4340193":  # 《终将再起的涟漪》实为翁法罗斯哀丽秘榭支线
                details["world"] = "翁法罗斯"
            self.raw_main_missions[mission_id] = details
        for row in read_records(self.root / "ExcelOutput/VideoConfig.json"):
            vid = _extract_int(row.get("VideoID"))
            cap = str(row.get("CaptionPath") or "").strip().replace("\\", "/")
            if vid is not None and cap:
                self.video_captions[str(vid)] = cap
        for row in read_records(self.root / "ExcelOutput/MessageContactsConfig.json"):
            cid = _extract_int(row.get("ID"))
            if cid is not None:
                self.message_contacts[str(cid)] = normalize_text(self._resolve_text_joins(self.resolve(row.get("Name"))))
        for row in read_records(self.root / "ExcelOutput/MessageSectionConfig.json"):
            sid = _extract_int(row.get("ID"))
            starts = [x for x in (_extract_int(v) for v in (row.get("StartMessageItemIDList") or ())) if x is not None]
            if sid is not None and starts:
                self.message_starts[str(sid)] = starts
        for row in read_records(self.root / "ExcelOutput/MessageItemConfig.json"):
            sec = _extract_int(row.get("SectionID"))
            mid_item = _extract_int(row.get("ID"))
            if sec is not None and mid_item is not None:
                self.message_items[str(sec)][mid_item] = row
        for flag_name in ("PerformanceSkipFlagC.json", "PerformanceSkipFlagD.json", "PerformanceSkipFlagE.json"):
            for row in read_records(self.root / "ExcelOutput" / flag_name):
                pid = str(row.get("PerformanceID", ""))
                actors = row.get("ActorList") or []
                if pid and actors:
                    hashes = {str(xxhash64(str(actor).encode("utf-8"))) for actor in actors if actor}
                    if hashes:
                        self.perf_actor_hashes[pid] = hashes
        sentence_records = read_records(self.root / "ExcelOutput/TalkSentenceConfig.json")
        self.voice_sentences = voice_sentence_map(sentence_records)
        for row in sentence_records:
            sentence_id = row.get("TalkSentenceID")
            raw_text = self.resolve(row.get("TalkSentenceText"))
            if sentence_id is None or not raw_text:
                self.unresolved_sentences += 1
                continue
            speaker_val = row.get("TextmapTalkSentenceName")
            speaker_hash = str(speaker_val.get("Hash", "")) if isinstance(speaker_val, dict) else str(speaker_val or "")
            speaker_raw = self._resolve_text_joins(self.resolve(speaker_val))
            speaker_clean = normalize_text(speaker_raw)
            if speaker_hash and speaker_clean:
                self.sentence_speaker_hashes[str(sentence_id)] = speaker_hash
            self.sentences[str(sentence_id)] = {
                "speaker": speaker_clean,
                "text": self._resolve_text_joins(raw_text),
            }
        self.load_script_owners()
        self.materialize_main_missions()

    def load_script_owners(self) -> None:
        special_owners: dict[str, set[str]] = defaultdict(set)
        special_path = self.root / "Config/SpecialMissionIDPair.json"
        if special_path.exists():
            for row in json.loads(special_path.read_text(encoding="utf-8-sig")).get("PairList", []):
                for sid in row["SubMissionIDList"]:
                    special_owners[str(sid)].add(str(row["MainMissionID"]))

        direct_graph_owners: dict[str, set[str]] = defaultdict(set)
        sub_mission_owners: dict[str, set[str]] = defaultdict(set)
        for path in sorted(self.root.glob("Config/Level/Mission/*/MissionInfo_*.json")):
            if not (match := MISSION_INFO_PATTERN.fullmatch(path.relative_to(self.root).as_posix())):
                continue
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            for row in data.get("SubMissionList", []):
                mid = str(row.get("MainMissionID") or match[1])
                sid = str(row["ID"])
                sub_mission_owners[sid].add(mid)
                if graph_path := row.get("MissionJsonPath"):
                    direct_graph_owners[graph_path.replace("\\", "/")].add(mid)

        trigger_owners: dict[tuple[str, str], set[str]] = defaultdict(set)
        for path in sorted(self.root.glob(MISSION_TRIGGER_PATTERN)):
            script = path.relative_to(self.root).as_posix()
            sid = path.stem.removeprefix("Mission_")
            owners = special_owners.get(sid) or direct_graph_owners.get(script) or {path.parent.name}
            self.mission_graph_owners[script].update(owners)
            if len(owners) > 1:
                self.ownership_conflicts[script] = sorted(owners)
            graph = json.loads(path.read_text(encoding="utf-8-sig"))
            for sequence in graph.get("OnStartSequece", []):
                for container in sequence.get("TaskList", []):
                    for task in self.expand_actionable_tasks(container):
                        if str(task.get("$type", "")).rsplit(".", 1)[-1] == "TriggerPerformance" and task.get("PerformanceID"):
                            key = (str(task.get("PerformanceType", "")), str(task["PerformanceID"]))
                            trigger_owners[key].update(owners)
        for row in read_records(self.root / "ExcelOutput/PerformanceSubMissionLink.json"):
            sid = str(row["SubMissionID"])
            key = (str(row["PerformanceType"]), str(row["PerformanceID"]))
            trigger_owners[key].update(special_owners.get(sid) or sub_mission_owners.get(sid, ()))

        direct_owners: dict[str, set[str]] = defaultdict(set)
        paths_by_performance: dict[tuple[str, str], set[str]] = defaultdict(set)
        for performance_type in (*sorted(VALID_PERF_TYPES), "PlayVideo"):
            name = "PerformanceVideo.json" if performance_type == "PlayVideo" else f"Performance{performance_type}.json"
            for row in read_records(self.root / "ExcelOutput" / name):
                pid = str(row.get("PerformanceID", ""))
                path = str(row.get("PerformancePath", "")).replace("\\", "/")
                plane_id = str(row.get("PlaneID", ""))
                if path and plane_id and plane_id != "0":
                    self.perf_plane_ids[path].add(plane_id)
                if len(pid) == 9 and pid.isdigit() and "/Mission/" in path:
                    if performance_type != "PlayVideo":
                        self.performance_paths[path].add(pid)
                    paths_by_performance[performance_type, pid].add(path)
                    direct_owners[path].update(trigger_owners.get((performance_type, pid), ()))
        for script, owners in self.level_group_script_owners(paths_by_performance).items():
            if not direct_owners[script]:
                if len(owners) == 1:
                    self.contextual_script_owners[script] = next(iter(owners))
                elif len(owners) > 1:
                    direct_owners[script].update(owners)
        # Early cinematic scripts can delegate some lines and choices to a matching Act.
        # Require the same asset directory, full performance ID and a shared dialogue reference.
        for script, owners in list(direct_owners.items()):
            if len(owners) != 1 or not script.startswith("Story/"):
                continue
            directory = script.split("/Mission/", 1)[1].split("/", 1)[0]
            if directory in owners or (pid := performance_script_id(script)) not in self.performance_paths[script]:
                continue
            act = f"Config/Level/Mission/{directory}/Act/Act{pid}.json"
            if (self.root / script).is_file() and (self.root / act).is_file():
                pattern = r'TalkSentence_(\d+)|"TalkSentenceID"\s*:\s*(\d+)'
                story_refs = set(re.findall(pattern, (self.root / script).read_text(encoding="utf-8-sig")))
                act_refs = set(re.findall(pattern, (self.root / act).read_text(encoding="utf-8-sig")))
                if {a or b for a, b in story_refs} & {a or b for a, b in act_refs}:
                    direct_owners[act].update(owners)
        self.performance_owners = {path: next(iter(owners)) for path, owners in direct_owners.items() if len(owners) == 1}
        self.ownership_conflicts.update({path: sorted(owners) for path, owners in direct_owners.items() if len(owners) > 1})
        for path, owners in direct_owners.items():
            if len(owners) > 1 and path.split("/Mission/", 1)[1].split("/", 1)[0] not in owners:
                entries = [self.verified_missions.get(mid) for mid in sorted(owners)]
                if all(entry and entry["name"] and entry["id"] in self.raw_main_missions for entry in entries):
                    identity = {tuple(normalize_name(entry[field]) for field in ("name", "chapter", "world", "type", "version"))
                                for entry in entries}
                    if len(identity) == 1:
                        # Multiple internal stages of the same named release share one archive entry.
                        self.contextual_script_owners[path] = min(owners, key=int)
        self.load_script_map_worlds(paths_by_performance)

    def load_script_map_worlds(self, paths_by_performance: dict[tuple[str, str], set[str]]) -> None:
        """Map performance scripts to world names via MazePlane, Performance PlaneIDs and level triggers."""
        planes = {
            str(row["PlaneID"]): self.worlds_by_id.get(str(row.get("WorldID", "")), "")
            for row in read_records(self.root / "ExcelOutput/MazePlane.json")
            if row.get("PlaneID") is not None
        }
        if not planes:
            return
        for script, plane_ids in self.perf_plane_ids.items():
            for plane_id in plane_ids:
                if world := planes.get(plane_id, ""):
                    self.script_map_worlds[script].add(world)
        root = self.root.resolve()
        if paths_by_performance:
            for sub in ("NPCDialogue", "PropDialogue", "GroupGraph"):
                base = root / "Config/Level" / sub
                if not base.is_dir():
                    continue
                for path in sorted(base.rglob("*.json")):
                    if path.name.endswith((".layout.json", ".partial.json")):
                        continue
                    raw = path.read_text(encoding="utf-8-sig")
                    if "TriggerPerformance" not in raw:
                        continue
                    rel = path.relative_to(root).as_posix()
                    match = re.search(r"/(?:P(\d+)|F(\d{5})\d{3})/", rel)
                    if not match:
                        continue
                    world = planes.get(match[1] or match[2], "")
                    if not world:
                        continue
                    data = json.loads(raw)

                    def walk(node: object) -> None:
                        if isinstance(node, dict):
                            if str(node.get("$type", "")).rsplit(".", 1)[-1] == "TriggerPerformance":
                                key = (str(node.get("PerformanceType", "")), str(node.get("PerformanceID", "")))
                                for script in paths_by_performance.get(key, ()):
                                    self.script_map_worlds[script].add(world)
                            for value in node.values():
                                walk(value)
                        elif isinstance(node, list):
                            for item in node:
                                walk(item)

                    walk(data)

        for script, script_worlds in self.script_map_worlds.items():
            owner = VERIFIED_SCRIPT_OWNERS.get(script) or self.performance_owners.get(script)
            if not owner and (ctx_target := self.contextual_script_owners.get(script)):
                cur = script.split("/Mission/", 1)[1].split("/", 1)[0] if "/Mission/" in script else ""
                ctx_ver = (self.verified_missions.get(ctx_target) or {}).get("version", "")
                cur_ver = (self.verified_missions.get(cur) or {}).get("version", "")
                if ctx_ver and cur_ver and version_sort_key(ctx_ver) > version_sort_key(cur_ver):
                    owner = ctx_target
            if not owner and "/Mission/" in script:
                owner = script.split("/Mission/", 1)[1].split("/", 1)[0]
            if owner:
                self.mission_map_worlds[owner].update(script_worlds)

    def level_group_script_owners(self, paths_by_performance: dict[tuple[str, str], set[str]]) -> dict[str, set[str]]:
        """Trace typed performance calls through an actual NPC/prop in a level group."""
        if not paths_by_performance:
            return {}
        graph_groups: dict[str, set[str]] = defaultdict(set)
        root = self.root.resolve()
        for path in (root / "Config/LevelOutput").glob("*/Groups_*/LevelGroup_*.json"):
            if not LEVEL_GROUP_PATTERN.fullmatch(path.relative_to(root).as_posix()):
                continue
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            owner = str(data.get("OwnerMainMissionID") or "")
            if owner not in self.raw_main_missions or data.get("Category") != "Mission":
                owner = ""
            for group_key in ("NPCList", "PropList"):
                for entity in data.get(group_key, ()):
                    dialogue = entity.get("Dialog") or {}
                    for entry in (dialogue, *(dialogue.get("PackList") or ())):
                        if graph := entry.get("LevelGraph"):
                            graph_groups[graph.replace("\\", "/")].add(owner)

        script_owners: dict[str, set[str]] = defaultdict(set)
        for graph, owners in graph_groups.items():
            path = (root / graph).resolve()
            if not path.is_relative_to(root / "Config/Level") or not path.is_file():
                continue
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            for sequence in data.get("OnStartSequece", ()):
                for container in sequence.get("TaskList", ()):
                    for task in self.expand_actionable_tasks(container):
                        if str(task.get("$type", "")).rsplit(".", 1)[-1] != "TriggerPerformance":
                            continue
                        key = (str(task.get("PerformanceType", "")), str(task.get("PerformanceID", "")))
                        paths = paths_by_performance.get(key, ())
                        for script in paths:
                            script_owners[script].update(owners if len(paths) == 1 else {""})
        return {path: owners for path, owners in script_owners.items() if "" not in owners}

    def materialize_main_missions(self) -> None:
        for mission_id, details in self.raw_main_missions.items():
            self.add_mission(mission_id, details)

    def add_mission(self, mission_id: str, details: dict | None = None) -> None:
        if mission_id in self.missions:
            return
        item = {"id": mission_id, "name": "", "chapter": "", "world": "", "type": "其他任务"}
        if details:
            item.update(details)
        entry = self.verified_missions.get(mission_id)
        map_world = ""
        is_unnamed_main = details is not None and mission_id in self.unnamed_main_missions
        worlds = self.mission_map_worlds.get(mission_id)
        if (
            ((details is None and mission_id not in self.main_mission_ids) or is_unnamed_main)
            and (not entry or entry.get("method") not in {"bwiki-task-infobox", "bwiki-chapter-release", "versioned-gameplay-recording"})
        ):
            if worlds and len(worlds) == 1:
                map_world = next(iter(worlds))
                item["world"] = map_world
        elif details is not None and not is_unnamed_main and worlds and len(worlds) == 1:
            candidate_world = next(iter(worlds))
            if item["world"] and candidate_world != item["world"]:
                self.world_audit_conflicts.append({
                    "mission_id": mission_id,
                    "name": item["name"],
                    "mission_world": item["world"],
                    "map_world": candidate_world,
                    "type": item["type"],
                })
        fields = ("name", "chapter", "world", "type")
        if entry and all(not item[key] or normalize_name(item[key]) == normalize_name(entry.get(key, "")) for key in fields):
            for key in fields:
                item[key] = item[key] or entry.get(key, "")
        elif entry and map_world:
            if all(not item[key] or normalize_name(item[key]) == normalize_name(entry.get(key, "")) for key in ("name", "chapter", "type")):
                item["chapter"] = item["chapter"] or entry.get("chapter", "")
                item["type"] = entry.get("type", "") or item["type"]
                entry_name = entry.get("name", "")
                entry_world = entry.get("world", "")
                if entry_name and entry_world and entry_name.startswith(f"{entry_world} · "):
                    item["name"] = f"{map_world} · {entry_name.removeprefix(f'{entry_world} · ')}"
        item["name"] = item["name"] or f"任务 {mission_id}"
        self.missions[mission_id] = item
        self.conn.execute("INSERT INTO missions(id,name,chapter,world,type) VALUES(:id,:name,:chapter,:world,:type)", item)

    def make_caption_line(self, text: str, mission_id: str, script: str, sequence: int,
                          position: int | float, branch: str, *, video_id: str, cue_idx: int) -> dict | None:
        clean_raw = self._resolve_text_joins(text)
        search = normalize_text(clean_raw)
        if not search:
            return None
        if isinstance(position, float) and position.is_integer():
            position = int(position)
        sentence_id = f"caption:{video_id}:{cue_idx}"
        kind = "caption"
        stable_source = f"{script}:{sequence}:{position}:{sentence_id}:{kind}"
        return {
            "id": hashlib.sha256(stable_source.encode()).hexdigest()[:32],
            "mission_id": mission_id, "script": script, "sequence": sequence,
            "position": position, "sentence_id": sentence_id,
            "speaker": "", "text": clean_raw,
            "search_text": search, "kind": kind,
            "branch": branch, "trigger": "",
        }

    def make_message_line(self, text: str, speaker: str, mission_id: str, script: str, sequence: int,
                          position: int | float, branch: str, *, sentence_id: str, kind: str,
                          trigger: str = "") -> dict | None:
        clean_raw = self._resolve_text_joins(text)
        search = normalize_text(clean_raw)
        if not search:
            return None
        if isinstance(position, float) and position.is_integer():
            position = int(position)
        stable_source = f"{script}:{sequence}:{position}:{sentence_id}:{kind}"
        return {
            "id": hashlib.sha256(stable_source.encode()).hexdigest()[:32],
            "mission_id": mission_id, "script": script, "sequence": sequence,
            "position": position, "sentence_id": sentence_id,
            "speaker": speaker, "text": clean_raw,
            "search_text": search, "kind": kind,
            "branch": branch, "trigger": trigger,
        }

    def emit_message_section(self, section_id: str, mission_id: str, script: str, *,
                             base_sequence: int, entry_source: str | None = None,
                             exit_target: str | None = None) -> int:
        items = self.message_items.get(str(section_id))
        if not items:
            return 0
        starts = [item_id for item_id in self.message_starts.get(str(section_id), []) if item_id in items]
        if not starts:
            starts = [min(items)]
        # Walk BFS from starts so message branches are emitted in conversational order.
        ordered: list[int] = []
        seen: set[int] = set()
        queue = list(starts)
        while queue:
            cur = queue.pop(0)
            if cur in seen or cur not in items:
                continue
            seen.add(cur)
            ordered.append(cur)
            for nxt in items[cur].get("NextItemIDList") or ():
                if isinstance(nxt, int) and nxt in items and nxt not in seen:
                    queue.append(nxt)
        for item_id in sorted(items):
            if item_id not in seen:
                ordered.append(item_id)
        if not ordered:
            return 0
        if entry_source:
            self.conn.execute("INSERT INTO edges VALUES(?,?,?,?)", (script, entry_source, f"msg:{ordered[0]}", "continuation"))
        emitted = 0
        for offset, item_id in enumerate(ordered):
            row = items[item_id]
            branch = f"msg:{item_id}"
            seq = base_sequence + offset
            sender = str(row.get("Sender") or "")
            if sender == "Player":
                speaker = "开拓者"
            else:
                cid = _extract_int(row.get("ContactsID"))
                speaker = self.message_contacts.get(str(cid), "") if cid is not None else ""
                if not speaker:
                    speaker = "联系人"
            raw_text = self.resolve(row.get("MainText"))
            if not raw_text and str(row.get("ItemType") or "") == "Image":
                raw_text = "〔图片消息〕"
            msg_lines: list[dict] = []
            if line := self.make_message_line(
                raw_text, speaker, mission_id, script, seq, 0, branch,
                sentence_id=f"msg:{item_id}", kind="message",
            ):
                msg_lines.append(line)
                emitted += 1
            targets = [nxt for nxt in (row.get("NextItemIDList") or ()) if isinstance(nxt, int) and nxt in items]
            if len(targets) == 1:
                self.conn.execute("INSERT INTO edges VALUES(?,?,?,?)", (script, branch, f"msg:{targets[0]}", "continuation"))
            elif len(targets) > 1:
                for opt_idx, target_id in enumerate(targets):
                    target_row = items[target_id]
                    opt_text = self.resolve(target_row.get("OptionText")) or self.resolve(target_row.get("MainText"))
                    if opt_line := self.make_message_line(
                        opt_text, "开拓者", mission_id, script, seq, 100 + opt_idx, branch,
                        sentence_id=f"msg_opt:{target_id}", kind="message_option", trigger=f"msg:{target_id}",
                    ):
                        msg_lines.append(opt_line)
                        self.conn.execute("INSERT INTO edges VALUES(?,?,?,?)", (script, branch, f"msg:{target_id}", "option"))
                        emitted += 1
            elif exit_target:
                self.conn.execute("INSERT INTO edges VALUES(?,?,?,?)", (script, branch, exit_target, "continuation"))
            self.save_lines(msg_lines)
        return emitted

    def make_line(self, sentence_id: object, mission_id: str, script: str, sequence: int,
                  position: int | float, branch: str, kind: str, trigger: str = "") -> dict | None:
        sentence_id = str(sentence_id)
        sentence = self.sentences.get(sentence_id)
        if not sentence:
            return None
        if isinstance(position, float) and position.is_integer():
            position = int(position)
        if kind == "voice":
            self.voice_lines.add((mission_id, sentence_id))
        else:
            self.used_sentences.add(sentence_id)
        speaker = sentence["speaker"]
        if kind == "option" and not speaker:
            speaker = "开拓者"
        stable_source = f"{script}:{sequence}:{position}:{sentence_id}:{kind}"
        return {
            "id": hashlib.sha256(stable_source.encode()).hexdigest()[:32],
            "mission_id": mission_id, "script": script, "sequence": sequence,
            "position": position, "sentence_id": sentence_id,
            "speaker": speaker, "text": sentence["text"],
            "search_text": normalize_text(sentence["text"]), "kind": kind,
            "branch": branch, "trigger": trigger,
        }

    def save_chunk(self, lines: list[dict]) -> None:
        if not lines:
            return
        first = lines[0]
        text = "\n".join(
            f"{row['speaker']}：{row['search_text']}" if row["speaker"] else row["search_text"]
            for row in lines
        )
        context = self.mission_search_context(first["mission_id"])
        search_input = f"{context}\n{text}".strip()
        input_text = search_input
        previous_input = self.baseline_inputs.get((first["mission_id"], text))
        if previous_input and previous_input != search_input:
            previous_context, _, previous_body = previous_input.partition("\n")
            if previous_input == text:
                previous_context, previous_body = "", text
            known_context = iter(normalize_text(part) for part in context.split(" · "))
            placeholder = f"任务 {first['mission_id']}"
            previous_parts = [normalize_text(part) for part in previous_context.split(" · ") if part and part != placeholder]
            if previous_body == text and all(any(part == known for known in known_context) for part in previous_parts):
                # Keep the exact previous embedding input if only presentation or missing metadata changed.
                input_text = previous_input
                self.preserved_embedding_inputs += 1
        line_ids = [row["id"] for row in lines]
        stable_id = hashlib.sha256("|".join(line_ids).encode()).hexdigest()
        row = self.conn.execute("""INSERT INTO chunks(stable_id,mission_id,script,sequence,branch,text,
            input_text,content_hash,line_ids) VALUES(?,?,?,?,?,?,?,?,?)""", (
                stable_id, first["mission_id"], first["script"], first["sequence"], first["branch"],
                text, input_text, hashlib.sha256(input_text.encode()).hexdigest(), json.dumps(line_ids),
            ))
        chunk_id = row.lastrowid
        self.conn.executemany("INSERT INTO chunk_lines VALUES(?,?)", [(chunk_id, item) for item in line_ids])
        self.conn.executemany("""INSERT INTO lines(id,mission_id,script,sequence,position,sentence_id,speaker,
            text,search_text,kind,branch,trigger,chunk_id) VALUES(:id,:mission_id,:script,:sequence,:position,
            :sentence_id,:speaker,:text,:search_text,:kind,:branch,:trigger,:chunk_id)""",
            [dict(item, chunk_id=chunk_id) for item in lines])
        self.conn.execute("INSERT INTO chunks_fts(rowid,terms) VALUES(?,?)", (chunk_id, search_tokens(search_input)))
        self.chunk_count += 1
        self.line_count += len(lines)

    def mission_search_context(self, mission_id: str) -> str:
        mission = self.missions[mission_id]
        return " · ".join(value for value in (mission["world"], mission["chapter"], mission["name"]) if value)

    def load_reviewed_scene_contexts(self, indexed_scripts: set[str]) -> dict[str, str]:
        document = json.loads(SCENE_CONTEXTS.read_text(encoding="utf-8"))
        if document.get("schema_version") != 1:
            raise ValueError("Unsupported scene context metadata schema")
        targets = {}
        seen_ids = set()
        seen_scripts = set()
        for scene in document["scenes"]:
            mid = scene["id"]
            if (not re.fullmatch(r"scene-[a-z0-9-]+", mid) or mid in seen_ids or mid in self.missions
                    or not re.fullmatch(r"\d+\.\d+", scene["version"])
                    or not scene["name"] or not scene["world"] or not scene["evidence"]
                    or not scene["sources"] or any(not url.startswith("https://") for url in scene["sources"])):
                raise ValueError(f"Invalid scene context metadata: {mid}")
            seen_ids.add(mid)
            matching = []
            for script, expected_hash in scene["scripts"].items():
                path = (self.root / script).resolve()
                if (script in seen_scripts or not path.is_relative_to(self.root.resolve())
                        or not re.fullmatch(r"[a-f0-9]{64}", expected_hash)):
                    raise ValueError(f"Invalid scene script metadata: {script}")
                seen_scripts.add(script)
                if script in indexed_scripts and path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == expected_hash:
                    matching.append(script)
            if not matching:
                continue
            target = scene.get("target_mission", mid)
            if target != mid:
                recorded = self.conn.execute(
                    "SELECT name,world,version,version_status FROM missions WHERE id=?", (target,)
                ).fetchone()
                if not recorded or tuple(recorded) != (scene["name"], scene["world"], scene["version"], "verified"):
                    continue
            else:
                self.add_mission(mid, {"name": scene["name"], "world": scene["world"], "type": "场景探索"})
                self.conn.execute(
                    "UPDATE missions SET version=?,version_source=?,version_status='verified' WHERE id=?",
                    (scene["version"], scene["sources"][0], mid),
                )
            targets.update(dict.fromkeys(matching, target))
            self.reviewed_scene_contexts[mid] = {**scene, "scripts": matching}
        return targets

    def apply_contextual_script_owners(self) -> None:
        """Correct versioned context without changing anchors, branches or recovered lines."""
        chunks = self.conn.execute("SELECT id,mission_id,script,text FROM chunks ORDER BY id").fetchall()
        reviewed = self.load_reviewed_scene_contexts({row[2].split("::timeline-", 1)[0] for row in chunks})
        versions = dict(self.conn.execute("SELECT id,version FROM missions WHERE version_status='verified'"))
        applied = {}
        for chunk_id, current, script, text in chunks:
            base_script = script.split("::timeline-", 1)[0]
            target = reviewed.get(base_script)
            if not target:
                target = self.contextual_script_owners.get(base_script)
                if not target or not versions.get(current) or not versions.get(target):
                    continue
                # The location can predate new dialogue.
                if version_sort_key(versions[target]) <= version_sort_key(versions[current]):
                    continue
                if base_script in VERIFIED_SCRIPT_OWNERS:
                    continue
            input_text = f"{self.mission_search_context(target)}\n{text}".strip()
            self.conn.execute(
                "UPDATE chunks SET mission_id=?,input_text=?,content_hash=? WHERE id=?",
                (target, input_text, hashlib.sha256(input_text.encode()).hexdigest(), chunk_id),
            )
            self.conn.execute("UPDATE lines SET mission_id=? WHERE chunk_id=?", (target, chunk_id))
            self.conn.execute("UPDATE chunks_fts SET terms=? WHERE rowid=?", (search_tokens(input_text), chunk_id))
            applied[base_script] = target
        self.contextual_script_owners = applied

    def save_lines(self, lines: list[dict]) -> None:
        buffer: list[dict] = []
        size = 0
        for line in lines:
            if buffer and (
                buffer[-1]["branch"] != line["branch"]
                or (buffer[-1]["kind"] == "caption") != (line["kind"] == "caption")
            ):
                self.save_chunk(buffer)
                buffer, size = [], 0
            # Alternatives are indexed independently, never concatenated as a conversation.
            if "option" in line["kind"]:
                self.save_chunk(buffer)
                buffer, size = [], 0
                self.save_chunk([line])
                continue
            length = len(line["search_text"]) + len(line["speaker"]) + 2
            if buffer and size + length > 700:
                self.save_chunk(buffer)
                buffer, size = [], 0
            buffer.append(line)
            size += length
        self.save_chunk(buffer)

    @staticmethod
    def nested_triggers(value: object) -> set[str]:
        found: set[str] = set()
        if isinstance(value, dict):
            if str(value.get("$type", "")).endswith("TriggerCustomString"):
                cs = value.get("CustomString")
                text = cs.get("Value") if isinstance(cs, dict) else None
                if text:
                    found.add(str(text))
            for child in value.values():
                found.update(DatasetBuilder.nested_triggers(child))
        elif isinstance(value, list):
            for child in value:
                found.update(DatasetBuilder.nested_triggers(child))
        return found

    @staticmethod
    def inline_transitions(sequences: list[dict]) -> tuple[dict[tuple[int, int], int], set[int]]:
        """Inline a caption when one sequence calls it and waits for its completion."""
        captions = defaultdict(list)
        callers = defaultdict(list)
        for sequence_index, sequence in enumerate(sequences):
            tasks = sequence.get("TaskList", [])
            names = [str(task.get("$type", "")).rsplit(".", 1)[-1] for task in tasks]
            signals = [value.get("Value") if isinstance(value, dict) else None
                       for value in (task.get("CustomString") for task in tasks)]
            if names == ["WaitCustomString", "PerformanceTransition", "TriggerCustomString"]:
                caption = tasks[1]
                if caption.get("TextEnabled", True) and caption.get("TalkSentenceID") and signals[0] and signals[2]:
                    captions[signals[0], signals[2]].append((sequence_index, caption["TalkSentenceID"]))
            for index, (name, following) in enumerate(zip(names, names[1:])):
                if name == "TriggerCustomString" and following == "WaitCustomString":
                    callers[signals[index], signals[index + 1]].append((sequence_index, index))
        placements = {}
        inlined = set()
        for key, entries in captions.items():
            if len(entries) == 1 and len(callers[key]) == 1:
                sequence_index, sid = entries[0]
                placements[callers[key][0]] = sid
                inlined.add(sequence_index)
        return placements, inlined

    def _task_has_valid_lines(self, task: dict) -> bool:
        _, extracted = self._extract_task_items(task)
        return any(sid and str(sid) in self.sentences for sid, _, _ in extracted)

    @staticmethod
    def expand_actionable_tasks(task: dict) -> list[dict]:
        """Flatten container control-flow tasks into ordered actionable tasks."""
        result: list[dict] = []

        def visit(node: object) -> None:
            if isinstance(node, list):
                for item in node:
                    visit(item)
                return
            if not isinstance(node, dict):
                return
            task_type = str(node.get("$type", ""))
            short_type = task_type.rsplit(".", 1)[-1]
            if (short_type in DIALOGUE_TASK_TYPES
                    or task_type.endswith(("PlayTimeline", "PlayVideo"))
                    or bool(node.get("PerformanceID") or node.get("StoryPerformanceID"))):
                result.append(node)
            if short_type == "SwitchCase":
                for case in node.get("TaskList", []):
                    if isinstance(case, dict):
                        visit(case.get("SuccessTaskList", []))
                visit(node.get("DefaultTask", []))
                return
            if child_keys := CONTAINER_TASK_KEYS.get(short_type):
                for key in child_keys:
                    visit(node.get(key))

        visit(task)
        return result

    def expand_task_branches(
        self, task: dict
    ) -> tuple[list[tuple[tuple[tuple[str, int], ...], dict]], list[tuple[tuple[tuple[str, int], ...], str]]]:
        """Expand containers while tagging mutually exclusive condition/random branches."""
        AltPath = tuple[tuple[str, int], ...]

        def visit(node: object) -> tuple[list[tuple[AltPath, dict]], list[tuple[AltPath, str]]]:
            tasks_out: list[tuple[AltPath, dict]] = []
            triggers_out: list[tuple[AltPath, str]] = []
            if isinstance(node, list):
                for item in node:
                    sub_t, sub_g = visit(item)
                    tasks_out.extend(sub_t)
                    triggers_out.extend(sub_g)
                return tasks_out, triggers_out
            if not isinstance(node, dict):
                return tasks_out, triggers_out

            task_type = str(node.get("$type", ""))
            short_type = task_type.rsplit(".", 1)[-1]
            if (short_type in DIALOGUE_TASK_TYPES
                    or task_type.endswith(("PlayTimeline", "PlayVideo"))
                    or bool(node.get("PerformanceID") or node.get("StoryPerformanceID"))):
                tasks_out.append(((), node))
            if task_type.endswith("TriggerCustomString"):
                cs = node.get("CustomString")
                text = cs.get("Value") if isinstance(cs, dict) else None
                if text:
                    triggers_out.append(((), str(text)))

            handled_keys: set[str] = set()
            if short_type in MUTUALLY_EXCLUSIVE_PAIR_KEYS:
                pair_keys = MUTUALLY_EXCLUSIVE_PAIR_KEYS[short_type]
                handled_keys.update(pair_keys)
                branches = [visit(node.get(key)) for key in pair_keys]
                valid_branches = [any(self._task_has_valid_lines(t) for _, t in b_tasks) for b_tasks, _ in branches]
                if sum(valid_branches) >= 2:
                    idx = 0
                    for is_valid, (b_tasks, b_trigs) in zip(valid_branches, branches):
                        if is_valid:
                            idx += 1
                            prefix = (("cond", idx),)
                            tasks_out.extend((prefix + p, t) for p, t in b_tasks)
                            triggers_out.extend((prefix + p, g) for p, g in b_trigs)
                        else:
                            tasks_out.extend(b_tasks)
                            triggers_out.extend(b_trigs)
                else:
                    for b_tasks, b_trigs in branches:
                        tasks_out.extend(b_tasks)
                        triggers_out.extend(b_trigs)
            elif short_type == "SwitchCase":
                handled_keys.update(("TaskList", "DefaultTask"))
                raw_branches: list[tuple[list[tuple[AltPath, dict]], list[tuple[AltPath, str]]]] = []
                extra_case_trigs: list[tuple[AltPath, str]] = []
                for case in node.get("TaskList", []):
                    if isinstance(case, dict):
                        raw_branches.append(visit(case.get("SuccessTaskList", [])))
                        for ck, cv in case.items():
                            if ck != "SuccessTaskList":
                                extra_case_trigs.extend(((), g) for g in sorted(self.nested_triggers(cv)))
                    else:
                        raw_branches.append(visit(case))
                default_task = node.get("DefaultTask", [])
                if default_task:
                    raw_branches.append(visit(default_task))
                valid_branches = [any(self._task_has_valid_lines(t) for _, t in b_tasks) for b_tasks, _ in raw_branches]
                if sum(valid_branches) >= 2:
                    idx = 0
                    for is_valid, (b_tasks, b_trigs) in zip(valid_branches, raw_branches):
                        if is_valid:
                            idx += 1
                            prefix = (("cond", idx),)
                            tasks_out.extend((prefix + p, t) for p, t in b_tasks)
                            triggers_out.extend((prefix + p, g) for p, g in b_trigs)
                        else:
                            tasks_out.extend(b_tasks)
                            triggers_out.extend(b_trigs)
                else:
                    for b_tasks, b_trigs in raw_branches:
                        tasks_out.extend(b_tasks)
                        triggers_out.extend(b_trigs)
                triggers_out.extend(extra_case_trigs)
            elif short_type == "RandomConfig":
                handled_keys.add("TaskList")
                raw_branches = [visit(item) for item in node.get("TaskList", [])]
                valid_branches = [any(self._task_has_valid_lines(t) for _, t in b_tasks) for b_tasks, _ in raw_branches]
                if sum(valid_branches) >= 2:
                    idx = 0
                    for is_valid, (b_tasks, b_trigs) in zip(valid_branches, raw_branches):
                        if is_valid:
                            idx += 1
                            prefix = (("rand", idx),)
                            tasks_out.extend((prefix + p, t) for p, t in b_tasks)
                            triggers_out.extend((prefix + p, g) for p, g in b_trigs)
                        else:
                            tasks_out.extend(b_tasks)
                            triggers_out.extend(b_trigs)
                else:
                    for b_tasks, b_trigs in raw_branches:
                        tasks_out.extend(b_tasks)
                        triggers_out.extend(b_trigs)
            elif child_keys := CONTAINER_TASK_KEYS.get(short_type):
                handled_keys.update(child_keys)
                for key in child_keys:
                    sub_t, sub_g = visit(node.get(key))
                    tasks_out.extend(sub_t)
                    triggers_out.extend(sub_g)

            for key, value in node.items():
                if key not in handled_keys:
                    for g in sorted(self.nested_triggers(value)):
                        triggers_out.append(((), g))
            return tasks_out, triggers_out

        return visit(task)

    @staticmethod
    def _caption_id(task: dict) -> str:
        if str(task.get("$type", "")).endswith("PlayTimeline"):
            name = task.get("TimelineName")
            return name if name in ("CS_Chap01_Act050", "CS_Chap01_Act060", "CS_Chap01_Act070") else ""
        vid = _extract_int(task.get("VideoID"))
        return str(vid) if vid is not None else ""

    def _extract_video_captions(self, task: dict, script: str = "", sequence_index: int = -1,
                                *, count_stats: bool = False) -> list[tuple[int, str]]:
        """Read video captions or the reviewed Chapter 1 cutscenes without VideoID."""
        vid_str = self._caption_id(task)
        if not vid_str:
            return []
        if count_stats:
            key = (script, sequence_index, vid_str)
            if key in self._seen_video_cues:
                return []
            self._seen_video_cues.add(key)
        cap_rel = (f"Config/CutSceneCaption/{vid_str}_Caption.json" if vid_str.startswith("CS_")
                   else self.video_captions.get(vid_str, ""))
        if not cap_rel:
            if count_stats:
                self.caption_stats["missing_caption_path"] += 1
            return []
        cap_path = (self.root / cap_rel).resolve()
        if not cap_path.is_relative_to(self.root.resolve()):
            return []
        if cap_path.is_file():
            data = json.loads(cap_path.read_text(encoding="utf-8-sig"))
        else:
            record = self.caption_fallbacks.get(cap_rel)
            if record is None:
                if count_stats:
                    self.caption_stats["missing_caption_file"] += 1
                return []
            if not vid_str.isdecimal() or int(vid_str) not in record["video_ids"]:
                reason = "video_id"
            else:
                texts = [self.resolve(h) for h in record["hashes"]]
                digest = hashlib.sha256("\n".join(texts).encode()).hexdigest()
                if not texts or not all(texts):
                    reason = "missing_text"
                elif digest != record["sha256"]:
                    reason = "text_digest"
                else:
                    if count_stats:
                        self.caption_stats["videos"] += 1
                        self.caption_stats["lines"] += len(texts)
                        key = "fallback_" + record["source"]
                        self.caption_stats[key] = self.caption_stats.get(key, 0) + 1
                    return list(enumerate(texts))
            if count_stats:
                self.caption_stats["fallback_mismatch"] += 1
                self.caption_issues.append({"script": script, "sequence": sequence_index, "video_id": vid_str,
                                            "path": cap_rel, "reason": reason})
            return []
        cues: list[tuple[int, str]] = []
        for idx, entry in enumerate(data.get("CaptionList", ()) if isinstance(data, dict) else ()):
            if not isinstance(entry, dict):
                continue
            raw_text = self.resolve(entry.get("CaptionTextID"))
            if not raw_text or not normalize_text(raw_text):
                if count_stats:
                    self.caption_stats["missing_caption_text"] += 1
                continue
            cues.append((idx, raw_text))
        if count_stats and cues:
            self.caption_stats["videos"] += 1
            self.caption_stats["lines"] += len(cues)
        return cues

    def _extract_task_items(self, task: dict) -> tuple[str, list[tuple[object, str, str]]]:
        """Return (short_type, [(sentence_id, kind, trigger), ...]) for one leaf talk task."""
        short_type = str(task.get("$type", "")).rsplit(".", 1)[-1]
        if short_type in TALK_LIST_TASKS:
            items = [(item.get("TalkSentenceID"), "dialogue", "")
                     for item in task.get("SimpleTalkList", []) if isinstance(item, dict)]
            if short_type == "PlayMissionTalk" and not any(sid for sid, _, _ in items):
                items = [(sid, "dialogue", "") for sid in mission_talk_range(task)]
            return short_type, items
        if short_type in VOICE_TASKS:
            items = [(sid, "voice", "") for sid in voice_sentence_ids(task, self.voice_sentences) if sid in self.sentences]
            return short_type, items
        if short_type in SINGLE_SENTENCE_TASKS:
            if task.get("TextEnabled", True) and task.get("TalkSentenceID"):
                return short_type, [(task.get("TalkSentenceID"), "dialogue", "")]
            return short_type, []
        if short_type in OPTION_LIST_TASKS:
            items = [(item.get("TalkSentenceID"), "option", str(item.get("TriggerCustomString") or ""))
                     for item in task.get("OptionList", []) if isinstance(item, dict)]
            return short_type, items
        if short_type == "PlayFullScreenTransfer":
            text_info = task.get("TextInfo")
            if task.get("TextEnabled", True) and isinstance(text_info, dict):
                items = [(item.get("TalkSentenceID"), "dialogue", "")
                         for item in text_info.get("TextList", []) if isinstance(item, dict)]
                return short_type, items
            return short_type, []
        if short_type == "PlayNPCBubbleTalk":
            items = [(item.get("TalkSentenceID"), "dialogue", "")
                     for item in task.get("BubbleTalkInfoList", []) if isinstance(item, dict)]
            return short_type, items
        if short_type == "PlayNPCSingleBubbleTalk":
            sid = task.get("TalkSentenceID")
            if isinstance(sid, dict):
                sid = sid.get("FixedValue", {}).get("Value")
            return short_type, [(sid, "dialogue", "")] if sid else []
        if short_type == "PlayOrigamiTraceTalk":
            items = [
                (item.get("TalkSentenceID"), "dialogue", "")
                for entry in task.get("TalkList", [])
                if isinstance(entry, dict) and isinstance(entry.get("TalkInfo"), dict)
                for item in entry["TalkInfo"].get("SimpleTalkList", [])
                if isinstance(item, dict)
            ]
            return short_type, items
        if short_type == "PlayMunicipalChat":
            rel = task.get("NewMunicipalChatConfigPath")
            if isinstance(rel, str) and rel.endswith(".json"):
                target = (self.root / rel).resolve()
                if target.is_relative_to(self.root.resolve()) and target.is_file():
                    cfg = json.loads(target.read_text(encoding="utf-8-sig"))
                    return short_type, [(sid, "dialogue", "") for sid in municipal_chat_sentence_ids(cfg)]
            return short_type, []
        return short_type, []

    def _resolve_qte_intro(self, sequences: list[dict]) -> None:
        # The keys rotate between game builds. Act105470318 separately plays the outro.
        matches = []
        for seq in sequences:
            for task in seq.get("TaskList", []):
                if task.get("$type") == "RPG.GameCore.PlayVideo" and self._caption_id(task) == "5613":
                    return
                if QTE_PANEL in task.values() and {5613, 5617, 5614} <= {
                    value for value in task.values() if type(value) is int
                }:
                    matches.append(task)
        if len(matches) == 1:
            matches[0].update({"$type": "RPG.GameCore.PlayVideo", "VideoID": 5613})
        else:
            self.caption_stats["qte_unrecognized"] += 1
            self.caption_issues.append({"script": QTE_INTRO_SCRIPT, "video_id": "5613",
                                        "reason": "qte_unrecognized", "matches": len(matches)})

    def process_file(self, path: Path) -> None:
        script = path.relative_to(self.root).as_posix()
        parts = path.relative_to(self.root).parts
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        sequences = data.get("OnStartSequece", [])
        if script == QTE_INTRO_SCRIPT:
            self._resolve_qte_intro(sequences)
        if script in BATTLE_CAPTIONS:
            owner, video = BATTLE_CAPTIONS[script]
            for si, seq in enumerate(sequences):
                for ti, task in enumerate(seq.get("TaskList", [])):
                    if task.get("$type") == "RPG.GameCore.BattlePlayVideo" and task.get("VideoID") == video:
                        cues = self._extract_video_captions(task, script, si, count_stats=True)
                        if cues and owner in self.missions:
                            self.save_lines([line for i, text in cues if (line := self.make_caption_line(
                                text, owner, script, si, ti * 10000 + i, "", video_id=str(video), cue_idx=i))])
                        return
            return
        sequence_waits = [
            [str(task.get("CustomString", {}).get("Value", "")) for task in sequence.get("TaskList", [])
             if str(task.get("$type", "")).endswith("WaitCustomString")]
            for sequence in sequences
        ]
        sequence_nodes = [next((value for value in waits if value), f"sequence:{idx}")
                          for idx, waits in enumerate(sequence_waits)]
        debate_turns: dict[int, set[str]] = defaultdict(set)
        for node, sequence in zip(sequence_nodes, sequences):
            for task in sequence.get("TaskList", []):
                short_type = str(task.get("$type", "")).rsplit(".", 1)[-1]
                if short_type == "ConvinceWaitTurnBegin":
                    turn = task.get("TurnIndex", 0)
                    if type(turn) is int and turn >= 0:
                        debate_turns[turn].add(node)
                elif short_type == "ConvinceWaitAllTurnFinish":
                    debate_turns[-1].add(node)
        is_mission_script = path.name.startswith("Mission_") and parts[:3] == ("Config", "Level", "Mission")
        sequence_entries: list[list[tuple[int, int, int, tuple[tuple[str, int], ...], dict]]] = []
        sequence_triggers: list[list[tuple[int, tuple[tuple[str, int], ...], str]]] = []
        has_dialogue = False
        has_options = False
        regular_ids: set[str] = set()
        for sequence in sequences:
            entries: list[tuple[int, int, int, tuple[tuple[str, int], ...], dict]] = []
            seq_triggers: list[tuple[int, tuple[tuple[str, int], ...], str]] = []
            for task_index, top_task in enumerate(sequence.get("TaskList", [])):
                short_top = str(top_task.get("$type", "")).rsplit(".", 1)[-1]
                if short_top in CONTAINER_TASK_KEYS or short_top == "SwitchCase":
                    expanded, branch_triggers = self.expand_task_branches(top_task)
                    for trig_alt_path, trigger in branch_triggers:
                        seq_triggers.append((task_index, trig_alt_path, trigger))
                    if not expanded:
                        continue
                    counts = []
                    for _, subtask in expanded:
                        short_sub, extracted = self._extract_task_items(subtask)
                        n_items = len(extracted)
                        if n_items == 0 and short_sub in ("PlayVideo", "PlayTimeline"):
                            n_items = len(self._extract_video_captions(subtask))
                        counts.append(max(1, n_items))
                    if len(expanded) <= 99 and max(counts) <= 99:
                        for sub_idx, (alt_path, subtask) in enumerate(expanded):
                            base_pos = task_index * 10000 + sub_idx * 100
                            orig_idx = task_index if (sub_idx == 0 and subtask is top_task) else -1
                            entries.append((base_pos, orig_idx, task_index, alt_path, subtask))
                    else:
                        cursor = 0
                        for sub_idx, ((alt_path, subtask), count) in enumerate(zip(expanded, counts)):
                            base_pos = task_index * 10000 + min(cursor, 9999)
                            orig_idx = task_index if (sub_idx == 0 and subtask is top_task) else -1
                            entries.append((base_pos, orig_idx, task_index, alt_path, subtask))
                            cursor = min(cursor + count, 9999)
                else:
                    entries.append((task_index * 10000, task_index, task_index, (), top_task))
                    for trigger in sorted(self.nested_triggers(top_task)):
                        seq_triggers.append((task_index, (), trigger))
                    if short_top == "ConvinceMoveTurn":
                        turn = top_task.get("TurnIndex", 0)
                        destinations = debate_turns.get(turn, ()) if type(turn) is int else ()
                        if len(destinations) == 1:
                            seq_triggers.append((task_index, (), next(iter(destinations))))
            for _, _, _, _, subtask in entries:
                short_sub, extracted = self._extract_task_items(subtask)
                if short_sub in DIALOGUE_TASK_TYPES and (short_sub not in VOICE_TASKS or extracted):
                    has_dialogue = True
                elif short_sub in ("PlayVideo", "PlayTimeline") and self._extract_video_captions(subtask):
                    has_dialogue = True
                if short_sub in OPTION_LIST_TASKS:
                    has_options = True
                for sid, _, _ in extracted:
                    if sid:
                        regular_ids.add(str(sid))
            sequence_entries.append(entries)
            sequence_triggers.append(seq_triggers)
        if is_mission_script and not has_dialogue:
            return
        battle = parts[:2] == ("Story", "BattlePerformance")
        if battle:
            mission_id = VERIFIED_BATTLE_OWNERS[parts[2]]
        else:
            path_owner = parts[parts.index("Mission") + 1]
            graph_owners = self.mission_graph_owners.get(script, ())
            if len(graph_owners) == 1:
                path_owner = next(iter(graph_owners))
            mission_id = VERIFIED_SCRIPT_OWNERS.get(script, self.performance_owners.get(script, path_owner))
        if is_mission_script and mission_id not in self.missions:
            return
        self.add_mission(mission_id)
        inline_transitions, inlined_sequences = self.inline_transitions(sequences)
        resolved_script_sids = {sid for sid in regular_ids if sid in self.sentences}
        for (_, _), sid in inline_transitions.items():
            if str(sid) in self.sentences:
                resolved_script_sids.add(str(sid))
        for sequence in sequences:
            for task in sequence.get("TaskList", []):
                if str(task.get("$type", "")).endswith("WaitCustomString"):
                    val = str(task.get("CustomString", {}).get("Value", ""))
                    if val.startswith("TalkSentence_") and val.removeprefix("TalkSentence_") in self.sentences:
                        resolved_script_sids.add(val.removeprefix("TalkSentence_"))
                for trigger in self.nested_triggers(task):
                    if m := re.fullmatch(r"TalkSentence_(\d+)", trigger):
                        if m[1] in self.sentences:
                            resolved_script_sids.add(m[1])
        skip_duplicates = (
            is_mission_script
            and not has_options
            and bool(resolved_script_sids)
            and resolved_script_sids.issubset(self.mission_perf_sentences[mission_id])
        )
        references: set[str] = set()
        pending_timeline_messages: list[tuple[str, str, str]] = []
        for sequence_index, waits in enumerate(sequence_waits):
            branch = next((value for value in waits if value), "")
            node = sequence_nodes[sequence_index]
            lines: list[dict] = []
            active_post_msg_branch = ""
            post_msg_lines: list[dict] = []

            emitted_alt_set: set[str] = set()
            emitted_alt_order: list[str] = []

            def append_line(line: dict | None, alt_branch: str = "") -> bool:
                if line is None:
                    return False
                sid = line["sentence_id"]
                if skip_duplicates and sid in self.mission_perf_sentences[mission_id]:
                    return False
                if not is_mission_script:
                    self.mission_perf_sentences[mission_id].add(sid)
                if active_post_msg_branch and not alt_branch:
                    post_msg_lines.append(line)
                else:
                    lines.append(line)
                if alt_branch and alt_branch not in emitted_alt_set:
                    emitted_alt_set.add(alt_branch)
                    emitted_alt_order.append(alt_branch)
                return True

            for source_position, orig_task_index, task_index, alt_path, task in sequence_entries[sequence_index]:
                task_type = str(task.get("$type", ""))
                short_type, extracted = self._extract_task_items(task)
                if alt_path:
                    alt_suffix = "".join(f"#{alt_kind}:{alt_idx}" for alt_kind, alt_idx in alt_path)
                    line_branch = f"{node}#alt:{task_index}{alt_suffix}"
                    alt_label = line_branch
                    edge_source = line_branch
                else:
                    line_branch = active_post_msg_branch or branch
                    alt_label = ""
                    edge_source = active_post_msg_branch or node
                if (orig_task_index >= 0 and task_type.endswith("WaitCustomString")
                        and branch.startswith("TalkSentence_")
                        and (script, branch) not in VERIFIED_SKIP_WAIT_SENTENCES):
                    sentence_id = branch.removeprefix("TalkSentence_")
                    if sentence_id not in regular_ids:
                        append_line(self.make_line(sentence_id, mission_id, script, sequence_index, source_position, line_branch, "dialogue"), alt_label)
                if extracted and not (short_type in SINGLE_SENTENCE_TASKS and sequence_index in inlined_sequences):
                    for item_index, (sid, kind, trigger) in enumerate(extracted):
                        append_line(self.make_line(sid, mission_id, script, sequence_index, source_position + item_index, line_branch, kind, trigger), alt_label)
                        if kind == "option" and trigger:
                            references.add(trigger)
                            self.conn.execute("INSERT INTO edges VALUES(?,?,?,?)", (script, edge_source, trigger, "option"))
                if orig_task_index >= 0 and (inlined_sid := inline_transitions.get((sequence_index, orig_task_index))):
                    append_line(self.make_line(inlined_sid, mission_id, script, sequence_index, source_position, line_branch, "dialogue"), alt_label)
                if task_type.endswith("PlayTimeline"):
                    timeline_name = str(task.get("TimelineName") or "")
                    self.play_timeline_scripts[script] = mission_id
                    if (script in REVIEWED_CLIPS and path_owner == mission_id == path.parent.name
                            and timeline_name == script.removesuffix(".json") + "01.playable"):
                        self.reviewed_clips.add(script)
                    self.timeline_scripts[script] = mission_id
                    for index, sentence_id in enumerate(VERIFIED_TIMELINE_INSERTS.get(timeline_name, ())):
                        if str(sentence_id) in regular_ids:
                            continue
                        append_line(self.make_line(sentence_id, mission_id, script, sequence_index,
                                                   source_position + index, line_branch, "dialogue"), alt_label)
                    if msg_spec := VERIFIED_TIMELINE_MESSAGES.get(timeline_name):
                        sec_id, post_branch = msg_spec
                        pending_timeline_messages.append((sec_id, edge_source, post_branch))
                        active_post_msg_branch = post_branch
                if task_type.endswith(("PlayVideo", "PlayTimeline")) and (vid_str := self._caption_id(task)):
                    # The standalone ending replay repeats the complete ending of Act104367701.
                    if (script == "Config/Level/Mission/1043677/Act/Act104367702.json" and vid_str == "4680"
                            and ("Config/Level/Mission/1043677/Act/Act104367701.json", 0, vid_str) in self._seen_video_cues):
                        continue
                    self.timeline_scripts[script] = mission_id
                    for cue_idx, cap_text in self._extract_video_captions(task, script, sequence_index, count_stats=True):
                        append_line(
                            self.make_caption_line(
                                cap_text, mission_id, script, sequence_index,
                                source_position + cue_idx, line_branch,
                                video_id=vid_str, cue_idx=cue_idx,
                            ),
                            alt_label,
                        )
                # Explicit performance IDs are evidence for a script-level recall association.
                for field in ("PerformanceID", "StoryPerformanceID"):
                    if task.get(field):
                        self.referenced_performance.setdefault(str(task[field]), set()).add(mission_id)
            seen_cont_edges: set[tuple[str, str]] = set()
            for alt_branch in emitted_alt_order:
                if (node, alt_branch) not in seen_cont_edges:
                    seen_cont_edges.add((node, alt_branch))
                    self.conn.execute("INSERT INTO edges VALUES(?,?,?,?)", (script, node, alt_branch, "continuation"))
            for trig_task_index, trig_alt_path, trigger in sequence_triggers[sequence_index]:
                references.add(trigger)
                if trig_alt_path:
                    alt_suffix = "".join(f"#{alt_kind}:{alt_idx}" for alt_kind, alt_idx in trig_alt_path)
                    cand_source = f"{node}#alt:{trig_task_index}{alt_suffix}"
                    src = cand_source if cand_source in emitted_alt_set else node
                else:
                    src = node
                if (src, trigger) not in seen_cont_edges:
                    seen_cont_edges.add((src, trigger))
                    self.conn.execute("INSERT INTO edges VALUES(?,?,?,?)", (script, src, trigger, "continuation"))
                if battle:
                    match = re.search(r"(?:^|_)TalkSentence_(\d+)(?:_|$)", trigger)
                    if match and match[1] not in regular_ids:
                        bat_branch = src if trig_alt_path and src in emitted_alt_set else branch
                        append_line(self.make_line(match[1], mission_id, script, sequence_index, trig_task_index * 10000, bat_branch, "dialogue"))
            references.update(waits)
            self.save_lines(lines)
            if post_msg_lines:
                self.save_lines(post_msg_lines)
        msg_base_seq = len(sequences) + 100
        for sec_id, entry_source, post_branch in pending_timeline_messages:
            self.emit_message_section(
                sec_id, mission_id, script, base_sequence=msg_base_seq,
                entry_source=entry_source, exit_target=post_branch,
            )
            msg_base_seq += 100
        if act_sec := VERIFIED_ACT_MESSAGES.get(script):
            self.emit_message_section(act_sec, mission_id, script, base_sequence=0)
        for index, reference in enumerate(sorted(references)):
            if (script, reference) in VERIFIED_SKIP_WAIT_SENTENCES:
                continue
            match = re.fullmatch(r"TalkSentence_(\d+)", reference)
            if match and match[1] not in regular_ids:
                if skip_duplicates and match[1] in self.mission_perf_sentences[mission_id]:
                    continue
                exists = self.conn.execute("SELECT 1 FROM lines WHERE script=? AND sentence_id=? LIMIT 1", (script, match[1])).fetchone()
                if not exists:
                    line = self.make_line(match[1], mission_id, script, len(sequences) + index, 0, reference, "reference")
                    if line:
                        if not is_mission_script:
                            self.mission_perf_sentences[mission_id].add(line["sentence_id"])
                        self.save_lines([line])

    def import_reviewed_clips(self) -> None:
        """Fill only intact, unclaimed clips after all source dialogue has been indexed."""
        for script in sorted(self.reviewed_clips):
            mid = self.play_timeline_scripts[script]
            if self.conn.execute("SELECT 1 FROM lines WHERE mission_id=? AND script=? LIMIT 1", (mid, script)).fetchone():
                continue
            ids = [str(n) for start, end in REVIEWED_CLIPS[script] for n in range(start, end + 1)]
            if any(sid not in self.sentences or sid in self.used_sentences or (mid, sid) in self.voice_lines
                   for sid in ids):
                continue
            lines = [self.make_line(sid, mid, script, 0, i, "", "dialogue") for i, sid in enumerate(ids)]
            self.save_lines(lines)

    def import_timeline_sentences(self) -> None:
        def _accepts_anchored_recovery(mid: str) -> bool:
            m = self.missions.get(mid)
            if not m:
                return False
            if re.fullmatch(r"\d0\d4\d{3}", mid) or mid in {"8048117", "8048118", "8048119", "8048120", "8048121"}:
                return True
            return mid.startswith(("103", "104", "105", "202", "203", "204", "205")) and m.get("type") in NARRATIVE_TYPES

        # This packed namespace occurs in main story and companion/side story
        # assets. Map, NPC and event IDs cannot be decoded with the same layout.
        namespace_owners: dict[str, set[str]] = defaultdict(set)
        legacy_owners: dict[str, set[str]] = defaultdict(set)
        for mid in self.missions:
            if match := PACKED_STORY_MISSION.fullmatch(mid):
                namespace_owners["".join(match.groups())].add(mid)
            if re.fullmatch(r"103\d{4}", mid):
                legacy_owners[mid[:5]].add(mid)

        prefix_missions: dict[str, set[str]] = defaultdict(set)
        perf_prefix_missions: dict[str, set[str]] = defaultdict(set)
        mission_script_p7_counts: dict[tuple[str, str], int] = defaultdict(int)
        script_prefix_counts: dict[tuple[str, str], dict[str, int]] = defaultdict(dict)
        # A recording can be replayed in an unrelated scene. It proves that one
        # line is played there, but gives no information about neighboring IDs.
        for p7, mid, script, cnt in self.conn.execute(
            "SELECT substr(sentence_id,1,7),mission_id,script,count(DISTINCT sentence_id) "
            "FROM lines WHERE length(sentence_id)=9 AND kind!='voice' GROUP BY 1,2,3"
        ):
            prefix_missions[p7].add(mid)
            if script.startswith("Config/Level/Mission/") and script.rsplit("/", 1)[-1].startswith("Mission_"):
                mission_script_p7_counts[p7, mid] += cnt
            elif not script.startswith(("Verified/", "Recovered/")) and "::timeline-" not in script:
                perf_prefix_missions[p7].add(mid)
            if p7.isdigit() and p7 != "1000000":
                script_prefix_counts[mid, script][p7] = cnt

        def dominant_prefix(counts: dict[str, int]) -> str | None:
            if not counts:
                return None
            ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
            if len(ranked) == 1 or ranked[0][1] >= ranked[1][1] * 2:
                return ranked[0][0]
            return None

        # Learn numbering from real references within the same mission. For
        # example, the 2.2 hotel mission uses a different offset than the
        # immediately adjacent Robin mission, despite sharing a prefix.
        rules: dict[tuple[str, str, str, int], set[str]] = defaultdict(set)
        for (mid, script), counts in script_prefix_counts.items():
            name = PERFORMANCE_NAME.fullmatch(Path(script).name)
            prefix = dominant_prefix(counts)
            if name and prefix:
                offset = int(prefix[-2:]) - int(name[1][-2:])
                rules[mid, name[1][:5], prefix[:5], offset].add(prefix)
        patterns: dict[tuple[str, str], list[tuple[str, int, int, int]]] = defaultdict(list)
        for (mid, script_family, family, offset), prefixes in rules.items():
            if mid.startswith("103") and mid[:5] == family and len(prefixes) >= 2:
                patterns[mid, script_family].append((family, offset, 0, 99))
            elif (mid.startswith("103") and script_family == family and _accepts_anchored_recovery(mid)) or (
                not _accepts_anchored_recovery(mid) and self.missions[mid]["type"] in {"支线任务", "活动任务"}
            ):
                first, last = int(min(prefixes)[-2:]), int(max(prefixes)[-2:])
                if len(prefixes) >= 3 and len(prefixes) * 3 >= (last - first + 1) * 2:
                    patterns[mid, script_family].append((family, offset, first, last))
        paths_by_prefix: dict[str, set[tuple[str, str]]] = defaultdict(set)
        calibrated: set[tuple[str, str]] = set()
        for path, mid in self.play_timeline_scripts.items():
            name = PERFORMANCE_NAME.fullmatch(Path(path).name)
            if not name:
                continue
            counts = script_prefix_counts.get((mid, path), {})
            dom = dominant_prefix(counts)
            for family, offset, first, last in patterns.get((mid, name[1][:5]), ()):
                slot = int(name[1][-2:]) + offset
                if first <= slot <= last:
                    prefix = f"{family}{slot:02}"
                    if not counts or dom == prefix:
                        paths_by_prefix[prefix].add((mid, path))
                        calibrated.add((mid, prefix))
            legacy_prefix = name[1][:5] + name[1][-2:]
            if (legacy_owners.get(legacy_prefix[:5]) == {mid} and self.missions[mid]["type"] in NARRATIVE_TYPES
                    and name[1][:7] == mid and name[1] in self.performance_paths.get(path, ())
                    and (not counts or dom == legacy_prefix)):
                paths_by_prefix[legacy_prefix].add((mid, path))
            # A full performance table entry must carry the same owning task
            # namespace. A same-suffix performance in another quest cannot win.
            if PACKED_STORY_MISSION.fullmatch(mid) or (
                mid.startswith("1040") and self.missions[mid]["type"] in NARRATIVE_TYPES
            ):
                for pid in self.performance_paths.get(path, ()):
                    if pid[:7] == mid:
                        prefix = pid[0] + pid[2] + pid[4:]
                        paths_by_prefix[prefix].add((mid, path))

        self._recover_timeline_fingerprints(
            _accepts_anchored_recovery=_accepts_anchored_recovery,
            dominant_prefix=dominant_prefix,
            script_prefix_counts=script_prefix_counts,
            prefix_missions=prefix_missions,
            namespace_owners=namespace_owners,
            paths_by_prefix=paths_by_prefix,
            calibrated=calibrated,
        )
        # Older chapters use a different numbering scheme. Recover only gaps
        # bounded by multiple explicit sentence references in a timeline script.
        # A reused prefix cannot establish which mission owns the missing text.
        anchored_ranges: dict[str, tuple[str, str, int, int]] = {}
        timeline_anchors: dict[str, list[dict]] = {}
        ambiguous_prefixes: set[str] = set()
        explicitly_moved_timelines: set[tuple[str, str]] = set()
        for row in self.conn.execute("""SELECT substr(sentence_id,1,7) prefix,mission_id,script
                FROM lines WHERE length(sentence_id)=9 AND kind!='voice'
                GROUP BY prefix,mission_id,script HAVING count(DISTINCT sentence_id)>=2"""):
            p7, mid, script = row
            mission = self.missions.get(mid, {})
            if _accepts_anchored_recovery(mid) or mission.get("type") not in NARRATIVE_TYPES:
                continue
            # Reused dialogue elsewhere can share the prefix. Explicitly moved
            # performances still prove the gaps between their own timeline anchors.
            explicitly_moved = (
                self.performance_owners.get(script) == mid
                and script in self.performance_paths
                and script.split("/Mission/", 1)[1].split("/", 1)[0] != mid
            )
            if not p7.isdigit() or p7 in ambiguous_prefixes or (prefix_missions[p7] != {mid} and not explicitly_moved):
                continue
            path = (self.root / script).resolve()
            if not path.is_relative_to(self.root.resolve()) or not path.is_file():
                continue
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            has_timeline = any(
                str(task.get("$type", "")).endswith("PlayTimeline")
                for sequence in data.get("OnStartSequece", []) for task in sequence.get("TaskList", [])
            )
            if has_timeline:
                if p7 in anchored_ranges:
                    del anchored_ranges[p7]
                    ambiguous_prefixes.add(p7)
                    continue
                anchors = []
                for sequence_index, sequence in enumerate(data.get("OnStartSequece", [])):
                    for task_index, task in enumerate(sequence.get("TaskList", [])):
                        branch = str(task.get("CustomString", {}).get("Value", ""))
                        match = re.fullmatch(r"TalkSentence_(\d{9})", branch)
                        if (str(task.get("$type", "")).endswith("WaitCustomString")
                                and match and match[1].startswith(p7) and match[1] in self.sentences):
                            anchors.append({"sentence_id": int(match[1]), "sequence": sequence_index,
                                            "position": task_index * 10000, "branch": branch})
                anchor_ids = [anchor["sentence_id"] for anchor in anchors]
                if len(anchor_ids) < 2 or len(set(anchor_ids)) != len(anchor_ids):
                    continue
                anchors.sort(key=lambda anchor: anchor["sentence_id"])
                timeline_anchors[p7] = anchors
                anchored_ranges[p7] = (mid, script, anchors[0]["sentence_id"], anchors[-1]["sentence_id"])
                if explicitly_moved:
                    explicitly_moved_timelines.add((mid, script))
        unused_by_p7: dict[str, list[str]] = defaultdict(list)
        for sid in sorted(self.sentences, key=lambda s: int(s) if s.isdigit() else 0):
            if sid not in self.used_sentences and len(sid) == 9 and sid.isdigit():
                p7 = sid[:7]
                if p7 in ambiguous_prefixes:
                    continue
                if p7 in anchored_ranges and not anchored_ranges[p7][2] < int(sid) < anchored_ranges[p7][3]:
                    continue
                if p7 in prefix_missions or p7[:5] in namespace_owners or p7 in paths_by_prefix or p7 in VERIFIED_TIMELINES:
                    unused_by_p7[p7].append(sid)
        occupied_positions: dict[tuple[str, str, int], list[int | float]] = {}

        def reserve(mid: str, script: str, sequence: int, anchor: int | float, count: int, *, before: bool = False) -> list[int | float]:
            key = (mid, script, sequence)
            if key not in occupied_positions:
                occupied_positions[key] = [row[0] for row in self.conn.execute(
                    "SELECT DISTINCT position FROM lines WHERE mission_id=? AND script=? AND sequence=? ORDER BY position", key
                )]
            positions = occupied_positions[key]
            index = bisect_right(positions, anchor)
            if before:
                left, right = (positions[index - 2] if index >= 2 else anchor - count - 1), anchor
            else:
                left, right = anchor, positions[index] if index < len(positions) else anchor + count + 1
            # Keep direct anchors stable and insert recovered rows strictly between existing rows.
            step = min(1, (right - left) / (count + 1))
            new = [left + step * i for i in range(1, count + 1)]
            positions[index - int(before):index - int(before)] = new
            return new

        def fetch_anchors(p7: str, target_mids: set[str]) -> list[sqlite3.Row]:
            placeholders = ",".join("?" for _ in target_mids)
            return self.conn.execute(
                f"""SELECT mission_id, sentence_id, script, sequence, position, branch, kind
                    FROM lines WHERE sentence_id LIKE ? AND kind!='voice' AND mission_id IN ({placeholders})
                    ORDER BY CAST(sentence_id AS INTEGER),
                             CASE WHEN script LIKE 'Config/Level/Mission/%/Mission\\_%.json' ESCAPE '\\' THEN 1 ELSE 0 END,
                             mission_id, sequence, position""",
                (f"{p7}%", *sorted(target_mids)),
            ).fetchall()

        def insert_anchored(existing_rows: list[sqlite3.Row], target_sids: list[str]) -> None:
            first_sid = int(existing_rows[0]["sentence_id"])
            before = existing_rows[0]
            before_sids = [sid for sid in target_sids if int(sid) < first_sid and (before["mission_id"], sid) not in self.voice_lines]
            if before_sids:
                positions = reserve(before["mission_id"], before["script"], before["sequence"], before["position"], len(before_sids), before=True)
                self.save_lines([self.make_line(sid, before["mission_id"], before["script"], before["sequence"], pos, before["branch"], "dialogue")
                                 for sid, pos in zip(before_sids, positions)])
            anchors = [int(row["sentence_id"]) for row in existing_rows]
            batches: dict[int, list[str]] = defaultdict(list)
            for sid in target_sids:
                if int(sid) >= first_sid:
                    index = bisect_right(anchors, int(sid)) - 1
                    if (existing_rows[index]["mission_id"], sid) not in self.voice_lines:
                        batches[index].append(sid)
            for index, batch in batches.items():
                anchor = existing_rows[index]
                positions = reserve(anchor["mission_id"], anchor["script"], anchor["sequence"], anchor["position"], len(batch))
                self.save_lines([self.make_line(sid, anchor["mission_id"], anchor["script"], anchor["sequence"], pos, anchor["branch"], "dialogue")
                                 for sid, pos in zip(batch, positions)])

        def is_narrative_story(mission_id: str | None) -> bool:
            return bool(
                mission_id
                and mission_id.startswith(("103", "104", "105", "202", "203", "204", "205"))
                and self.missions.get(mission_id, {}).get("type") in NARRATIVE_TYPES
            )

        for p7 in sorted(unused_by_p7):
            sids = unused_by_p7[p7]
            explicit_missions = prefix_missions.get(p7, set())
            paths = paths_by_prefix.get(p7, set())
            mid, perf_script = VERIFIED_TIMELINES.get(p7, ("", ""))
            if not mid and p7 in anchored_ranges and anchored_ranges[p7][:2] in explicitly_moved_timelines:
                mid, perf_script = anchored_ranges[p7][:2]
            if mid and mid not in self.missions:
                continue
            if not mid:
                owners = explicit_missions or {owner for owner, _ in paths} or namespace_owners.get(p7[:5], set())
                if len(owners) > 1 and explicit_missions:
                    # Tier 1: unrelated 1-line Mission_*.json reuse should not override a unique performance owner.
                    perf_owners = perf_prefix_missions.get(p7, set())
                    if len(perf_owners) == 1:
                        perf_mid = next(iter(perf_owners))
                        others = explicit_missions - {perf_mid}
                        perf_info = self.missions.get(perf_mid, {})
                        perf_identity = (perf_info.get("name"), perf_info.get("chapter"))
                        if others and all(
                            mission_script_p7_counts.get((p7, other), 0) <= 1
                            and other[:5] != perf_mid[:5]
                            and (self.missions.get(other, {}).get("name"), self.missions.get(other, {}).get("chapter")) != perf_identity
                            for other in others
                        ):
                            owners = {perf_mid}
                if len(owners) > 1:
                    if explicit_missions:
                        conflict_anchors = fetch_anchors(p7, explicit_missions)
                        identities = {
                            (
                                self.missions.get(m, {}).get("name", ""),
                                self.missions.get(m, {}).get("chapter", ""),
                                self.missions.get(m, {}).get("world", ""),
                                self.missions.get(m, {}).get("type", ""),
                            )
                            for m in explicit_missions
                        }
                        same_quest_split = (
                            conflict_anchors
                            and len(explicit_missions) >= 2
                            and len({m[:5] for m in explicit_missions}) == 1
                            and all(_accepts_anchored_recovery(m) for m in explicit_missions)
                            and len(identities) == 1
                            and bool(next(iter(identities))[0])
                        )
                        if same_quest_split:
                            # Case 2B: sub-missions sharing one quest identity and [:5] prefix recover to nearest anchors.
                            insert_anchored(conflict_anchors, sids)
                            continue
                        # Case 2A: recover only gaps strictly sandwiched between two anchors of the same narrative mission.
                        by_sid: dict[int, list[sqlite3.Row]] = defaultdict(list)
                        for row in conflict_anchors:
                            by_sid[int(row["sentence_id"])].append(row)
                        unique_ids = sorted(by_sid)
                        unique_anchors: list[tuple[str | None, sqlite3.Row]] = []
                        for int_sid in unique_ids:
                            rows_for_sid = by_sid[int_sid]
                            mids_for_sid = {row["mission_id"] for row in rows_for_sid}
                            anchor_mid = next(iter(mids_for_sid)) if len(mids_for_sid) == 1 else None
                            unique_anchors.append((anchor_mid, rows_for_sid[0]))
                        sandwiched_batches: dict[int, list[str]] = defaultdict(list)
                        remaining_sids: list[str] = []
                        for sid in sids:
                            pos = bisect_right(unique_ids, int(sid))
                            if 0 < pos < len(unique_anchors):
                                left_mid, _ = unique_anchors[pos - 1]
                                right_mid, _ = unique_anchors[pos]
                                if left_mid is not None and left_mid == right_mid and is_narrative_story(left_mid):
                                    if (left_mid, sid) not in self.voice_lines:
                                        sandwiched_batches[pos - 1].append(sid)
                                    continue
                            remaining_sids.append(sid)
                        for anchor_idx, batch in sandwiched_batches.items():
                            anchor = unique_anchors[anchor_idx][1]
                            positions = reserve(anchor["mission_id"], anchor["script"], anchor["sequence"], anchor["position"], len(batch))
                            self.save_lines([self.make_line(sid, anchor["mission_id"], anchor["script"], anchor["sequence"], pos, anchor["branch"], "dialogue")
                                             for sid, pos in zip(batch, positions)])
                        if not remaining_sids:
                            continue
                        sids = remaining_sids
                    self.timeline_conflicts[p7] = sorted(owners)
                    self.unverified_timeline_groups[p7] = {"sentences": len(sids), "missions": sorted(owners)}
                    continue
                mid = next(iter(owners))
                assets = {path for owner, path in paths if owner == mid}
                if len(assets) == 1:
                    perf_script = next(iter(assets))
            if not (_accepts_anchored_recovery(mid) or (mid, p7) in calibrated or
                    mid in namespace_owners.get(p7[:5], ()) or p7 in anchored_ranges or p7 in VERIFIED_TIMELINES):
                continue
            sids = [sid for sid in sids if (mid, sid) not in self.voice_lines]
            if not sids:
                continue
            if p7 in anchored_ranges:
                script = anchored_ranges[p7][1]
                by_anchor: dict[int, list[str]] = defaultdict(list)
                for sid in sids:
                    anchors = timeline_anchors[p7]
                    index = bisect_right([anchor["sentence_id"] for anchor in anchors], int(sid)) - 1
                    by_anchor[index].append(sid)
                for index, batch in by_anchor.items():
                    anchor = timeline_anchors[p7][index]
                    positions = reserve(mid, script, anchor["sequence"], anchor["position"], len(batch))
                    lines = [self.make_line(sid, mid, script, anchor["sequence"], position, anchor["branch"], "dialogue")
                             for sid, position in zip(batch, positions)]
                    self.save_lines(lines)
                continue
            existing = fetch_anchors(p7, {mid})
            if existing:
                insert_anchored(existing, sids)
            else:
                # A recovered group without any anchors stays separate from other scenes.
                # Keep an evidenced performance's place in the mission without sharing its positions.
                script = f"{perf_script}::timeline-{p7}" if perf_script else f"Recovered/Mission/{mid}/{p7}.json"
                lines = []
                for idx, sid in enumerate(sids):
                    line = self.make_line(sid, mid, script, 0, idx, "", "dialogue")
                    if line:
                        lines.append(line)
                self.save_lines(lines)

    def _recover_timeline_fingerprints(
        self,
        *,
        _accepts_anchored_recovery: Callable[[str], bool],
        dominant_prefix: Callable[[dict[str, int]], str | None],
        script_prefix_counts: dict[tuple[str, str], dict[str, int]],
        prefix_missions: dict[str, set[str]],
        namespace_owners: dict[str, set[str]],
        paths_by_prefix: dict[str, set[tuple[str, str]]],
        calibrated: set[tuple[str, str]],
    ) -> None:
        """Recover PlayTimeline scenes using full-integer offsets and non-empty ActorList hashes."""
        if not self.perf_actor_hashes:
            return

        p7_speaker_hashes: dict[str, set[str]] = defaultdict(set)
        unused_p7s: set[str] = set()
        for sid in self.sentences:
            if sid not in self.used_sentences and len(sid) == 9 and sid.isdigit():
                p7 = sid[:7]
                if p7 != "1000000":
                    unused_p7s.add(p7)
                    if speaker_hash := self.sentence_speaker_hashes.get(sid):
                        p7_speaker_hashes[p7].add(speaker_hash)

        already_claimed_p7 = (
            set(prefix_missions)
            | set(VERIFIED_TIMELINES)
            | {p7 for p7 in paths_by_prefix if p7 in unused_p7s}
        )
        already_claimed_scripts = {
            path
            for p7, pairs in paths_by_prefix.items()
            if p7 in unused_p7s or p7 in prefix_missions
            for _, path in pairs
        }
        pool_p7 = {p7 for p7 in unused_p7s if p7 not in already_claimed_p7 and p7_speaker_hashes.get(p7)}

        direct_anchors: dict[str, list[tuple[int, int]]] = defaultdict(list)
        chap_p7s: dict[str, set[int]] = defaultdict(set)
        anchored_pids: set[str] = set()
        for (mid, script), counts in script_prefix_counts.items():
            if script.startswith(("Verified/", "Recovered/")) or "::timeline-" in script:
                continue
            if script.startswith("Config/Level/Mission/") and script.rsplit("/", 1)[-1].startswith("Mission_"):
                continue
            name = PERFORMANCE_NAME.fullmatch(Path(script).name)
            dom = dominant_prefix(counts)
            if name and dom and dom.isdigit():
                pid = name[1]
                anchored_pids.add(pid)
                if pid[:7] == mid and _accepts_anchored_recovery(mid):
                    direct_anchors[mid].append((int(pid[-2:]), int(dom)))
                if ch := self.mission_chapters.get(mid):
                    chap_p7s[ch].add(int(dom))

        for p7, pairs in paths_by_prefix.items():
            if p7.isdigit() and (p7 in prefix_missions or p7 in unused_p7s):
                for mid, _ in pairs:
                    if ch := self.mission_chapters.get(mid):
                        chap_p7s[ch].add(int(p7))

        unanchored_perfs: dict[str, list[tuple[str, str]]] = defaultdict(list)
        seen_unanchored_pids: set[str] = set()
        for path, mid in sorted(self.play_timeline_scripts.items()):
            name = PERFORMANCE_NAME.fullmatch(Path(path).name)
            if not name:
                continue
            pid = name[1]
            if (
                pid in anchored_pids
                or pid in seen_unanchored_pids
                or path in already_claimed_scripts
                or (mid, path) in script_prefix_counts
                or pid[:7] != mid
                or not _accepts_anchored_recovery(mid)
                or pid not in self.perf_actor_hashes
            ):
                continue
            seen_unanchored_pids.add(pid)
            unanchored_perfs[mid].append((pid, path))

        def p7_allowed(mid: str, p7: str) -> bool:
            owners = namespace_owners.get(p7[:5])
            return not owners or mid in owners

        def actor_compat(pid: str, p7: str) -> int:
            ah = self.perf_actor_hashes.get(pid)
            ph = p7_speaker_hashes.get(p7)
            if not ah or not ph:
                return 0
            if ah == ph:
                return 2
            if ah < ph:
                return 1
            return -1

        assigned: dict[str, tuple[str, str, str, str]] = {}
        used_p7: set[str] = set()

        def accept(pid: str, mid: str, path: str, pred_p7: str, tier: str) -> None:
            assigned[pid] = (mid, path, pred_p7, tier)
            used_p7.add(pred_p7)
            pool_p7.discard(pred_p7)
            paths_by_prefix[pred_p7].add((mid, path))
            calibrated.add((mid, pred_p7))
            self.timeline_recovery_tiers[tier] += 1
            if ch := self.mission_chapters.get(mid):
                chap_p7s[ch].add(int(pred_p7))

        # Tier 1A: Local full-integer offset within the same mission + non-empty ActorList compat.
        for mid, perfs in sorted(unanchored_perfs.items()):
            raw_pts = direct_anchors.get(mid, [])
            if not raw_pts:
                continue
            by_slot: dict[int, set[int]] = defaultdict(set)
            for s, p in raw_pts:
                by_slot[s].add(p)
            pts = sorted((s, next(iter(ps))) for s, ps in by_slot.items() if len(ps) == 1)
            if not pts:
                continue
            for pid, path in sorted(perfs):
                slot = int(pid[-2:])
                matched = False
                for idx in range(len(pts) - 1):
                    s_left, p_left = pts[idx]
                    s_right, p_right = pts[idx + 1]
                    if s_left < slot < s_right and (p_left - s_left) == (p_right - s_right):
                        pred = str((p_left - s_left) + slot)
                        if pred in pool_p7 and pred not in used_p7 and p7_allowed(mid, pred) and actor_compat(pid, pred) >= 1:
                            accept(pid, mid, path, pred, "1A-sand")
                            matched = True
                        break
                if matched:
                    continue
                if slot < pts[0][0]:
                    off = pts[0][1] - pts[0][0]
                    run_len = 0
                    for s, p in pts:
                        if p - s == off:
                            run_len += 1
                        else:
                            break
                    dist = pts[0][0] - slot
                    pred = str(off + slot)
                    if pred in pool_p7 and pred not in used_p7 and p7_allowed(mid, pred) and (
                        (run_len >= 2 and dist <= 20 and actor_compat(pid, pred) >= 1)
                        or (len(pts) == 1 and dist <= 5 and actor_compat(pid, pred) == 2)
                    ):
                        accept(pid, mid, path, pred, "1A-ext")
                elif slot > pts[-1][0]:
                    off = pts[-1][1] - pts[-1][0]
                    run_len = 0
                    for s, p in reversed(pts):
                        if p - s == off:
                            run_len += 1
                        else:
                            break
                    dist = slot - pts[-1][0]
                    pred = str(off + slot)
                    if pred in pool_p7 and pred not in used_p7 and p7_allowed(mid, pred) and (
                        (run_len >= 2 and dist <= 20 and actor_compat(pid, pred) >= 1)
                        or (len(pts) == 1 and dist <= 5 and actor_compat(pid, pred) == 2)
                    ):
                        accept(pid, mid, path, pred, "1A-ext")

        # Tier 1B-run: Within-chapter unique sequential base offset matching >=2 performances.
        chap_p4s = {ch: {str(v)[:4] for v in vals} for ch, vals in chap_p7s.items()}
        chap_bounds = {ch: (min(vals) - 60, max(vals) + 60) for ch, vals in chap_p7s.items() if vals}
        for mid, perfs in sorted(unanchored_perfs.items()):
            ch = self.mission_chapters.get(mid)
            if not ch or ch not in chap_bounds:
                continue
            rem = [(pid, path) for pid, path in perfs if pid not in assigned]
            if len(rem) < 2:
                continue
            lo, hi = chap_bounds[ch]
            p4s = chap_p4s[ch]
            avail_p7 = {p7 for p7 in pool_p7 if p7[:4] in p4s and lo <= int(p7) <= hi and p7_allowed(mid, p7)}
            base_votes: dict[int, list[tuple[str, str, str, int]]] = defaultdict(list)
            for pid, path in rem:
                slot = int(pid[-2:])
                for p7 in avail_p7:
                    compat = actor_compat(pid, p7)
                    if compat >= 1:
                        base_votes[int(p7) - slot].append((pid, path, p7, compat))
            good_bases: list[list[tuple[str, str, str, int]]] = []
            for base, hits in base_votes.items():
                if len(hits) >= 2 and (any(c == 2 for _, _, _, c in hits) or len(hits) >= 3):
                    contradictions = sum(
                        1 for pid, _ in rem
                        if (pred := str(base + int(pid[-2:]))) in avail_p7 and actor_compat(pid, pred) < 0
                    )
                    if contradictions == 0:
                        good_bases.append(hits)
            if len(good_bases) == 1:
                for pid, path, p7, _ in good_bases[0]:
                    if pid not in assigned and p7 in pool_p7 and p7 not in used_p7:
                        accept(pid, mid, path, p7, "1B-run")

        # Tier 1B-uniq: Within-chapter bidirectional unique exact ActorList hash match.
        by_ch: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
        for mid, perfs in sorted(unanchored_perfs.items()):
            ch = self.mission_chapters.get(mid)
            if not ch or ch not in chap_bounds:
                continue
            for pid, path in perfs:
                if pid not in assigned:
                    by_ch[ch].append((pid, path, mid))
        for ch, items in sorted(by_ch.items()):
            lo, hi = chap_bounds[ch]
            p4s = chap_p4s[ch]
            avail_p7 = [p7 for p7 in sorted(pool_p7) if p7[:4] in p4s and lo <= int(p7) <= hi]
            for pid, path, mid in items:
                cands = [p7 for p7 in avail_p7 if p7 not in used_p7 and p7_allowed(mid, p7) and actor_compat(pid, p7) >= 1]
                if len(cands) == 1 and actor_compat(pid, cands[0]) == 2:
                    pred = cands[0]
                    others = [op for op, _, omid in items if op != pid and p7_allowed(omid, pred) and actor_compat(op, pred) >= 1]
                    if not others:
                        accept(pid, mid, path, pred, "1B-uniq")

    def build_source_quality_audit(self) -> dict:
        """Summarize build-time source consistency checks for info persistence."""
        timeline_by_mission: dict[str, list[str]] = defaultdict(list)
        for script, mid in sorted(self.play_timeline_scripts.items()):
            timeline_by_mission[mid].append(script)
        line_counts = dict(self.conn.execute("SELECT mission_id, count(*) FROM lines GROUP BY mission_id"))
        db_missions = {
            row["id"]: dict(row)
            for row in self.conn.execute("SELECT id, name, world, type, version FROM missions")
        }
        zero_line_timelines = []
        for mid, scripts in sorted(timeline_by_mission.items()):
            mission = db_missions.get(mid, self.missions.get(mid, {}))
            if mission.get("type") in NARRATIVE_TYPES and line_counts.get(mid, 0) == 0:
                zero_line_timelines.append({
                    "id": mid,
                    "name": mission.get("name", ""),
                    "world": mission.get("world", ""),
                    "type": mission.get("type", ""),
                    "version": mission.get("version", ""),
                    "scripts": scripts[:10],
                })
        unused_story_p7_counts: dict[str, int] = defaultdict(int)
        for sid in self.sentences:
            if sid not in self.used_sentences and len(sid) == 9 and sid.isdigit() and sid[0] in ("1", "2"):
                p7 = sid[:7]
                if p7 != "1000000":
                    unused_story_p7_counts[p7] += 1
        significant_unlinked = sorted(
            ((p7, cnt) for p7, cnt in unused_story_p7_counts.items() if cnt >= 3),
            key=lambda item: (-item[1], item[0]),
        )
        imported_captions = self.conn.execute("SELECT count(*) FROM lines WHERE kind='caption'").fetchone()[0]
        return {
            "audit_version": 1,
            "zero_line_timeline_missions": zero_line_timelines,
            "unlinked_story_p7_groups": len(significant_unlinked),
            "unlinked_story_p7_lines": sum(cnt for _, cnt in significant_unlinked),
            "unlinked_story_p7_samples": [{"p7": p7, "lines": cnt} for p7, cnt in significant_unlinked[:20]],
            "world_conflict_count": len(self.world_audit_conflicts),
            "world_conflict_samples": self.world_audit_conflicts[:20],
            "timeline_recovery_tiers": dict(sorted(self.timeline_recovery_tiers.items())),
            "caption_stats": {**self.caption_stats, "imported_caption_lines": imported_captions},
            "caption_issues": self.caption_issues,
        }

    def import_verified_scenes(self) -> None:
        for mission_id, script, sentence_ids in VERIFIED_SCENES:
            ids = [str(identifier) for identifier in sentence_ids]
            if mission_id not in self.missions or not all(identifier in self.sentences for identifier in ids):
                continue
            # Leave explicit associations in newer exports intact, including partial scenes.
            placeholders = ",".join("?" for _ in ids)
            if self.conn.execute(
                f"SELECT 1 FROM lines WHERE sentence_id IN ({placeholders}) LIMIT 1", ids
            ).fetchone():
                continue
            lines = [
                self.make_line(identifier, mission_id, script, 0, position, "", "dialogue")
                for position, identifier in enumerate(ids)
            ]
            self.save_lines(lines)

    def import_verified_messages(self) -> None:
        for mission_id, script, section_id in VERIFIED_MISSION_MESSAGES:
            if mission_id not in self.missions or section_id not in self.message_items:
                continue
            if self.conn.execute("SELECT 1 FROM lines WHERE script=? LIMIT 1", (script,)).fetchone():
                continue
            self.emit_message_section(section_id, mission_id, script, base_sequence=0)

    def apply_verified_edges(self) -> None:
        """Persist reviewed cross-script, exhausted, and loop-return edges when their endpoints exist."""
        scripts = {row[0] for row in self.conn.execute("SELECT DISTINCT script FROM lines")}
        script_nodes: dict[str, set[str]] = defaultdict(set)
        for sc, br, seq in self.conn.execute("SELECT DISTINCT script, branch, sequence FROM lines"):
            script_nodes[sc].add(br or f"sequence:{seq}")
        for sc, src, tgt in self.conn.execute("SELECT DISTINCT script, source, target FROM edges"):
            script_nodes[sc].add(src)
            script_nodes[sc].add(tgt)
        for src_script, src_node, dst_script in VERIFIED_CROSS_SCRIPT_EDGES:
            if src_script in scripts and dst_script in scripts and src_node in script_nodes.get(src_script, ()):
                self.conn.execute(
                    "INSERT INTO edges VALUES(?,?,?,?)",
                    (src_script, src_node, dst_script, "cross_script"),
                )
        for script, src_node, dst_node in VERIFIED_EXHAUSTED_EDGES:
            nodes = script_nodes.get(script, set())
            if script in scripts and src_node in nodes and dst_node in nodes:
                self.conn.execute(
                    "INSERT INTO edges VALUES(?,?,?,?)",
                    (script, src_node, dst_node, "exhausted"),
                )
        for script, src_node, dst_node in VERIFIED_LOOP_RETURN_EDGES:
            nodes = script_nodes.get(script, set())
            if script in scripts and src_node in nodes and dst_node in nodes:
                self.conn.execute(
                    "INSERT INTO edges VALUES(?,?,?,?)",
                    (script, src_node, dst_node, "loop_return"),
                )

    def save_recalls(self) -> None:
        for row in read_records(self.root / "ExcelOutput/PerformanceRecallData.json"):
            performance_id = str(row.get("PerformanceID", ""))
            # Unlock conditions alone do not prove that the recalled scene belongs to a mission.
            for mission_id in sorted(self.referenced_performance.get(performance_id, set())):
                self.conn.execute("INSERT OR IGNORE INTO recalls VALUES(?,?,?,?,0)", (
                    f"{row['ID']}:{mission_id}", mission_id, normalize_text(self.resolve(row.get("Name"))), performance_id,
                ))


def source_root(source: Path | str) -> Path:
    """Resolve one raw snapshot, including the wrapper directory in GitHub ZIPs."""
    source = Path(source).resolve()
    def has_textmap(path: Path) -> bool:
        return any((path / "TextMap" / name).is_file() for name in ("TextMapCHS.json", "TextMapMainCHS.json"))
    if not has_textmap(source):
        candidates = [child for child in source.iterdir() if child.is_dir() and has_textmap(child)] if source.is_dir() else []
        if len(candidates) == 1:
            source = candidates[0]
        else:
            raise ValueError("请选择包含 TextMap、ExcelOutput、Story 和 Config 的数据目录")
    for name in ("TalkSentenceConfig.json", "MainMission.json"):
        if not (source / "ExcelOutput" / name).is_file():
            raise ValueError(f"数据缺少 {name}")
    return source


def source_scripts(source: Path) -> list[Path]:
    scripts = {path for pattern in SCRIPT_PATTERNS for path in source.glob(pattern)}
    scripts.update(source / rel for rel in BATTLE_CAPTIONS if (source / rel).is_file())
    scripts.update(path for stage in VERIFIED_BATTLE_OWNERS for path in
                   source.glob(f"Story/BattlePerformance/{stage}/BattlePerform*.json"))
    return sorted(path for path in scripts if not path.name.endswith((".layout.json", ".partial.json")))


def import_data(source: Path, output: Path, progress: Callable[[dict], None] | None = None,
                *, baseline: Path | None = None) -> dict:
    source, output = source_root(source), Path(output).resolve()
    if output.exists():
        raise ValueError("输出数据库已存在，请使用新的暂存路径")
    output.parent.mkdir(parents=True, exist_ok=True)

    def report(phase: str, done: int, total: int, message: str) -> None:
        if progress:
            progress({"phase": phase, "done": done, "total": total, "message": message})

    conn = open_db(output, readonly=False)
    try:
        create_schema(conn)
        builder = DatasetBuilder(source, conn, baseline)
        report("metadata", 0, 1, "读取中文文字和任务资料")
        builder.load_metadata()
        conn.commit()
        files = source_scripts(source)
        if not files:
            raise ValueError("数据目录中没有找到任务剧情脚本")
        files = sorted(
            files,
            key=lambda p: (
                p.name.startswith("Mission_") and p.relative_to(source).parts[:3] == ("Config", "Level", "Mission"),
                p.as_posix(),
            ),
        )
        for index, path in enumerate(files, 1):
            builder.process_file(path)
            if index % 200 == 0 or index == len(files):
                conn.commit()
                report("scripts", index, len(files), f"已解析 {index} / {len(files)} 个剧情脚本")
        direct_lines = builder.line_count
        builder.import_verified_scenes()
        builder.import_verified_messages()
        verified_scene_lines = builder.line_count - direct_lines
        builder.import_timeline_sentences()
        builder.import_reviewed_clips()
        builder.apply_verified_edges()
        timeline_recovered_lines = builder.line_count - direct_lines - verified_scene_lines
        if builder.line_count == 0:
            raise ValueError("没有解析出任何剧情台词，请检查文字映射、任务表和脚本格式")
        conn.commit()
        report("unlinked", 0, 1, "统计未关联文字及整理回顾候选")
        unlinked_sentence_count = len(set(builder.sentences) - builder.used_sentences - {sid for _, sid in builder.voice_lines})
        builder.save_recalls()
        from .version_metadata import apply_versions
        verified_versions = apply_versions(conn)
        builder.apply_contextual_script_owners()
        source_quality_audit = builder.build_source_quality_audit()
        stats = {
            "missions": conn.execute("SELECT count(*) FROM missions").fetchone()[0],
            "lines": builder.line_count, "chunks": builder.chunk_count,
            "characters": conn.execute("SELECT count(DISTINCT speaker) FROM lines WHERE speaker!=''").fetchone()[0],
            "scripts": len(files), "source": source.name, "source_kind": "user-imported snapshot",
            "imported_at": datetime.now(timezone.utc).isoformat(),
            "unresolved_sentences": builder.unresolved_sentences,
            "schema_version": SCHEMA_VERSION,
            "importer_version": IMPORTER_VERSION,
            "verified_scene_lines": verified_scene_lines,
            "timeline_recovered_lines": timeline_recovered_lines,
            "timeline_conflicts": builder.timeline_conflicts,
            "script_ownership_conflicts": builder.ownership_conflicts,
            "contextual_script_owners": builder.contextual_script_owners,
            "reviewed_scene_contexts": builder.reviewed_scene_contexts,
            "unverified_timeline_groups": builder.unverified_timeline_groups,
            "preserved_embedding_inputs": builder.preserved_embedding_inputs,
            "excluded_unlinked_sentences": unlinked_sentence_count,
            "verified_versions": verified_versions,
            "source_quality_audit": source_quality_audit,
        }
        stats.update(story_counts(conn))
        conn.executemany("INSERT INTO info(key,value) VALUES(?,?)", [(key, json.dumps(value, ensure_ascii=False)) for key, value in stats.items()])
        report("order", 0, 1, "根据任务流程整理跨脚本顺序")
        apply_mission_script_orders(source, conn, voice_sentences=builder.voice_sentences)
        conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('optimize')")
        conn.commit()
        conn.execute("ANALYZE")
        conn.commit()
        report("complete", 1, 1, "剧情数据库已生成")
        return stats
    finally:
        conn.close()


def story_counts(conn: sqlite3.Connection) -> dict:
    counts = {}
    for table in ("lines", "chunks"):
        total, unlinked = conn.execute(f"SELECT count(*),coalesce(sum(script='unlinked' OR mission_id='unlinked'),0) FROM {table}").fetchone()
        counts[f"narrative_{table}"] = total - unlinked
        counts[f"unlinked_{table}"] = unlinked
    return counts


def version_sort_key(version: str) -> tuple[int, int]:
    parts = re.findall(r"\d+", str(version or ""))
    if len(parts) >= 2:
        return (int(parts[0]), int(parts[1]))
    if len(parts) == 1:
        return (int(parts[0]), 0)
    return (0, 0)


_STORY_WHERE = "EXISTS(SELECT 1 FROM chunks c WHERE c.mission_id=m.id AND c.script!='unlinked' AND c.mission_id!='unlinked')"


@lru_cache(maxsize=4)
def _catalog_summary(path: str, mtime_ns: int, size: int) -> dict:
    with open_db(path) as conn:
        worlds = sorted(row[0] for row in conn.execute(f"SELECT DISTINCT m.world FROM missions m WHERE m.world!='' AND {_STORY_WHERE}"))
        types = sorted(row[0] for row in conn.execute(f"SELECT DISTINCT m.type FROM missions m WHERE m.type!='' AND {_STORY_WHERE}"))
        versions = sorted(
            (row[0] for row in conn.execute(f"SELECT DISTINCT m.version FROM missions m WHERE m.version!='' AND {_STORY_WHERE}")),
            key=version_sort_key,
            reverse=True,
        )
    speakers = _speaker_counts(path, mtime_ns, size)
    return {
        "worlds": worlds, "versions": versions, "types": types,
        "characters": [name for name, _ in speakers[:400]], "total_characters": len(speakers),
    }


def get_catalog(path: Path | str, *, full: bool = True) -> dict:
    target = Path(path).resolve()
    stat = target.stat()
    summary = _catalog_summary(str(target), stat.st_mtime_ns, stat.st_size)
    result = {key: value.copy() if isinstance(value, list) else value for key, value in summary.items()}
    if full:
        with open_db(target) as conn:
            info = {row["key"]: json.loads(row["value"]) for row in conn.execute("SELECT * FROM info")}
            info.update(story_counts(conn))
            result["stats"] = info
            result["missions"] = [dict(row) for row in conn.execute(f"SELECT m.* FROM missions m WHERE {_STORY_WHERE} ORDER BY m.id")]
    return result


@lru_cache(maxsize=4)
def _speaker_counts(resolved_path: str, mtime_ns: int, size: int) -> tuple[tuple[str, int], ...]:
    with open_db(resolved_path) as conn:
        return tuple(
            (row[0], row[1])
            for row in conn.execute(
                "SELECT speaker, count(*) AS cnt FROM lines "
                "WHERE script!='unlinked' AND mission_id!='unlinked' AND speaker!='' "
                "GROUP BY speaker ORDER BY cnt DESC, speaker ASC"
            )
        )


def search_characters(path: Path | str, query: str = "", limit: int = 50) -> list[str]:
    target = Path(path).resolve()
    stat = target.stat()
    counts = _speaker_counts(str(target), stat.st_mtime_ns, stat.st_size)
    limit = max(1, min(limit, 200))
    cleaned = normalize_text(query)
    if not cleaned:
        return [speaker for speaker, _ in counts[:limit]]
    from .search import ALIASES
    direct = cleaned.lower()
    alias_terms: list[str] = []
    if canonical := ALIASES.get(cleaned):
        cand = canonical.lower()
        if cand != direct and cand not in alias_terms:
            alias_terms.append(cand)
    if len(cleaned) >= 2:
        for alias, target_name in ALIASES.items():
            if cleaned in alias:
                cand = target_name.lower()
                if cand != direct and cand not in alias_terms:
                    alias_terms.append(cand)
    matches: list[tuple[int, int, str]] = []
    for speaker, cnt in counts:
        lower = speaker.lower()
        tier: int | None = None
        if lower == direct:
            tier = 0
        elif lower.startswith(direct):
            tier = 1
        elif direct in lower:
            tier = 2
        elif any(lower == term for term in alias_terms):
            tier = 3
        elif any(lower.startswith(term) or term in lower for term in alias_terms):
            tier = 4
        if tier is not None:
            matches.append((tier, -cnt, speaker))
    matches.sort()
    return [speaker for _, _, speaker in matches[:limit]]


def _script_trailing_num(script: str) -> int | None:
    stem = str(script).split("::timeline-")[0].rsplit("/", 1)[-1].split(".")[0]
    nums = re.findall(r"\d+", stem)
    return int(nums[-1]) if nums else None


def _script_sort_key(row: dict) -> tuple:
    script = row.get("script", "")
    trailing = _script_trailing_num(script)
    supplemental = script.startswith(("Verified/", "Recovered/", "Story/BattlePerformance/"))
    order = VERIFIED_SCENE_ORDER.get(script, trailing if trailing is not None else 0)
    return (supplemental, order, script, row.get("sequence", 0), row.get("position", 0))


def _load_mission_script_order(conn: sqlite3.Connection, mission_id: str) -> dict[str, tuple[float, str]]:
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='script_order'"
    ).fetchone()
    if not has_table:
        return {}
    return {
        row["script"]: (float(row["rank"]), row["source"])
        for row in conn.execute("SELECT script, rank, source FROM script_order WHERE mission_id=?", (mission_id,))
    }


def performance_script_id(script: str) -> str:
    match = re.fullmatch(
        r"(?:Config/Level/Mission/\d+/Act/Act|Story/Mission/\d+/Story|Story/Discussion/Mission/\d+/DS)(\d+)\.json",
        script,
    )
    return match[1] if match else ""


def _collapse_mirrored_scripts(lines: list[dict], ordered_scripts: set[str] | None = None) -> tuple[list[dict], dict[str, str]]:
    performances: dict[str, dict[str, list[dict]]] = {}
    for line in lines:
        script = line["script"]
        if performance := performance_script_id(script):
            performances.setdefault(performance, {}).setdefault(script, []).append(line)

    def signature(line: dict) -> tuple:
        return tuple(line[field] for field in ("sentence_id", "speaker", "text", "kind", "trigger"))

    aliases: dict[str, str] = {}
    for scripts in performances.values():
        act_scripts = [lines for name, lines in scripts.items() if name.startswith("Config/")]
        if len(act_scripts) != 1:
            continue
        act = act_scripts[0]
        positions = {signature(line): index for index, line in enumerate(act)}
        if len(positions) != len(act):
            continue
        for story_script, story in scripts.items():
            if not story_script.startswith("Story/"):
                continue
            matches = [positions.get(signature(line), -1) for line in story]
            if -1 in matches or len(set(matches)) != len(matches):
                continue
            if story_script.startswith("Story/Discussion/"):
                # A debate graph can declare its rounds out of order. Collapse it
                # only when the Act covers the same choices and every spoken branch.
                act_choices = {signature(line) for line in act if line["kind"] == "option" and line["trigger"]}
                story_choices = {signature(line) for line in story if line["kind"] == "option" and line["trigger"]}
                if not act_choices or story_choices != act_choices or any(
                    line["kind"] != "option" and line["branch"] != act[index]["branch"]
                    for line, index in zip(story, matches)
                ):
                    continue
            elif any(left >= right for left, right in zip(matches, matches[1:])):
                continue
            aliases.update({line["id"]: act[index]["id"] for line, index in zip(story, matches)})
    surviving = [line for line in lines if line["id"] not in aliases]
    if ordered_scripts:
        by_script: dict[str, list[dict]] = {}
        for line in surviving:
            by_script.setdefault(line["script"], []).append(line)
        for legacy_script, replacements in VERIFIED_SUPERSEDED_SCRIPTS.items():
            legacy_lines = by_script.get(legacy_script)
            if not legacy_lines or not all(rep in by_script for rep in replacements):
                continue
            replacement_by_sid: dict[str, dict] = {}
            for rep in replacements:
                for rep_line in by_script[rep]:
                    replacement_by_sid.setdefault(rep_line["sentence_id"], rep_line)
            if all(line["sentence_id"] in replacement_by_sid for line in legacy_lines):
                for line in legacy_lines:
                    aliases[line["id"]] = replacement_by_sid[line["sentence_id"]]["id"]
        surviving = [line for line in surviving if line["id"] not in aliases]
        by_script = {}
        for line in surviving:
            by_script.setdefault(line["script"], []).append(line)
        ordered_by_sig: dict[tuple[tuple, ...], list[dict]] = {}
        for sc in sorted(ordered_scripts):
            sc_lines = by_script.get(sc, [])
            if len(sc_lines) >= 2:
                sigs = tuple(signature(line) for line in sc_lines)
                if len(set(sigs)) == len(sigs):
                    ordered_by_sig.setdefault(sigs, sc_lines)
        for sc, sc_lines in by_script.items():
            if sc in ordered_scripts or len(sc_lines) < 2:
                continue
            kept = ordered_by_sig.get(tuple(signature(line) for line in sc_lines))
            if kept and all(dup["branch"] == ref["branch"] for dup, ref in zip(sc_lines, kept)):
                aliases.update({dup["id"]: ref["id"] for dup, ref in zip(sc_lines, kept)})
        surviving = [line for line in surviving if line["id"] not in aliases]
    return surviving, aliases


@cache
def _dialogue_origins() -> dict:
    return json.loads(DIALOGUE_ORIGINS.read_text(encoding="utf-8"))


def dialogue_origin(script: str, sentence_id: str) -> dict | None:
    entry = _dialogue_origins().get(script.split("::timeline-", 1)[0])
    if entry and sentence_id in entry["sentence_ids"]:
        return {"title": entry["title"], "origins": entry["origins"]}
    return None


def get_mission(path: Path | str, mission_id: str, line_id: str | None = None,
                script: str | None = None, offset: int = 0, limit: int = 1000) -> dict:
    limit = max(1, min(limit, 1000))
    offset = max(0, offset)
    with open_db(path) as conn:
        mission = conn.execute("SELECT * FROM missions WHERE id=?", (str(mission_id),)).fetchone()
        if not mission:
            raise KeyError(mission_id)
        condition = "mission_id=?"
        args: list = [str(mission_id)]
        if script:
            condition += " AND script=?"
            args.append(script)
        all_lines = [dict(row) for row in conn.execute(f"SELECT * FROM lines WHERE {condition}", args)]
        mission = dict(mission)
        script_ranks = _load_mission_script_order(conn, str(mission_id))
        if any(source.startswith("provisional_") for _, source in script_ranks.values()):
            mission["order_notice"] = "场景顺序暂定，部分选项和分支尚未区分，相邻台词可能来自不同剧情路线。"
        ordered_scripts: set[str] = set()
        optional_scripts: set[str] = set()
        if script_ranks:
            num_to_rank: dict[int, float] = {}
            for sc, (rank, origin) in script_ranks.items():
                if origin != OPTIONAL_SUB_MISSION and (num := _script_trailing_num(sc)) is not None:
                    num_to_rank[num] = min(num_to_rank.get(num, rank), rank)
            rank_prefix: dict[str, tuple[int, float]] = {}
            for sc in {row["script"] for row in all_lines}:
                if sc in script_ranks:
                    rank, origin = script_ranks[sc]
                    if origin == OPTIONAL_SUB_MISSION:
                        rank_prefix[sc] = (2, rank)
                        optional_scripts.add(sc)
                    else:
                        rank_prefix[sc] = (0, rank)
                        ordered_scripts.add(sc)
                elif sc in VERIFIED_SCENE_ORDER:
                    v = VERIFIED_SCENE_ORDER[sc]
                    if int(v) in num_to_rank:
                        rank_prefix[sc] = (0, num_to_rank[int(v)] + (v - int(v)))
                        ordered_scripts.add(sc)
                    else:
                        rank_prefix[sc] = (1, 0.0)
                else:
                    rank_prefix[sc] = (1, 0.0)
            all_lines.sort(key=lambda row: (*rank_prefix.get(row["script"], (1, 0.0)), *_script_sort_key(row)))
        else:
            all_lines.sort(key=_script_sort_key)
        if not script:
            all_lines, aliases = _collapse_mirrored_scripts(all_lines, ordered_scripts)
            line_id = aliases.get(line_id, line_id)
            optional_scripts &= {row["script"] for row in all_lines}
        total = len(all_lines)
        anchor_missing = False
        if line_id:
            for idx, item in enumerate(all_lines):
                if item["id"] == line_id:
                    offset = max(0, idx - limit // 3)
                    break
            else:
                anchor_missing = True
                line_id = None
        lines = all_lines[offset:offset + limit]
        for item in lines:
            if label := VERIFIED_SCENE_LABELS.get(item["script"]):
                item["scene_label"] = label
            if origin := dialogue_origin(item["script"], item["sentence_id"]):
                item["dialogue_origin"] = origin
        scripts = sorted({row["script"] for row in lines})
        edges = []
        if scripts:
            placeholders = ",".join("?" for _ in scripts)
            edges = [dict(row) for row in conn.execute(f"SELECT DISTINCT * FROM edges WHERE script IN ({placeholders})", scripts)]
        return {"mission": mission, "lines": lines, "edges": edges, "anchor_line_id": line_id, "anchor_missing": anchor_missing,
                "recalls": [dict(row) for row in conn.execute("SELECT * FROM recalls WHERE mission_id=?", (str(mission_id),))],
                "scripts": [row[0] for row in conn.execute("SELECT DISTINCT script FROM lines WHERE mission_id=? ORDER BY script", (str(mission_id),))],
                "ordered_scripts": sorted(ordered_scripts), "optional_scripts": sorted(optional_scripts),
                "total": total, "offset": offset, "has_more": offset + len(lines) < total}


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("Usage: python -m backend.data SOURCE OUTPUT")
    def progress_console(event: dict) -> None:
        print(json.dumps(event, ensure_ascii=True), flush=True)
    print(json.dumps(import_data(Path(sys.argv[1]), Path(sys.argv[2]), progress_console), ensure_ascii=True))
