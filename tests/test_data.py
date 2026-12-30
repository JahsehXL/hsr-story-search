import hashlib
import json
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from backend.data import VERIFIED_SCENES, _collapse_mirrored_scripts, get_catalog, get_mission, import_data, normalize_text, open_db, search_characters, search_tokens, xxhash64
from backend.data_maintenance import update_script_order
from backend.search import _extract_content_terms, _score_fields, lexical_search, matching_missions, semantic_context_bonus


BASE_TEXTS = {
    "1": "长日入夜行", "2": "喧哗与骚动", "3": "匹诺康尼", "4": "三月七",
    "10": "欢迎来到星穹列车。", "11": "我选择留下。", "12": "我选择离开。",
    "13": "只有留下才能见到这条分支台词。", "14": "这是未关联台词。", "15": "瓦尔特", "16": "开拓途中，注意休息。",
}


class DataTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "raw"
        self.reset_raw()

    def tearDown(self):
        self.temp.cleanup()

    def reset_raw(self):
        if self.root.exists():
            shutil.rmtree(self.root)
        self.write("TextMap/TextMapCHS.json", BASE_TEXTS)
        self.write("ExcelOutput/MainMission.json", [{"MainMissionID": 1, "Name": {"Hash": 1}, "WorldID": 3, "ChapterID": 2, "Type": "Main"}])
        self.write("ExcelOutput/MissionChapterConfig.json", [{"ID": 2, "ChapterName": {"Hash": 2}}])
        self.write("ExcelOutput/WorldDataConfig.json", [{"ID": 3, "WorldName": {"Hash": 3}}])
        self.write("ExcelOutput/TalkSentenceConfig.json", [
            {"TalkSentenceID": value, "TalkSentenceText": {"Hash": value}, "TextmapTalkSentenceName": {"Hash": 15 if value == 16 else 4}}
            for value in (10, 11, 12, 13, 14, 16)
        ])
        self.write("Config/Level/Mission/1/Act/Act1.json", {"OnStartSequece": [
            {"TaskList": [{"$type": "RPG.GameCore.PlayAndWaitSimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 10}, {"TalkSentenceID": 16}]},
                          {"$type": "RPG.GameCore.PlayOptionTalk", "OptionList": [{"TalkSentenceID": 11, "TriggerCustomString": "stay"}, {"TalkSentenceID": 12, "TriggerCustomString": "leave"}]}]},
            {"TaskList": [{"$type": "RPG.GameCore.WaitCustomString", "CustomString": {"Value": "stay"}},
                          {"$type": "RPG.GameCore.PlayAndWaitSimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 13}]}]},
        ]})

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def add_mission_with_sentences(self, mission_id: int, pairs: list[tuple[int, str]], mtype: str = "Main") -> None:
        missions = json.loads((self.root / "ExcelOutput/MainMission.json").read_text(encoding="utf-8"))
        if not any(m["MainMissionID"] == mission_id for m in missions):
            missions.append({"MainMissionID": mission_id, "Name": {"Hash": 1}, "Type": mtype})
            self.write("ExcelOutput/MainMission.json", missions)
        texts = json.loads((self.root / "TextMap/TextMapCHS.json").read_text(encoding="utf-8"))
        sentences = json.loads((self.root / "ExcelOutput/TalkSentenceConfig.json").read_text(encoding="utf-8"))
        for sid, text in pairs:
            texts[str(sid)] = text
            sentences.append({"TalkSentenceID": sid, "TalkSentenceText": {"Hash": sid}, "TextmapTalkSentenceName": {"Hash": 4}})
        self.write("TextMap/TextMapCHS.json", texts)
        self.write("ExcelOutput/TalkSentenceConfig.json", sentences)

    def simple_perf(self, rel: str, sentence_ids: list[int]) -> None:
        self.write(rel, {"OnStartSequece": [{"TaskList": [{
            "$type": "RPG.GameCore.PlayAndWaitSimpleTalk",
            "SimpleTalkList": [{"TalkSentenceID": sid} for sid in sentence_ids],
        }]}]})

    def test_cross_mission_submissions_keep_search_and_reader_in_the_triggering_mission(self):
        source_id, destination_id = 1098901, 1098902
        sub_id, performance_id, linked_id = 109890103, 109890107, 109890108
        self.add_mission_with_sentences(source_id, [(501, "先调查港口。"), (502, "看看是谁开的门。"), (503, "这是任务图的对白。")])
        self.add_mission_with_sentences(destination_id, [(504, "这是演出关联表的对白。")])
        graph = f"Config/Level/Mission/{source_id}/Mission_{sub_id}.json"
        act = f"Config/Level/Mission/{source_id}/Act/Act{performance_id}.json"
        story = f"Story/Mission/{source_id}/Story{performance_id}.json"
        linked = f"Story/Discussion/Mission/{source_id}/DS{linked_id}.json"

        self.write("Config/SpecialMissionIDPair.json", {"PairList": [
            {"MainMissionID": destination_id, "SubMissionIDList": [sub_id]},
        ]})
        self.write(f"Config/Level/Mission/{destination_id}/MissionInfo_{destination_id}.partial.json", {
            "SubMissionList": [{"ID": sub_id, "MainMissionID": destination_id, "MissionJsonPath": graph}],
        })
        self.write(graph, {"Type": "Mission", "OnStartSequece": [{"TaskList": [
            {"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "C", "PerformanceID": performance_id},
            {"$type": "RPG.GameCore.PlayAndWaitSimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 503}]},
        ]}]})
        self.write("ExcelOutput/PerformanceC.json", [{"PerformanceID": performance_id, "PerformancePath": story}])
        self.write("ExcelOutput/PerformanceDS.json", [{"PerformanceID": linked_id, "PerformancePath": linked}])
        self.write("ExcelOutput/PerformanceSubMissionLink.json", [
            {"SubMissionID": sub_id, "PerformanceType": "DS", "PerformanceID": linked_id},
        ])
        self.simple_perf(act, [501, 502])
        self.simple_perf(story, [502])
        self.simple_perf(linked, [504])

        db = Path(self.temp.name) / "cross-mission.db"
        import_data(self.root, db)
        with open_db(db) as conn:
            owners = {row["script"]: row["mission_id"] for row in conn.execute(
                "SELECT DISTINCT script, mission_id FROM lines WHERE sentence_id IN ('501','502','503','504')"
            )}
        mid = str(destination_id)
        self.assertEqual(owners, dict.fromkeys((graph, act, story, linked), mid))
        hits = lexical_search(db, "看看是谁开的门")
        self.assertTrue(hits)
        for hit in hits:
            self.assertEqual(hit["mission_id"], mid)
            detail = get_mission(db, mid, line_id=hit["line_id"])
            self.assertFalse(detail["anchor_missing"])
            self.assertEqual(sum(line["sentence_id"] == "502" for line in detail["lines"]), 1)
            self.assertIn(act, detail["ordered_scripts"])

    def test_moved_timeline_recovers_bounded_dialogue_when_another_mission_reuses_its_prefix(self):
        asset_mission, owner = 1000201, 1000101
        sub_id, performance_id = 100020103, 100020104
        first, gap, last, reused = 100020401, 100020402, 100020403, 100020404
        self.add_mission_with_sentences(asset_mission, [
            (first, "先来这边。"), (gap, "我马上就到。"), (last, "我们一起走。"), (reused, "我记得这件事。"),
        ])
        self.add_mission_with_sentences(owner, [])
        story = f"Story/Mission/{asset_mission}/Story{performance_id}.json"
        self.write("Config/SpecialMissionIDPair.json", {"PairList": [
            {"MainMissionID": owner, "SubMissionIDList": [sub_id]},
        ]})
        self.write(f"Config/Level/Mission/{asset_mission}/Mission_{sub_id}.json", {
            "Type": "Mission", "OnStartSequece": [{"TaskList": [
                {"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "C", "PerformanceID": performance_id},
            ]}],
        })
        self.write("ExcelOutput/PerformanceC.json", [{"PerformanceID": performance_id, "PerformancePath": story}])
        self.write(story, {"OnStartSequece": [
            {"TaskList": [{"$type": "RPG.GameCore.PlayTimeline", "TimelineName": "opening.playable"}]},
            *[{"TaskList": [
                {"$type": "RPG.GameCore.WaitCustomString", "CustomString": {"Value": f"TalkSentence_{sid}"}},
            ]} for sid in (first, last)],
        ]})
        self.simple_perf(f"Config/Level/Mission/{asset_mission}/Act/Act{asset_mission}09.json", [reused])

        db = Path(self.temp.name) / "moved-timeline.db"
        import_data(self.root, db)
        detail = get_mission(db, str(owner), script=story)
        self.assertEqual([line["sentence_id"] for line in detail["lines"]], list(map(str, (first, gap, last))))

    def test_level_group_ownership_requires_typed_call_and_excludes_shared_npc_dialogue(self):
        old, new = 1098901, 1098902
        first, gap, last = 109890301, 109890302, 109890303
        self.add_mission_with_sentences(old, [
            (601, "把信笺转交给丹恒。"), (602, "这是共享的场景对白。"), (603, "另外一种类型的演出。"),
            (first, "你看看这封信。"), (gap, "信纸上没有落款。"), (last, "我会仔细考虑。"),
        ])
        self.add_mission_with_sentences(new, [(604, "这是后来添加的地图互动。")])
        other_type = f"Story/Mission/{old}/Story109890101.json"
        owned = f"Config/Level/Mission/{old}/Act/Act109890101.json"
        shared = f"Config/Level/Mission/{old}/Act/Act109890102.json"
        timeline = f"Story/Mission/{old}/Story109890103.json"
        later_scene = f"Config/Level/Mission/{new}/Act/Act109890203.json"
        for path, sid in ((owned, 601), (shared, 602), (other_type, 603), (later_scene, 604)):
            self.simple_perf(path, [sid])
        self.write("ExcelOutput/PerformanceE.json", [
            {"PerformanceID": 109890101, "PerformancePath": owned},
            {"PerformanceID": 109890102, "PerformancePath": shared},
            {"PerformanceID": 109890203, "PerformancePath": later_scene},
        ])
        self.write("ExcelOutput/PerformanceC.json", [
            {"PerformanceID": 109890101, "PerformancePath": other_type},
            {"PerformanceID": 109890103, "PerformancePath": timeline},
        ])
        self.write(timeline, {"OnStartSequece": [
            {"TaskList": [{"$type": "RPG.GameCore.PlayTimeline", "TimelineName": "letter.playable"}]},
            *[{"TaskList": [
                {"$type": "RPG.GameCore.WaitCustomString", "CustomString": {"Value": f"TalkSentence_{sid}"}},
            ]} for sid in (first, last)],
        ]})
        graph = "Config/Level/NPCDialogue/example.json"
        shared_graph = "Config/Level/PropDialogue/ambient.json"
        later_graph = "Config/Level/PropDialogue/later.json"
        for path, pid in ((graph, 109890101), (shared_graph, 109890102), (later_graph, 109890203)):
            self.write(path, {"OnStartSequece": [{"TaskList": [
                {"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "E", "PerformanceID": pid},
            ]}]})
        timeline_graph = "Config/Level/NPCDialogue/letter.json"
        self.write(timeline_graph, {"OnStartSequece": [{"TaskList": [
            {"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "C", "PerformanceID": 109890103},
        ]}]})
        location = "Config/LevelOutput/RuntimeGroup/Groups_P10000_F10000002"
        self.write(f"{location}/LevelGroup_P10000_F10000002_G1.json", {
            "Category": "Mission", "OwnerMainMissionID": new,
            "NPCList": [{"Dialog": {"LevelGraph": path}} for path in (graph, shared_graph, timeline_graph)],
        })
        self.write(f"{location}/LevelGroup_P10000_F10000002_G2.json", {
            "Category": "Atmosphere", "PropList": [{"Dialog": {"LevelGraph": shared_graph}}],
        })
        self.write(f"{location}/LevelGroup_P10000_F10000002_G3.json", {
            "Category": "Mission", "OwnerMainMissionID": old, "PropList": [{"Dialog": {"LevelGraph": later_graph}}],
        })
        db = Path(self.temp.name) / "level-group.db"

        def assign_test_versions(conn):
            conn.executemany("UPDATE missions SET version=?,version_status='verified' WHERE id=?",
                             [("1.0", str(old)), ("1.1", str(new))])
            return 2

        with patch("backend.version_metadata.apply_versions", side_effect=assign_test_versions):
            import_data(self.root, db)
        with open_db(db) as conn:
            owners = {row["script"]: row["mission_id"] for row in conn.execute(
                "SELECT script,mission_id FROM lines WHERE sentence_id IN ('601','602','603','604')"
            )}
        self.assertEqual(owners, {owned: str(new), shared: str(old), other_type: str(old), later_scene: str(new)})
        self.assertFalse(lexical_search(db, "把信笺转交给丹恒", filters={"version": "1.0"}))
        hit = lexical_search(db, "把信笺转交给丹恒", filters={"version": "1.1"})[0]
        self.assertEqual(hit["mission_id"], str(new))
        self.assertFalse(get_mission(db, str(new), line_id=hit["line_id"])["anchor_missing"])
        detail = get_mission(db, str(new), script=timeline)
        self.assertEqual([line["sentence_id"] for line in detail["lines"]], list(map(str, (first, gap, last))))

    def test_reviewed_scene_applies_only_to_the_matching_script_revision(self):
        script = "Config/Level/Mission/1/Act/Act1.json"
        path = self.root / script
        metadata = self.root / "reviewed-scenes.json"
        self.write(metadata.name, {"schema_version": 1, "scenes": [{
            "id": "scene-reviewed-location", "name": "经核对的互动场景", "world": "匹诺康尼",
            "version": "2.1", "sources": ["https://example.com/release"], "evidence": "和版本记录相符的对白",
            "scripts": {script: hashlib.sha256(path.read_bytes()).hexdigest()},
        }]})
        verified = Path(self.temp.name) / "verified.db"
        changed = Path(self.temp.name) / "changed.db"
        with patch("backend.data.SCENE_CONTEXTS", metadata):
            import_data(self.root, verified)
            with path.open("ab") as stream:
                stream.write(b"\n")
            import_data(self.root, changed)
        hit = lexical_search(verified, "只有留下才能见到这条分支台词", {"version": "2.1"})[0]
        old_hit = lexical_search(changed, "只有留下才能见到这条分支台词")[0]
        self.assertEqual((hit["mission_id"], hit["line_id"]), ("scene-reviewed-location", old_hit["line_id"]))
        self.assertEqual(old_hit["mission_id"], "1")
        detail = get_mission(verified, hit["mission_id"], line_id=hit["line_id"])
        self.assertFalse(detail["anchor_missing"])
        self.assertEqual(detail["mission"]["version_source"], "https://example.com/release")

    def test_reviewed_scene_attaches_only_to_the_verified_existing_mission(self):
        self.add_mission_with_sentences(2, [])
        script = "Config/Level/Mission/1/Act/Act1.json"
        metadata = self.root / "reviewed-scenes.json"
        self.write(metadata.name, {"schema_version": 1, "scenes": [{
            "id": "scene-reviewed-mission", "name": "长日入夜行", "world": "匹诺康尼",
            "version": "2.1", "target_mission": "2", "sources": ["https://example.com/release"],
            "evidence": "任务内触发的对白",
            "scripts": {script: hashlib.sha256((self.root / script).read_bytes()).hexdigest()},
        }]})

        for target_version, expected_mission in (("2.1", "2"), ("2.0", "1")):
            def apply_versions(conn):
                conn.execute("""UPDATE missions SET version=?, version_status='verified',
                                world='匹诺康尼' WHERE id='2'""", (target_version,))
                return 1

            db = Path(self.temp.name) / f"target-{target_version}.db"
            with patch("backend.data.SCENE_CONTEXTS", metadata), patch("backend.version_metadata.apply_versions", apply_versions):
                import_data(self.root, db)
            hit = lexical_search(db, "只有留下才能见到这条分支台词")[0]
            self.assertEqual(hit["mission_id"], expected_mission)
            self.assertFalse(get_mission(db, expected_mission, line_id=hit["line_id"])["anchor_missing"])

    def test_core_import_search_metadata_and_stable_ids(self):
        first_db = Path(self.temp.name) / "first.db"
        second_db = Path(self.temp.name) / "second.db"
        import_data(self.root, first_db)
        import_data(self.root, second_db)

        with open_db(first_db) as a, open_db(second_db) as b:
            self.assertEqual(list(a.execute("SELECT id FROM lines ORDER BY id")), list(b.execute("SELECT id FROM lines ORDER BY id")))
            for row in a.execute("SELECT text FROM chunks"):
                self.assertFalse("我选择留下" in row[0] and "我选择离开" in row[0])

        mission = get_mission(first_db, "1")
        self.assertEqual((mission["mission"]["name"], mission["mission"]["chapter"], mission["mission"]["world"], mission["mission"]["version_status"]),
                         ("长日入夜行", "喧哗与骚动", "匹诺康尼", "unknown"))
        self.assertTrue(any(edge["target"] == "stay" for edge in mission["edges"]))
        self.assertEqual(lexical_search(first_db, "分支台词")[0]["branch"], "stay")
        self.assertEqual(lexical_search(first_db, "未关联台词"), [])

        for query in ("老杨", "三月", "开拓途中注意休息", "三月七 星穹列车", "老杨 休息", "星穹列车", "欢迎 列车", "长日入夜行"):
            matches = lexical_search(first_db, query)
            self.assertTrue(matches, query)
            self.assertTrue(all(item["match_type"] in {"exact", "keyword"} for item in matches))
        self.assertTrue(lexical_search(first_db, "休息", {"character": "老杨"}))
        scene_hit = lexical_search(first_db, "注意休息", {"character": "三月"}, limit=1)[0]
        self.assertEqual((scene_hit["speaker"], scene_hit["sentence_id"], scene_hit["match_type"]), ("瓦尔特", "16", "exact"))
        self.assertTrue(lexical_search(first_db, "列车", {"character": "三月"}))
        self.assertEqual(lexical_search(first_db, "星穹列午"), [])
        self.assertEqual(lexical_search(first_db, "列车", {"world": "不存在"}), [])
        self.assertTrue(lexical_search(first_db, "列车", {"world": "匹诺康尼"}))
        self.assertEqual(lexical_search(first_db, '" OR * % _'), [])

        catalog = get_catalog(first_db)
        self.assertEqual((catalog["stats"]["unlinked_lines"], catalog["stats"]["excluded_unlinked_sentences"], catalog["stats"]["narrative_lines"]), (0, 1, 5))
        self.assertNotIn("unlinked", [m["id"] for m in catalog["missions"]])
        opt_hit = lexical_search(first_db, "我选择离开")[0]
        self.assertEqual((opt_hit["kind"], opt_hit["matched_field"], opt_hit["text"]), ("option", "text", "我选择离开。"))
        self.assertEqual(lexical_search(first_db, "长日入夜行")[0]["matched_field"], "mission")
        self.assertEqual((lexical_search(first_db, "老杨")[0]["matched_field"], lexical_search(first_db, "老杨")[0]["text"]), ("speaker", "开拓途中,注意休息。"))

        with open_db(first_db, readonly=False) as conn:
            conn.execute("INSERT INTO missions(id,name,chapter,world,type) VALUES('unlinked','尚未关联的台词','','','待关联')")
            conn.execute("INSERT INTO chunks(stable_id,mission_id,script,sequence,branch,text,input_text,content_hash,line_ids) VALUES('legacy','unlinked','unlinked',0,'','未关联台词','未关联台词','legacy','[]')")
            conn.execute("""INSERT INTO lines SELECT 'intro',mission_id,script,sequence,-1,'999',speaker,'无关的开场白',
                            '无关的开场白',kind,branch,trigger,chunk_id FROM lines WHERE sentence_id='10'""")
            conn.execute("UPDATE missions SET world='星穹列车' WHERE id='1'")
            conn.execute("UPDATE chunks SET input_text='星穹列车 ' || input_text")
            conn.execute("DELETE FROM chunks_fts")
            for row in conn.execute("SELECT id,input_text FROM chunks"):
                conn.execute("INSERT INTO chunks_fts(rowid,terms) VALUES(?,?)", (row["id"], search_tokens(row["input_text"])))
        self.assertEqual(lexical_search(first_db, "", {"mission_id": "unlinked"}), [])
        self.assertEqual(lexical_search(first_db, "星穹列车 休息")[0]["text"], "欢迎来到星穹列车。")

    def test_metadata_fill_preserves_embedding_inputs(self):
        self.write("ExcelOutput/MainMission.json", [{"MainMissionID": 1, "Type": "Main"}])
        baseline = Path(self.temp.name) / "without-metadata.db"
        import_data(self.root, baseline)
        with open_db(baseline, readonly=False) as conn:
            conn.execute("INSERT INTO info VALUES('embedding','{}')")
            original = conn.execute("SELECT input_text,content_hash FROM chunks ORDER BY id").fetchall()
            self.assertTrue(original[0]["input_text"].startswith("任务 1\n"))
        self.write("ExcelOutput/MainMission.json", [{"MainMissionID": 1, "Name": {"Hash": 1}, "WorldID": 3, "ChapterID": 2, "Type": "Main"}])
        candidate = Path(self.temp.name) / "new-metadata.db"
        self.assertEqual(import_data(self.root, candidate, baseline=baseline)["preserved_embedding_inputs"], len(original))
        with open_db(candidate) as conn:
            self.assertEqual(original, conn.execute("SELECT input_text,content_hash FROM chunks ORDER BY id").fetchall())

    def test_changed_content_invalidates_embeddings_and_links_verified_scenes(self):
        first_db = Path(self.temp.name) / "original.db"
        import_data(self.root, first_db)
        self.write("ExcelOutput/MainMission.json", [
            {"MainMissionID": 1, "Name": {"Hash": 3}, "Type": "Main"},
            {"MainMissionID": 1054701, "Name": {"Hash": 200}, "WorldID": 3, "ChapterID": 2, "Type": "Main"},
            {"MainMissionID": int(VERIFIED_SCENES[0][0]), "Name": {"Hash": 1}, "Type": "Main"},
        ])
        with open_db(first_db, readonly=False) as conn:
            conn.execute("INSERT OR IGNORE INTO info VALUES('embedding','{}')")
        texts = json.loads((self.root / "TextMap/TextMapCHS.json").read_text(encoding="utf-8"))
        texts.update({
            "11": "你是幕后黑手吧。", "13": "噫，别再说了！在恐怖片里，出现的这人肯定是幕后黑手。",
            "200": "世界图像的时代", "201": "星期日", "202": "知更鸟",
            "203": "我们关于笼中鸟的争论该结束了。", "204": "这只星穹列车上的小鸟终于飞起来了。", "205": "丹恒……",
        })
        mission_id, v_script, v_sids = VERIFIED_SCENES[0]
        texts.update({str(sid): f"演出对白 {idx}" for idx, sid in enumerate(v_sids)})
        texts["201110601"] = "喂，丹恒，快把你隐藏的力量用出来呀！"
        texts["201110602"] = "…你先吧。"
        self.write("TextMap/TextMapCHS.json", texts)
        sentences = json.loads((self.root / "ExcelOutput/TalkSentenceConfig.json").read_text(encoding="utf-8"))
        sentences.extend([
            {"TalkSentenceID": 157010101, "TalkSentenceText": {"Hash": 203}, "TextmapTalkSentenceName": {"Hash": 201}},
            {"TalkSentenceID": 157010102, "TalkSentenceText": {"Hash": 204}, "TextmapTalkSentenceName": {"Hash": 202}},
            {"TalkSentenceID": 157010103, "TalkSentenceText": {"Hash": 205}, "TextmapTalkSentenceName": {"Hash": 4}},
            *[{"TalkSentenceID": sid, "TalkSentenceText": {"Hash": sid}, "TextmapTalkSentenceName": {"Hash": 15 if sid == 201110602 else 4}}
              for sid in v_sids],
        ])
        self.write("ExcelOutput/TalkSentenceConfig.json", sentences)
        self.simple_perf("Story/Mission/1054701/Story105470101.json", [157010101, 157010102])
        self.simple_perf("Story/Mission/1054701/Story105470102.json", [157010103])
        rich_db = Path(self.temp.name) / "rich.db"
        stats = import_data(self.root, rich_db, baseline=first_db)
        self.assertEqual((stats["preserved_embedding_inputs"], stats["verified_scene_lines"]), (0, len(v_sids)))
        with open_db(rich_db, readonly=False) as conn:
            conn.execute("UPDATE missions SET version='1.0' WHERE id='1'")
            conn.execute("UPDATE missions SET version='4.7' WHERE id='1054701'")
        self.assertEqual(get_catalog(rich_db)["versions"], ["4.7", "1.0"])
        self.assertEqual([item["version"] for item in lexical_search(rich_db, "星穹列车")], ["4.7", "1.0"])
        self.assertEqual(lexical_search(rich_db, "", {"version": "4.7"})[0]["mission_id"], "1054701")
        self.assertEqual(lexical_search(rich_db, "星期日和知更鸟关于笼中鸟的争论")[0]["mission_id"], "1054701")
        for q in (
            "三月七给丹恒说用出隐藏实力",
            "三月七 丹恒 隐藏实力",
        ):
            v_hit = lexical_search(rich_db, q)[0]
            self.assertEqual((v_hit["mission_id"], v_hit["script"], v_hit["sentence_id"]), (mission_id, v_script, "201110601"), q)
        self.assertFalse(any(item["sentence_id"] == "157010103" for item in lexical_search(rich_db, "三月七给丹恒说用出隐藏实力")))
        v_detail = get_mission(rich_db, mission_id, line_id=v_hit["line_id"])
        found = next(i for i, line in enumerate(v_detail["lines"]) if line["id"] == v_hit["line_id"])
        self.assertEqual(v_detail["lines"][found + 1]["text"], texts["201110602"])

    def test_text_cleanup_and_description_scoring(self):
        self.assertEqual(normalize_text("<报社总部的传社玉玺>"), "<报社总部的传社玉玺>")
        self.assertEqual(normalize_text("<color=#fff>{M#他说}{F#她说}</color>"), "他说 她说")
        self.assertEqual(set(_extract_content_terms("卡芙卡在空间站唤醒开拓者")), {"卡芙卡", "空间站", "开拓者", "唤醒"})
        self.assertEqual(set(_extract_content_terms("大黑塔与黑塔讨论空间站")), {"大黑塔", "黑塔", "空间站"})
        self.assertEqual(set(_extract_content_terms("星期日和知更鸟关于谐乐鸽笼子的对话")), {"星期日", "知更鸟", "谐乐", "鸽笼", "笼子"})
        self.assertEqual(set(_extract_content_terms("三月七给丹恒说用出隐藏实力")), {"三月七", "丹恒", "隐藏", "实力"})
        self.assertEqual(set(_extract_content_terms("三月七给丹恒说隐藏实力")), {"三月七", "丹恒", "隐藏", "实力"})
        self.assertEqual(set(_extract_content_terms("丹恒与景元在幽囚狱交谈")), {"丹恒", "景元", "幽囚狱"})
        self.assertEqual(_score_fields("三月七给丹恒说用出隐藏实力", {"text": "丹恒……", "speaker": "三月七"})[0], 0.0)
        consecutive_lines = {"text": "演出告一段落。\n被贪饕咬掉的脑袋。"}
        self.assertNotEqual(_score_fields("告一段落被贪饕", consecutive_lines)[1], "exact")
        self.assertEqual(_score_fields("被贪饕，咬掉", consecutive_lines)[1], "exact")

        terms = _extract_content_terms("卡芙卡在空间站唤醒开拓者")
        direct = semantic_context_bonus(terms, "卡芙卡：这儿？一个空间站，不重要。", {"world": "空间站「黑塔」"}, {"卡芙卡"})
        mention = semantic_context_bonus(terms, "开拓者：我记得卡芙卡在空间站唤醒我。", {"world": "翁法罗斯"}, {"开拓者"})
        self.assertGreater(direct, mention)
        self.assertAlmostEqual(semantic_context_bonus(terms, "唤醒", {}, set()), 0.025)
        self.assertEqual(semantic_context_bonus([], "", {}, set()), 0.0)
        unrelated = {"text": "我记得自己在空间站被唤醒。", "speaker": "开拓者"}
        self.assertEqual(_score_fields("卡芙卡在空间站唤醒开拓者", unrelated)[0], 0.0)
        self.assertGreater(_score_fields("卡芙卡在空间站唤醒开拓者", {**unrelated, "speaker": "卡芙卡"})[0], 0.0)
        hidden_terms = _extract_content_terms("三月七给丹恒说用出隐藏实力")
        self.assertGreater(
            semantic_context_bonus(hidden_terms, "三月七：喂，丹恒，快把你隐藏的力量用出来呀！", {}, {"三月七", "丹恒"}),
            semantic_context_bonus(hidden_terms, "三月七：医生说丹恒被带走了，赢了才能证明我的实力。", {}, {"三月七"}),
        )

    def test_mirrored_scripts_captions_and_references(self):
        mirror = "Story/Mission/1/Story1.json"
        self.simple_perf(mirror, [10])
        self.simple_perf("Config/Level/Mission/1/Act/Act2.json", [10, 16])
        different = "Story/Mission/1/Story2.json"
        self.simple_perf(different, [10, 13])

        records = json.loads((self.root / "ExcelOutput/TalkSentenceConfig.json").read_text(encoding="utf-8"))
        records.append({"TalkSentenceID": 99, "TalkSentenceText": {"Hash": 99}})
        self.write("ExcelOutput/TalkSentenceConfig.json", records)
        self.write("Story/Discussion/Mission/1/DS1.json", {"OnStartSequece": [
            {"TaskList": [{"$type": "RPG.GameCore.TriggerCustomString", "CustomString": {"Value": "TalkSentence_14"}},
                          {"$type": "RPG.GameCore.PlaySimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 99}, {"TalkSentenceID": 16}]},
                          {"$type": "RPG.GameCore.WaitSimpleTalkFinish"}]},
        ]})
        self.write("Story/Mission/1/transition.json", {"OnStartSequece": [{"TaskList": [
            {"$type": "RPG.GameCore.PerformanceTransition", "TalkSentenceID": 14, "TextEnabled": True},
            {"$type": "RPG.GameCore.PerformanceTransition", "TalkSentenceID": 13, "TextEnabled": False},
        ]}]})
        self.add_mission_with_sentences(1, [(17, "独立过渡后对白")])
        self.write("Config/Level/Mission/1/Mission_101.json", {"OnStartSequece": [
            {"TaskList": [
                {"$type": "RPG.GameCore.PlayScreenTransfer", "TextEnabled": True, "TalkSentenceID": 10},
                {"$type": "RPG.GameCore.TriggerCustomString", "CustomString": {"Value": "caption"}},
                {"$type": "RPG.GameCore.WaitCustomString", "CustomString": {"Value": "caption_done"}},
                {"$type": "RPG.GameCore.PlayMissionTalk", "SimpleTalkList": [{"TalkSentenceID": 17}]},
            ]},
            {"TaskList": [
                {"$type": "RPG.GameCore.WaitCustomString", "CustomString": {"Value": "caption"}},
                {"$type": "RPG.GameCore.PerformanceTransition", "TextEnabled": True, "TalkSentenceID": 14},
                {"$type": "RPG.GameCore.TriggerCustomString", "CustomString": {"Value": "caption_done"}},
            ]},
        ]})

        before = Path(self.temp.name) / "before.db"
        import_data(self.root, before)
        texts = json.loads((self.root / "TextMap/TextMapCHS.json").read_text(encoding="utf-8"))
        texts["99"] = "新恢复的文字"
        self.write("TextMap/TextMapCHS.json", texts)
        after = Path(self.temp.name) / "after.db"
        import_data(self.root, after)

        legacy_line = get_mission(after, "1", script=mirror)["lines"][0]
        detail = get_mission(after, "1")
        self.assertFalse(any(line["script"] == mirror for line in detail["lines"]))
        self.assertEqual([line["sentence_id"] for line in detail["lines"] if line["script"] == different], ["10", "13"])
        anchor = get_mission(after, "1", line_id=legacy_line["id"], limit=1)
        self.assertEqual((anchor["lines"][0]["id"], anchor["lines"][0]["script"]), (anchor["anchor_line_id"], "Config/Level/Mission/1/Act/Act1.json"))
        self.assertEqual([line["sentence_id"] for line in get_mission(after, "1", script="Story/Mission/1/transition.json")["lines"]], ["14"])
        self.assertEqual([(l["sequence"], l["sentence_id"]) for l in get_mission(after, "1", script="Config/Level/Mission/1/Mission_101.json")["lines"]],
                         [(0, "10"), (0, "14"), (0, "17")])
        with open_db(before) as first, open_db(after) as second:
            sql = "SELECT id FROM lines WHERE script='Story/Discussion/Mission/1/DS1.json' AND sentence_id='16'"
            self.assertEqual(first.execute(sql).fetchone()[0], second.execute(sql).fetchone()[0])
            self.assertTrue(second.execute("SELECT 1 FROM lines WHERE sentence_id='14' AND kind='reference'").fetchone())

    def test_containers_mission_dedup_and_alt_branches(self):
        self.add_mission_with_sentences(1, [(sid, f"扩展{sid}") for sid in (*range(100, 114), 200, 201, 202, 203, 210, 211, 212, 220, 221, 222, 223)])
        self.write("Config/Level/Mission/1/Act/ActNested.json", {"OnStartSequece": [{"TaskList": [
            {"$type": "RPG.GameCore.PredicateTaskList",
             "SuccessTaskList": [{"$type": "RPG.GameCore.PlayAndWaitSimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 100}]},
                                 {"$type": "RPG.GameCore.PlayOptionTalk", "OptionList": [{"TalkSentenceID": 101, "TriggerCustomString": "opt_a"}]}],
             "FailedTaskList": [{"$type": "RPG.GameCore.PlayOptionTalk", "OptionList": [{"TalkSentenceID": 102, "TriggerCustomString": "opt_b"}]}]},
            {"$type": "RPG.GameCore.SwitchCase",
             "TaskList": [{"SuccessTaskList": [{"$type": "RPG.GameCore.PlayRogueSimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 103}]}]}],
             "DefaultTask": [{"$type": "RPG.GameCore.PlayRogueOptionTalk", "OptionList": [{"TalkSentenceID": 104, "TriggerCustomString": "opt_r"}]}]},
            {"$type": "RPG.GameCore.RandomConfig", "TaskList": [{"$type": "RPG.GameCore.PlayNPCBubbleTalk", "BubbleTalkInfoList": [{"TalkSentenceID": 105}]}]},
            {"$type": "RPG.GameCore.PropSetupTrigger", "OnTriggerEnter": [{"$type": "RPG.GameCore.PlayNPCSingleBubbleTalk", "TalkSentenceID": {"IsDynamic": False, "FixedValue": {"Value": 106}}}]},
            {"$type": "RPG.GameCore.PlayFullScreenTransfer", "TextInfo": {"TextList": [{"TalkSentenceID": 107}, {"TalkSentenceID": 108}]}},
            {"$type": "RPG.GameCore.ConsumeOrigamiItem", "OnSubmitConfirm": [{"$type": "RPG.GameCore.PlayOrigamiTraceTalk", "TalkList": [{"TalkInfo": {"SimpleTalkList": [{"TalkSentenceID": 109}, {"TalkSentenceID": 110}]}}]}]},
            {"$type": "RPG.GameCore.PerformanceEndBlackText", "TalkSentenceID": 111},
        ]}]})
        self.write("Config/Level/Mission/1/Act/ActMutex.json", {"OnStartSequece": [{"TaskList": [
            {"$type": "RPG.GameCore.PlaySimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 200}]},
            {"$type": "RPG.GameCore.PredicateTaskList",
             "SuccessTaskList": [{"$type": "RPG.GameCore.PlaySimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 201}]}],
             "FailedTaskList": [{"$type": "RPG.GameCore.PlaySimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 202}]}]},
            {"$type": "RPG.GameCore.PlaySimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 203}]},
        ]}]})
        self.write("Config/Level/Mission/1/Act/ActSingleSide.json", {"OnStartSequece": [{"TaskList": [
            {"$type": "RPG.GameCore.PredicateTaskList",
             "SuccessTaskList": [{"$type": "RPG.GameCore.PlaySimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 210}]},
                                 {"$type": "RPG.GameCore.PlaySimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 211}]}],
             "FailedTaskList": []},
            {"$type": "RPG.GameCore.PlaySimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 212}]},
        ]}]})
        self.write("Config/Level/Mission/1/Act/ActSwitchRand.json", {"OnStartSequece": [{"TaskList": [
            {"$type": "RPG.GameCore.SwitchCase", "TaskList": [{"SuccessTaskList": [{"$type": "RPG.GameCore.PlaySimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 220}]}]}],
             "DefaultTask": [{"$type": "RPG.GameCore.PlaySimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 221}]}]},
            {"$type": "RPG.GameCore.RandomConfig", "TaskList": [{"$type": "RPG.GameCore.PlaySimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 222}]},
                                                                {"$type": "RPG.GameCore.PlaySimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 223}]}]},
        ]}]})
        self.write("Config/Level/Mission/1/Mission_100.json", {"OnStartSequece": [{"TaskList": [
            {"$type": "RPG.GameCore.PlayMissionTalk", "SimpleTalkList": [{"TalkSentenceID": 10}, {"TalkSentenceID": 16}]},
        ]}]})
        self.write("Config/Level/Mission/1/Mission_101.json", {"OnStartSequece": [{"TaskList": [
            {"$type": "RPG.GameCore.PropSetupTrigger", "OnTriggerEnter": [{"$type": "RPG.GameCore.PlayMissionTalk", "SimpleTalkList": [{"TalkSentenceID": 14}]}]},
        ]}]})

        out = Path(self.temp.name) / "containers.db"
        import_data(self.root, out)

        nested = get_mission(out, "1", script="Config/Level/Mission/1/Act/ActNested.json")["lines"]
        self.assertEqual([line["sentence_id"] for line in nested], [str(sid) for sid in range(100, 112)])
        options = [line for line in nested if line["kind"] == "option"]
        self.assertEqual([(l["sentence_id"], l["branch"]) for l in options], [("101", "sequence:0#alt:0#cond:1"), ("102", "sequence:0#alt:0#cond:2"), ("104", "sequence:0#alt:1#cond:2")])
        self.assertEqual(len({l["position"] // 100 for l in options}), 3)

        all_lines = get_mission(out, "1")["lines"]
        self.assertFalse(any(line["script"].endswith("Mission_100.json") for line in all_lines))
        self.assertEqual([line["script"].rsplit("/", 1)[-1] for line in all_lines if line["sentence_id"] == "14"], ["Mission_101.json"])

        with open_db(out) as conn:
            mutex = conn.execute("SELECT sentence_id, position, branch, chunk_id FROM lines WHERE script='Config/Level/Mission/1/Act/ActMutex.json' ORDER BY position").fetchall()
            self.assertEqual([(r[0], r[1], r[2]) for r in mutex], [("200", 0, ""), ("201", 10000, "sequence:0#alt:1#cond:1"), ("202", 10100, "sequence:0#alt:1#cond:2"), ("203", 20000, "")])
            self.assertEqual(len({r[3] for r in mutex}), 4)
            single = conn.execute("SELECT sentence_id, position, branch FROM lines WHERE script='Config/Level/Mission/1/Act/ActSingleSide.json' ORDER BY position").fetchall()
            self.assertEqual([tuple(r) for r in single], [("210", 0, ""), ("211", 100, ""), ("212", 10000, "")])
            sw = conn.execute("SELECT sentence_id, position, branch, chunk_id FROM lines WHERE script='Config/Level/Mission/1/Act/ActSwitchRand.json' ORDER BY position").fetchall()
            self.assertEqual([(r[0], r[1], r[2]) for r in sw], [("220", 0, "sequence:0#alt:0#cond:1"), ("221", 100, "sequence:0#alt:0#cond:2"), ("222", 10000, "sequence:0#alt:1#rand:1"), ("223", 10100, "sequence:0#alt:1#rand:2")])
            self.assertEqual(len({r[3] for r in sw}), 4)

    def test_authored_voice_ranges_and_debate_choices(self):
        mission = 2022103
        self.add_mission_with_sentences(mission, [
            (222130227, "请选择质疑龙师"), (222130228, "龙师确有疑点"),
            (222130244, "选择拒绝回答"), (222130245, "你可以保持沉默"),
            (222130260, "回到开庭前的现场"), (222130261, "走向席位准备辩论"),
            (901000001, "站在庭外的引路人"), (901000002, "重复录音的另一条文本"),
            (902000001, "请进入内庭"), (903000001, "只用于动态取值"),
            (904000001, "第二节点闲聊"), (904000002, "{TEXTJOIN#54}路过{TEXTJOIN#99}"),
        ])
        self.add_mission_with_sentences(1054000, [])
        self.add_mission_with_sentences(1054001, [
            (150014501, "主线开头"), (150014502, "被另一场演出复用的对白"),
            (150014503, "主线中段"), (150014504, "主线收尾"),
        ])
        texts = json.loads((self.root / "TextMap/TextMapCHS.json").read_text(encoding="utf-8"))
        texts["5400"] = "次元扑满"
        self.write("TextMap/TextMapCHS.json", texts)
        self.write("ExcelOutput/TextJoinItem.json", [{"TextJoinItemID": 540, "TextJoinText": {"Hash": 5400}}])
        self.write("ExcelOutput/TextJoinConfig.json", [{"TextJoinID": 54, "DefaultItem": 540}])
        self.assertEqual(normalize_text("<size=28><it>{NICKNAME}</it></size>"), "开拓者")
        table = "ExcelOutput/TalkSentenceConfig.json"
        sentences = json.loads((self.root / table).read_text(encoding="utf-8"))
        for row in sentences:
            voice_id = {901000001: 900, 901000002: 900, 902000001: 901, 150014502: 904}.get(row["TalkSentenceID"])
            if voice_id:
                row["VoiceID"] = voice_id
            if row["TalkSentenceID"] == 904000002:
                row["TextmapTalkSentenceName"] = {"Hash": 5401}
                texts["5401"] = "{TEXTJOIN#54}"
        self.write("TextMap/TextMapCHS.json", texts)
        self.write(table, sentences)
        self.simple_perf("Story/Mission/1054001/Story105400101.json", [150014501, 150014503])
        self.write("Config/Level/Mission/1054000/Act/Act105400001.json", {"OnStartSequece": [
            {"TaskList": [{"$type": "PlayVoice_Single", "VoiceID": 904}]},
        ]})
        chat_rel = "Config/Level/MunicipalChatConfig/F1054/Chat_1054000.json"
        self.write(chat_rel, {
            "StartNodeName": "Node1",
            "NodeList": [
                {"MunicipalNodeName": "Node0", "TransitionList": [], "ActionList": [{"$type": "RPG.GameCore.MunicipalChatActionTalk", "TalkSentenceID": 904000001}]},
                {"MunicipalNodeName": "Node1", "TransitionList": [{"MunicipalNodeName": "Node0"}], "ActionList": [{"$type": "RPG.GameCore.MunicipalChatActionTalk", "TalkSentenceID": 904000002}]},
            ],
        })
        self.write("Config/Level/Mission/1054000/Mission_105400002.json", {"OnStartSequece": [
            {"TaskList": [{"$type": "RPG.GameCore.PlayMunicipalChat", "NewMunicipalChatConfigPath": chat_rel}]},
        ]})
        self.write("Story/Discussion/Mission/2022103/DS202210302.json", {"OnStartSequece": [
            {"TaskList": [
                {"$type": "PlayVoice", "VoiceIDs": [900, 903000001, 901]},
                {"$type": "PlayMissionTalk", "StartSentenceID": {"IsDynamic": False, "FixedValue": {"Value": 222130260}},
                 "EndSentenceID": {"FixedValue": {"Value": 222130261}}, "SimpleTalkList": [{"ProtectTime": 2}]},
                {"$type": "PlayMissionTalk", "StartSentenceID": {"IsDynamic": True, "FixedValue": {"Value": 903000001}}},
                {"$type": "ConvinceMoveTurn"},
            ]},
            *({"TaskList": [{"$type": "WaitCustomString", "CustomString": {"Value": f"TalkSentence_{sid}"}},
                            {"$type": "ConvinceMoveTurn", "TurnIndex": -1}]}
              for sid in (222130228, 222130245)),
            {"TaskList": [
                {"$type": "ConvinceWaitTurnBegin"},
                {"$type": "ConvincePlayOptionTalk", "OptionList": [
                    {"TalkSentenceID": 222130227, "TriggerCustomString": "TalkSentence_222130228"},
                    {"TalkSentenceID": 222130244, "TriggerCustomString": "TalkSentence_222130245"},
                ]},
            ]},
            {"TaskList": [{"$type": "ConvinceWaitAllTurnFinish"}]},
        ]})
        out = Path(self.temp.name) / "authored.db"
        import_data(self.root, out)
        hit = lexical_search(out, "选择拒绝回答", limit=1)[0]
        detail = get_mission(out, str(mission), hit["line_id"])
        self.assertEqual(detail["anchor_line_id"], hit["line_id"])
        self.assertEqual([line["sentence_id"] for line in detail["lines"]], [
            "902000001", "222130260", "222130261", "222130228", "222130245", "222130227", "222130244",
        ])
        self.assertEqual(hit["kind"], "option")
        self.assertEqual({edge["target"] for edge in detail["edges"] if edge["kind"] == "option"},
                         {"TalkSentence_222130228", "TalkSentence_222130245"})
        self.assertEqual({(edge["source"], edge["target"]) for edge in detail["edges"] if edge["kind"] == "continuation"},
                         {("sequence:0", "sequence:3"), ("TalkSentence_222130228", "sequence:4"),
                          ("TalkSentence_222130245", "sequence:4")})

        act = "Config/Level/Mission/2022103/Act/Act202210302.json"
        mirrors = [{**line, "script": act, "id": "act-" + line["id"]} for line in reversed(detail["lines"])]
        dup_unord = [{**line, "script": "Config/Level/Mission/2022103/Act/Act202210399.json", "id": "dup-" + line["id"]} for line in mirrors]
        self.assertEqual(_collapse_mirrored_scripts(mirrors + dup_unord, ordered_scripts={act}), (mirrors, {"dup-" + l["id"]: l["id"] for l in mirrors}))
        lines, aliases = _collapse_mirrored_scripts(mirrors + detail["lines"])
        self.assertEqual(lines, mirrors)
        self.assertEqual(aliases[hit["line_id"]], "act-" + hit["line_id"])
        mirrors[0]["trigger"] = "different-answer"
        self.assertEqual(_collapse_mirrored_scripts(mirrors + detail["lines"])[1], {})
        self.assertEqual([line["sentence_id"] for line in get_mission(out, "1054001")["lines"]],
                         ["150014501", "150014502", "150014503", "150014504"])
        m1054 = get_mission(out, "1054000")["lines"]
        self.assertEqual([line["sentence_id"] for line in m1054], ["150014502", "904000002", "904000001"])
        self.assertEqual((m1054[1]["speaker"], m1054[1]["text"]), ("次元扑满", "次元扑满路过{TEXTJOIN#99}"))

    def test_timeline_calibration_and_verified_owners(self):
        missions = [
            (2022005, "Main"), (2022205, "Main"), (2022001, "Main"), (2022201, "Main"),
            (1032601, "Main"), (1032602, "Main"), (5014001, "Main"), (5034699, "Main"), (8024113, "Main"),
            (8021131, "Branch"), (1040504, "Main"), (1031901, "Main"), (1032201, "Main"), (1032202, "Main"), (1034204, "Main"),
        ]
        self.write("ExcelOutput/MainMission.json", [{"MainMissionID": mid, "Name": {"Hash": 1}, "Type": mtype} for mid, mtype in missions])
        all_sids = [
            222050302, 222010201, 222010202, 222010203,
            103260101, 103260201, 103260301, 103265001, 103265101, 103265201, 510010101, 536999001, 824113101,
            *[821130001 + slot * 100 for slot in range(10, 15)],
            145040102, 145040202, 103190102, 103190202, 103220102,
            103437001, 103437101, 103437201, 103437301, 103437401,
        ]
        texts = {**BASE_TEXTS, "201": "前一句", "202": "正中间", "203": "后一句"}
        self.write("TextMap/TextMapCHS.json", texts)
        self.write("ExcelOutput/TalkSentenceConfig.json", [
            {"TalkSentenceID": sid, "TalkSentenceText": {"Hash": sid % 100 + 200 if 222010201 <= sid <= 222010203 else 10}, "TextmapTalkSentenceName": {"Hash": 4}}
            for sid in all_sids
        ])
        perf_ds = [
            {"PerformanceID": 202220503, "PerformancePath": "Story/Discussion/Mission/2022205/DS202200503.json"},
            {"PerformanceID": 104050401, "PerformancePath": "Story/Discussion/Mission/1040504/DS104050401.json"},
            {"PerformanceID": 103190101, "PerformancePath": "Story/Discussion/Mission/1031901/DS103190101.json"},
            {"PerformanceID": 103220101, "PerformancePath": "Story/Discussion/Mission/1032201/DS103220101.json"},
        ]
        self.write("ExcelOutput/PerformanceDS.json", perf_ds)
        self.write("ExcelOutput/PerformanceC.json", [{"PerformanceID": 202220102, "PerformancePath": "Story/Mission/2022201/Story202220102.json"}])
        for empty in ("Story/Discussion/Mission/2022205/DS202200503.json", "Story/Mission/2022201/Story202220102.json"):
            self.write(empty, {"OnStartSequece": []})
        for tl in (
            "Story/Discussion/Mission/2022005/DS202200503.json",
            "Story/Discussion/Mission/1040504/DS104050401.json",
            "Story/Discussion/Mission/1031901/DS103190101.json",
            "Story/Discussion/Mission/1032201/DS103220101.json",
        ):
            self.write(tl, {"OnStartSequece": [{"TaskList": [{"$type": "RPG.GameCore.PlayTimeline"}]}]})
        self.simple_perf("Story/Discussion/Mission/2022001/DS202200102.json", [222010201, 222010203])

        for mid, anchors in ((1032601, (103260101, 103260301)), (1032602, (103265001, 103265201))):
            for slot, sid in zip((1, 3), anchors):
                self.write(f"Config/Level/Mission/{mid}/Act/Act{mid}{slot:02}.json", {"OnStartSequece": [{"TaskList": [{"$type": "RPG.GameCore.PlayMultiVoiceTalk", "TalkSentenceID": sid}]}]})
            self.write(f"Story/Discussion/Mission/{mid}/DS{mid}02.json", {"OnStartSequece": [{"TaskList": [{"$type": "RPG.GameCore.PlayTimeline"}]}]})
        for slot in range(1, 6):
            tasks = [{"$type": "RPG.GameCore.PlayTimeline"}] + ([{"$type": "RPG.GameCore.PerformanceTransition", "TalkSentenceID": 821130001 + (slot + 9) * 100}] if slot in (1, 2, 4) else [])
            self.write(f"Story/Discussion/Mission/8021131/DS8021131{slot:02}.json", {"OnStartSequece": [{"TaskList": tasks}]})
        for family, slot in [(10343, i) for i in range(70, 75)] + [(10344, 72)]:
            tasks = [{"$type": "RPG.GameCore.PlayTimeline"}] + ([{"$type": "RPG.GameCore.PerformanceTransition", "TalkSentenceID": family * 10000 + slot * 100 + 1}] if family == 10343 and slot in (70, 71, 73) else [])
            self.write(f"Story/Discussion/Mission/1034204/DS{family}00{slot}.json", {"OnStartSequece": [{"TaskList": tasks}]})

        out = Path(self.temp.name) / "timelines.db"
        import_data(self.root, out)

        d2022005 = get_mission(out, "2022005")
        self.assertEqual(([l["sentence_id"] for l in d2022005["lines"]], d2022005["lines"][0]["scene_label"]), (["222050302"], "比试结果 · 彦卿获胜"))
        self.assertEqual(get_mission(out, "2022205")["lines"], [])
        d2022001 = get_mission(out, "2022001")
        self.assertEqual(([l["text"] for l in d2022001["lines"]], [l["position"] for l in d2022001["lines"]]), (["前一句", "正中间", "后一句"], [0, 0.5, 1]))
        self.assertFalse(get_mission(out, "2022201")["lines"])
        self.assertEqual([l["sentence_id"] for l in get_mission(out, "8021131")["lines"]], ["821131001", "821131101", "821131201", "821131301"])
        self.assertEqual([l["sentence_id"] for l in get_mission(out, "1040504")["lines"]], ["145040102"])
        self.assertEqual([l["sentence_id"] for l in get_mission(out, "1031901")["lines"]], ["103190102"])
        self.assertFalse(get_mission(out, "1032201")["lines"])
        lines_34204 = get_mission(out, "1034204")["lines"]
        self.assertEqual([l["sentence_id"] for l in lines_34204], ["103437001", "103437101", "103437201", "103437301"])
        self.assertTrue(lines_34204[2]["script"].endswith("DS103430072.json::timeline-1034372"))
        with open_db(out) as conn:
            for sid, mid in ((103260201, "1032601"), (103265101, "1032602")):
                self.assertEqual(tuple(conn.execute("SELECT mission_id,script FROM lines WHERE sentence_id=?", (str(sid),)).fetchone()),
                                 (mid, f"Story/Discussion/Mission/{mid}/DS{mid}02.json::timeline-{str(sid)[:7]}"))
            for excluded in (510010101, 536999001, 824113101):
                self.assertIsNone(conn.execute("SELECT 1 FROM lines WHERE sentence_id=?", (str(excluded),)).fetchone())

    def test_early_gap_recovery_and_conflict_guards(self):
        missions = [
            {"MainMissionID": 1000101, "Name": {"Hash": 1}, "Type": "Main"},
            {"MainMissionID": 1000201, "Name": {"Hash": 1}, "Type": "Main"},
            {"MainMissionID": 1040534, "Name": {"Hash": 1}, "ChapterID": 2, "WorldID": 3, "Type": "Main"},
            {"MainMissionID": 1054400, "Name": {"Hash": 3}, "ChapterID": 2, "WorldID": 3, "Type": "Main"},
            {"MainMissionID": 1040403, "Name": {"Hash": 2}, "ChapterID": 2, "WorldID": 3, "Type": "Main"},
            {"MainMissionID": 1040412, "Name": {"Hash": 2}, "ChapterID": 2, "WorldID": 3, "Type": "Main"},
            {"MainMissionID": 1040208, "Name": {"Hash": 1}, "ChapterID": 2, "WorldID": 3, "Type": "Main"},
            {"MainMissionID": 1040209, "Name": {"Hash": 2}, "ChapterID": 2, "WorldID": 3, "Type": "Main"},
            {"MainMissionID": 1033101, "Name": {"Hash": 1}, "Type": "Main"},
            {"MainMissionID": 5000410, "Name": {"Hash": 1}, "Type": "Branch"},
        ]
        self.write("ExcelOutput/MainMission.json", missions)
        texts = dict(BASE_TEXTS)
        extra_sids = [
            100000005, 103310101, 103310201, 103311201,
            500050001, 500050002, 500050101,
            500050201, 500050202, 500050203, 500050204, 500050205, 500050301, 500050302,
            105002801, 105002802, 105002803, 105002899,
            144031701, 144031702, 144031703, 144031704,
            104031301, 104031302, 104031303, 104031305, 104031390,
        ]
        for prefix in (1000201, 1000301, 1000401, 1000501):
            for suffix in range(12, 41):
                sid = prefix * 100 + suffix
                extra_sids.append(sid)
                texts[str(sid)] = "这里是一个空间站。" if sid == 100020114 else f"对白{sid}"
        self.write("TextMap/TextMapCHS.json", texts)
        self.write("ExcelOutput/TalkSentenceConfig.json", [
            {"TalkSentenceID": sid, "TalkSentenceText": {"Hash": sid if str(sid) in texts else 10}, "TextmapTalkSentenceName": {"Hash": 4}}
            for sid in [10, *extra_sids]
        ])

        def anchored(prefix, timeline=True):
            tasks = ([{"$type": "RPG.GameCore.PlayTimeline"}] if timeline else []) + [{
                "$type": "RPG.GameCore.PlayOptionTalk",
                "OptionList": [{"TalkSentenceID": prefix * 100 + s, "TriggerCustomString": f"TalkSentence_{prefix}{s}"} for s in (13, 15, 18, 26, 30, 33, 39)],
            }]
            return {"OnStartSequece": [{"TaskList": tasks}, *[{"TaskList": [{"$type": "RPG.GameCore.WaitCustomString", "CustomString": {"Value": f"TalkSentence_{prefix}{s}"}}]} for s in (13, 15, 18, 21, 26, 30, 33, 36, 39)]]}

        self.write("Story/Mission/1000101/intro.json", anchored(1000201))
        self.write("Config/Level/Mission/1000101/Act/shadow.json", anchored(1000201, False))
        self.write("Story/Mission/1000101/plain.json", anchored(1000301, False))
        self.write("Story/Mission/1000101/shared.json", anchored(1000401))
        self.write("Story/Mission/1000201/shared.json", anchored(1000401))
        self.write("Story/Mission/1000101/ambiguous-a.json", anchored(1000501))
        self.write("Story/Mission/1000101/ambiguous-b.json", anchored(1000501))

        self.simple_perf("Story/Discussion/Mission/1040534/DS104053409.json", [105002801, 105002803])
        self.write("Config/Level/Mission/1054400/Mission_105440014.json", {"OnStartSequece": [{"TaskList": [{"$type": "RPG.GameCore.PlayMissionTalk", "SimpleTalkList": [{"TalkSentenceID": 105002899}]}]}]})
        self.simple_perf("Config/Level/Mission/1040403/Act/Act104040317.json", [144031702])
        self.write("Config/Level/Mission/1040412/Mission_104041212.json", {"OnStartSequece": [{"TaskList": [{"$type": "RPG.GameCore.PlayMissionTalk", "SimpleTalkList": [{"TalkSentenceID": 144031703}]}]}]})
        self.write("Config/Level/Mission/1040208/Mission_104020801.json", {"OnStartSequece": [{"TaskList": [{"$type": "RPG.GameCore.PlayMissionTalk", "SimpleTalkList": [{"TalkSentenceID": 104031301}, {"TalkSentenceID": 104031303}]}]}]})
        self.simple_perf("Story/Discussion/Mission/1040209/DS104020901.json", [104031390])
        self.write("Config/Level/Mission/8014108/Mission_801410801.json", {"OnStartSequece": [{"TaskList": [{"$type": "RPG.GameCore.PlayMissionTalk", "SimpleTalkList": [{"TalkSentenceID": 10}]}]}]})
        self.simple_perf("Story/Mission/1033101/Story103310101.json", [103310101])
        self.simple_perf("Story/Mission/1033101/Story103310102.json", [103310201])
        self.write("Story/Mission/1033101/Story103310112.json", {"OnStartSequece": [{"TaskList": [
            {"$type": "RPG.GameCore.PredicateTaskList", "SuccessTaskList": [{"$type": "RPG.GameCore.PerformanceEndBlackText", "TalkSentenceID": 100000005}]},
            {"$type": "RPG.GameCore.PlayTimeline"},
        ]}]})
        self.write("Story/Discussion/Mission/5000410/DS500041001.json", {"OnStartSequece": [{"TaskList": [{"$type": "RPG.GameCore.PlayTimeline"}, {"$type": "RPG.GameCore.PlaySimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 500050002}]}]}]})
        self.write("Story/Discussion/Mission/5000410/DS500041002.json", {"OnStartSequece": [{"TaskList": [{"$type": "RPG.GameCore.PlayTimeline"}]}]})
        self.write("Story/Discussion/Mission/5000410/DS500041003.json", {"OnStartSequece": [{"TaskList": [
            {"$type": "RPG.GameCore.PlayTimeline"},
            {"$type": "RPG.GameCore.PlaySimpleTalk", "SimpleTalkList": [{"TalkSentenceID": sid} for sid in (500050202, 500050203, 500050204, 500050205)]},
            {"$type": "RPG.GameCore.PredicateTaskList", "SuccessTaskList": [{"$type": "RPG.GameCore.PlayOptionTalk", "OptionList": [{"TalkSentenceID": 500050302, "TriggerCustomString": "opt"}]}]},
        ]}]})
        self.write("Story/Discussion/Mission/5000410/DS500041004.json", {"OnStartSequece": [{"TaskList": [{"$type": "RPG.GameCore.PlayTimeline"}, {"$type": "RPG.GameCore.PlaySimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 500050301}]}]}]})

        out = Path(self.temp.name) / "recovery-guards.db"
        stats = import_data(self.root, out)
        self.assertNotIn("1050028", stats["timeline_conflicts"])
        self.assertNotIn("1440317", stats["timeline_conflicts"])
        self.assertEqual(stats["unverified_timeline_groups"]["1040313"]["sentences"], 1)
        self.assertEqual(lexical_search(out, "这里是一个空间站")[0]["mission_id"], "1000101")
        with open_db(out) as conn:
            self.assertEqual(tuple(conn.execute("SELECT mission_id,script,sequence,branch,kind FROM lines WHERE sentence_id='100020114'").fetchone()),
                             ("1000101", "Story/Mission/1000101/intro.json", 1, "TalkSentence_100020113", "dialogue"))
            for sid, seq, br in ((100020116, 2, "TalkSentence_100020115"), (100020127, 5, "TalkSentence_100020126"), (100020131, 6, "TalkSentence_100020130"), (100020134, 7, "TalkSentence_100020133")):
                self.assertEqual(tuple(conn.execute("SELECT sequence,branch FROM lines WHERE sentence_id=?", (str(sid),)).fetchone()), (seq, br))
            for excluded in (100020112, 100020140, 100030114, 100040114, 100050114, 104031305):
                self.assertIsNone(conn.execute("SELECT 1 FROM lines WHERE sentence_id=?", (str(excluded),)).fetchone())
            for sid, owner in (("105002802", "1040534"), ("144031701", "1040403"), ("144031704", "1040412"), ("104031302", "1040208"), ("500050001", "5000410"), ("500050101", "5000410"), ("500050201", "5000410")):
                self.assertEqual(conn.execute("SELECT mission_id FROM lines WHERE sentence_id=?", (sid,)).fetchone()[0], owner)
            self.assertIsNone(conn.execute("SELECT 1 FROM missions WHERE id='8014108'").fetchone())
            self.assertIsNotNone(conn.execute("SELECT 1 FROM lines WHERE mission_id='1033101' AND sentence_id='100000005'").fetchone())
            self.assertIsNotNone(conn.execute("SELECT 1 FROM lines WHERE mission_id='1033101' AND sentence_id='103311201'").fetchone())

    def test_mission_dag_order_and_edge_cases(self):
        # 1) 1054706-style DAG + FixedValue bubble + line.id/chunk preservation.
        self.add_mission_with_sentences(1054706, [
            (157063001, "人类的一分钟"), (157062802, "再走近些吧"), (157064201, "只是一个回答"), (157063201, "我要怎么回去呢"), (157063401, "这边"),
            (157063301, "继续在车厢里探索"),
        ])
        s30, s28, s42, s32, s34 = (
            "Story/Discussion/Mission/1054706/DS105470630.json",
            "Recovered/Mission/1054706/1570628.json",
            "Story/Discussion/Mission/1054706/DS105470642.json",
            "Story/Discussion/Mission/1054706/DS105470632.json",
            "Story/Mission/1054706/Story105470634.json",
        )
        s33 = "Story/Discussion/Mission/1054706/DS105470633.json"
        for rel, sid in ((s30, 157063001), (s42, 157064201), (s32, 157063201), (s34, 157063401), (s33, 157063301)):
            self.simple_perf(rel, [sid])
        self.write("ExcelOutput/PerformanceDS.json", [
            {"PerformanceID": 105470630, "PerformancePath": s30}, {"PerformanceID": 105470642, "PerformancePath": s42}, {"PerformanceID": 105470632, "PerformancePath": s32},
            {"PerformanceID": 105470633, "PerformancePath": s33},
        ])
        self.write("ExcelOutput/PerformanceD.json", [{"PerformanceID": 105470634, "PerformancePath": s34}])

        without_dag = Path(self.temp.name) / "without-dag.db"
        import_data(self.root, without_dag)

        # 2) Shared persistent group EnableCondition(Finish) waits for MultiSequence join.
        self.add_mission_with_sentences(1034109, [(3410901, "开头"), (3410902, "分支一"), (3410903, "分支二"), (3410950, "共同完成后")])
        for folder, prefix, pid, sid in (
            ("Config/Level/Mission/1034109/Act", "Act", 103410901, 3410901),
            ("Story/Discussion/Mission/1034109", "DS", 103410902, 3410902),
            ("Story/Discussion/Mission/1034109", "DS", 103410904, 3410903),
            ("Config/Level/Mission/1034109/Act", "Act", 103410950, 3410950),
        ):
            self.simple_perf(f"{folder}/{prefix}{pid}.json", [sid])

        # 3) AnySequence with multiple predecessors keeps both win/lose branches, ignores PlayVideo & CS cutscenes, honors VERIFIED_SCENE_ORDER.
        self.add_mission_with_sentences(2022005, [(222050201, "比试前"), (222050601, "比试中"), (222050302, "彦卿赢"), (222050402, "云璃赢"), (222050501, "收尾"), (222059901, "过场同号孤立对白")])
        for sc in ("Story/Discussion/Mission/2022005/DS202200502.json", "Story/Discussion/Mission/2022005/DS202200503.json",
                   "Story/Discussion/Mission/2022005/DS202200504.json", "Story/Mission/2022005/Story202200505.json", "Config/Level/Mission/2022005/Act/Act202200506.json"):
            self.write(sc, {"OnStartSequece": [{"TaskList": [{"$type": "RPG.GameCore.PlayTimeline"}]}]})
        self.simple_perf("Config/Level/Mission/2022005/Act/Act202200599.json", [222059901])
        self.write("ExcelOutput/PerformanceA.json", [{"PerformanceID": 202200599, "PerformancePath": "Config/Level/Mission/2022005/CS202200599.json"}])

        self.write("Config/Level/Mission/1054706/MissionInfo_1054706.partial.json", {
            "StartSubMissionList": [105470614],
            "SubMissionList": [
                {"ID": 105470614, "TakeType": "Auto"},
                {"ID": 105470615, "TakeType": "AnySequence", "TakeParamIntList": [105470614], "LevelFloorID": 10000000, "GroupIDList": [10],
                 "FinishActionList": [{"FinishActionType": "delSubMission", "FinishActionPara": [105470634, 105470636, 105470616]}]},
                {"ID": 105470616, "TakeType": "AnySequence", "TakeParamIntList": [105470615], "IsCanDelete": True, "LevelFloorID": 10000000, "GroupIDList": [13]},
                {"ID": 105470634, "TakeType": "AnySequence", "TakeParamIntList": [105470614], "IsCanDelete": True, "LevelFloorID": 10000000, "GroupIDList": [11]},
                {"ID": 105470635, "TakeType": "AnySequence", "TakeParamIntList": [105470616], "LevelFloorID": 10000000, "GroupIDList": [12]},
                {"ID": 105470636, "TakeType": "AnySequence", "TakeParamIntList": [105470634], "IsCanDelete": True, "LevelFloorID": 10000000, "GroupIDList": [14]},
            ],
        })
        self.write("Config/Level/GroupGraph/F10000000/Group_F10000000_G10.json", {"OnStartSequece": [{"TaskList": [
            {"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "DS", "PerformanceID": 105470630},
        ]}]})
        self.write("Config/Level/GroupGraph/F10000000/Group_F10000000_G11.json", {"OnStartSequece": [{"TaskList": [
            {"$type": "RPG.GameCore.PlayMissionTalk", "StartSentenceID": {"FixedValue": {"Value": 157062800}}, "EndSentenceID": {"FixedValue": {"Value": 157062805}}},
        ]}]})
        self.write("Config/Level/GroupGraph/F10000000/Group_F10000000_G13.json", {"OnStartSequece": [{"TaskList": [
            {"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "DS", "PerformanceID": 105470642},
        ]}]})
        self.write("Config/Level/GroupGraph/F10000000/Group_F10000000_G12.json", {"OnStartSequece": [{"TaskList": [
            {"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "DS", "PerformanceID": 105470632},
            {"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "D", "PerformanceID": 105470634},
        ]}]})
        self.write("Config/Level/GroupGraph/F10000000/Group_F10000000_G14.json", {"OnStartSequece": [{"TaskList": [
            {"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "DS", "PerformanceID": 105470633},
        ]}]})

        self.write("Config/Level/Mission/1034109/MissionInfo_1034109.json", {
            "StartSubMissionList": [103410901],
            "SubMissionList": [
                {"ID": 103410901, "TakeType": "Auto", "LevelFloorID": 10304001, "GroupIDList": [35]},
                {"ID": 103410902, "TakeType": "AnySequence", "TakeParamIntList": [103410901], "LevelFloorID": 10304001, "GroupIDList": [36, 71]},
                {"ID": 103410904, "TakeType": "AnySequence", "TakeParamIntList": [103410901], "LevelFloorID": 10304001, "GroupIDList": [72, 71]},
                {"ID": 103410905, "TakeType": "MultiSequence", "TakeParamIntList": [103410902, 103410904], "LevelFloorID": 10304001, "GroupIDList": [37, 71]},
            ],
        })
        for gid, pid, ptype in ((35, 103410901, "A"), (36, 103410902, "DS"), (72, 103410904, "DS"), (37, 103410905, "E")):
            self.write(f"Config/Level/GroupGraph/F10304001/Group_F10304001_G{gid}.json", {"OnStartSequece": [{"TaskList": [
                {"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": ptype, "PerformanceID": pid},
            ]}]})
        self.write("Config/LevelOutput/SharedRuntimeGroup/Groups_P10304_F10304001/LevelGroup_P10304_F10304001_G71.json", {"PropList": [{"Dialog": {
            "EnableCondition": {"Conditions": [{"Type": "SubMission", "Phase": "Finish", "ID": 103410904}]},
            "LevelGraph": "Config/Level/PropDialogue/P10304/F10304001_G71/DialogueMain_G71.json",
        }}]})
        self.write("Config/Level/PropDialogue/P10304/F10304001_G71/DialogueMain_G71.json", {"OnStartSequece": [{"TaskList": [
            {"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "E", "PerformanceID": 103410950},
        ]}]})

        self.write("Config/Level/Mission/2022005/MissionInfo_2022005.json", {
            "StartSubMissionList": [202200502],
            "SubMissionList": [
                {"ID": 202200502, "TakeType": "Auto", "LevelFloorID": 40235001, "GroupIDList": [17]},
                {"ID": 202200506, "TakeType": "AnySequence", "TakeParamIntList": [202200502]},
                {"ID": 202200507, "TakeType": "AnySequence", "TakeParamIntList": [202200502]},
                {"ID": 202200503, "TakeType": "AnySequence", "TakeParamIntList": [202200506, 202200507], "LevelFloorID": 40235001, "GroupIDList": [18]},
                {"ID": 202200504, "TakeType": "AnySequence", "TakeParamIntList": [202200503], "LevelFloorID": 40235001, "GroupIDList": [19]},
                {"ID": 202200505, "TakeType": "AnySequence", "TakeParamIntList": [202200504], "LevelFloorID": 40235001, "GroupIDList": [20]},
            ],
        })
        self.write("Config/Level/GroupGraph/F40235001/Group_F40235001_G17.json", {"OnStartSequece": [{"TaskList": [{"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "D", "PerformanceID": 202200502}]}]})
        self.write("Config/Level/GroupGraph/F40235001/Group_F40235001_G18.json", {"OnStartSequece": [{"TaskList": [{
            "$type": "RPG.GameCore.PredicateTaskList",
            "Predicate": {"$type": "RPG.GameCore.ByCompareSubMissionState", "SubMissionID": 202200506, "SubMissionState": "Finish"},
            "SuccessTaskList": [{"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "D", "PerformanceID": 202200503}],
            "FailedTaskList": [{"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "D", "PerformanceID": 202200504}],
        }]}]})
        self.write("Config/Level/GroupGraph/F40235001/Group_F40235001_G19.json", {"OnStartSequece": [{"TaskList": [{"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "PlayVideo", "PerformanceID": 202200506}]}]})
        self.write("Config/Level/GroupGraph/F40235001/Group_F40235001_G20.json", {"OnStartSequece": [{"TaskList": [
            {"$type": "RPG.GameCore.PlayAndWaitSimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 222059902}]},
            {"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "A", "PerformanceID": 202200599},
            {"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "D", "PerformanceID": 202200505},
        ]}]})

        with_dag = Path(self.temp.name) / "with-dag.db"
        import_data(self.root, with_dag)

        optional_hit = lexical_search(with_dag, "再走近些吧", limit=1)[0]
        self.assertEqual(optional_hit["script"], s28)
        detail = get_mission(with_dag, "1054706", optional_hit["line_id"])
        self.assertEqual([line["script"] for line in detail["lines"]], [s30, s42, s32, s34, s28, s33])
        self.assertEqual(detail["ordered_scripts"], sorted([s30, s42, s32, s34]))
        self.assertEqual(detail["optional_scripts"], [s28, s33])
        self.assertEqual(detail["lines"][-2]["id"], detail["anchor_line_id"])
        with open_db(without_dag) as a, open_db(with_dag) as b:
            self.assertEqual(
                list(a.execute("SELECT id FROM lines WHERE mission_id='1054706' ORDER BY id")),
                list(b.execute("SELECT id FROM lines WHERE mission_id='1054706' ORDER BY id")),
            )
            self.assertEqual(
                list(a.execute("SELECT content_hash FROM chunks WHERE mission_id='1054706' ORDER BY id")),
                list(b.execute("SELECT content_hash FROM chunks WHERE mission_id='1054706' ORDER BY id")),
            )

        self.assertEqual([l["sentence_id"] for l in get_mission(with_dag, "1034109")["lines"]], ["3410901", "3410902", "3410903", "3410950"])
        contest = get_mission(with_dag, "2022005")
        self.assertEqual([l["sentence_id"] for l in contest["lines"]], ["222050201", "222050601", "222050302", "222050402", "222050501", "222059901"])
        self.assertIn("Config/Level/Mission/2022005/Act/Act202200506.json::timeline-2220506", contest["ordered_scripts"])
        self.assertNotIn("Config/Level/Mission/2022005/Act/Act202200599.json", contest["ordered_scripts"])

    def test_mission_dag_raid_zip_and_roundtrip(self):
        self.add_mission_with_sentences(1054706, [
            (157060101, "幻月内关卡"),
            (157060501, "战斗内冒泡提示"),
            (157060901, "回到外层任务"),
            (157061201, "同章相邻任务触发"),
        ])
        self.add_mission_with_sentences(1054801, [])
        missions = json.loads((self.root / "ExcelOutput/MainMission.json").read_text(encoding="utf-8"))
        for entry in missions:
            if entry["MainMissionID"] in (1054706, 1054801):
                entry["ChapterID"] = 105010
        self.write("ExcelOutput/MainMission.json", missions)
        s01 = "Story/Discussion/Mission/1054706/DS105470601.json"
        s05 = "Recovered/Mission/1054706/1570605.json"
        s09 = "Story/Discussion/Mission/1054706/DS105470609.json"
        s12 = "Story/Discussion/Mission/1054706/DS105470612.json"
        self.simple_perf(s01, [157060101])
        self.simple_perf(s09, [157060901])
        self.simple_perf(s12, [157061201])

        base_db, clone_db = Path(self.temp.name) / "no-info.db", Path(self.temp.name) / "clone.db"
        import_data(self.root, base_db)
        import_data(self.root, clone_db)

        self.write("ExcelOutput/RaidConfig.json", [{"RaidID": 40572, "MainMissionIDList": [1054707]}])
        self.write("Config/Level/Mission/1054706/MissionInfo_1054706.json", {
            "StartSubMissionList": [105470601],
            "SubMissionList": [
                {"ID": 105470601, "TakeType": "Auto", "FinishType": "RaidFinishedAndTransfer", "ParamInt1": 40572},
                {"ID": 105470602, "TakeType": "AnySequence", "TakeParamIntList": [105470601], "FinishType": "StageWin", "ParamInt1": 2057201},
                {"ID": 105470603, "TakeType": "AnySequence", "TakeParamIntList": [105470602], "LevelFloorID": 10501001, "GroupIDList": [20]},
            ],
        })
        self.write("Config/Level/Mission/1054707/MissionInfo_1054707.json", {
            "StartSubMissionList": [105470701],
            "SubMissionList": [{"ID": 105470701, "TakeType": "Auto", "LevelFloorID": 40572001, "GroupIDList": [1]}],
        })
        self.write("Config/Level/Mission/1054801/MissionInfo_1054801.json", {
            "StartSubMissionList": [105480101],
            "SubMissionList": [{"ID": 105480101, "TakeType": "Auto", "LevelFloorID": 10501001, "GroupIDList": [30]}],
        })
        self.write("Config/Level/GroupGraph/F40572001/Group_F40572001_G1.json", {"OnStartSequece": [{"TaskList": [{"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "DS", "PerformanceID": 105470601}]}]})
        self.write("Config/Level/SubLevelGraph/StageBgTalk_2057201.json", {"OnStartSequece": [{"TaskList": [{"$type": "RPG.GameCore.InsertBattlePerform", "BattlePerformPath": "Story/BattlePerformance/2057201/BattlePerform205720101.json"}]}]})
        self.write("Story/BattlePerformance/2057201/BattlePerform205720101.json", {"OnStartSequece": [{"TaskList": [{"$type": "RPG.GameCore.TriggerCustomString", "CustomString": {"Value": "TalkSentence_157060501"}}]}]})
        self.write("Config/Level/GroupGraph/F10501001/Group_F10501001_G20.json", {"OnStartSequece": [{"TaskList": [{"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "DS", "PerformanceID": 105470609}]}]})
        self.write("Config/Level/GroupGraph/F10501001/Group_F10501001_G30.json", {"OnStartSequece": [{"TaskList": [{"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "DS", "PerformanceID": 105470612}]}]})

        source_zip = Path(self.temp.name) / "source.zip"
        with zipfile.ZipFile(source_zip, "w") as archive:
            for item in self.root.rglob("*"):
                if item.is_file():
                    archive.write(item, f"TurnBasedGameData-test/{item.relative_to(self.root).as_posix()}")

        payload_gz = Path(self.temp.name) / "script_order.json.gz"
        update_report = update_script_order(base_db, source=source_zip, export_file=payload_gz)
        self.assertTrue(update_report["audit"]["ok"])
        self.assertEqual((update_report["order"]["missions"], update_report["order"]["scripts"]), (1, 4))
        import_report = update_script_order(clone_db, import_file=payload_gz)
        self.assertTrue(import_report["audit"]["ok"])
        self.assertEqual([l["script"] for l in get_mission(base_db, "1054706")["lines"]], [s01, s05, s09, s12])
        self.assertEqual(get_mission(clone_db, "1054706")["lines"], get_mission(base_db, "1054706")["lines"])

    def test_empty_speaker_narration_and_catalog_exclusion(self):
        texts = json.loads((self.root / "TextMap/TextMapCHS.json").read_text(encoding="utf-8"))
        texts.update({
            "7001": "光栅拦住了你的去路",
            "7002": "我也试试",
            "7003": "强行推开",
            "7999": "{NICKNAME}",
        })
        self.write("TextMap/TextMapCHS.json", texts)
        sentences = json.loads((self.root / "ExcelOutput/TalkSentenceConfig.json").read_text(encoding="utf-8"))
        sentences.extend([
            {"TalkSentenceID": 7001, "TalkSentenceText": {"Hash": 7001}, "TextmapTalkSentenceName": {"Hash": 0}},
            {"TalkSentenceID": 7002, "TalkSentenceText": {"Hash": 7002}, "TextmapTalkSentenceName": {"Hash": 7999}},
            {"TalkSentenceID": 7003, "TalkSentenceText": {"Hash": 7003}, "TextmapTalkSentenceName": None},
        ])
        self.write("ExcelOutput/TalkSentenceConfig.json", sentences)
        self.write("Config/Level/Mission/1/Act/Act1.json", {"OnStartSequece": [{"TaskList": [
            {"$type": "RPG.GameCore.PlayAndWaitSimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 7001}, {"TalkSentenceID": 7002}]},
            {"$type": "RPG.GameCore.PlayOptionTalk", "OptionList": [{"TalkSentenceID": 7003, "TriggerCustomString": "push"}]},
        ]}]})

        db = Path(self.temp.name) / "narration.db"
        import_data(self.root, db)
        lines = {line["sentence_id"]: line for line in get_mission(db, "1")["lines"]}
        self.assertEqual(lines["7001"]["speaker"], "")
        self.assertEqual(lines["7002"]["speaker"], "开拓者")
        self.assertEqual(lines["7003"]["speaker"], "开拓者")
        with open_db(db) as conn:
            chunk_text = conn.execute("SELECT text FROM chunks WHERE id=?", (lines["7001"]["chunk_id"],)).fetchone()[0]
        self.assertIn("光栅拦住了你的去路\n开拓者：我也试试", chunk_text)
        self.assertNotIn("：光栅拦住了你的去路", chunk_text)
        cat_full = get_catalog(db)
        cat_slim = get_catalog(db, full=False)
        self.assertNotIn("", cat_full["characters"])
        self.assertEqual(cat_slim["total_characters"], 1)
        self.assertEqual(search_characters(db), ["开拓者"])

    def test_map_triggered_non_main_mission_world(self):
        texts = json.loads((self.root / "TextMap/TextMapCHS.json").read_text(encoding="utf-8"))
        texts.update({"8100": "星穹列车", "8001": "小助理的测试台词"})
        self.write("TextMap/TextMapCHS.json", texts)
        worlds = json.loads((self.root / "ExcelOutput/WorldDataConfig.json").read_text(encoding="utf-8"))
        worlds.append({"ID": 100, "WorldName": {"Hash": 8100}})
        self.write("ExcelOutput/WorldDataConfig.json", worlds)
        self.write("ExcelOutput/MazePlane.json", [{"PlaneID": 10000, "WorldID": 100}])
        sentences = json.loads((self.root / "ExcelOutput/TalkSentenceConfig.json").read_text(encoding="utf-8"))
        sentences.append({"TalkSentenceID": 8001, "TalkSentenceText": {"Hash": 8001}, "TextmapTalkSentenceName": {"Hash": 4}})
        self.write("ExcelOutput/TalkSentenceConfig.json", sentences)
        act = "Config/Level/Mission/5040480/Act/Act504048001.json"
        self.write("ExcelOutput/PerformanceE.json", [{"PerformanceID": 504048001, "PerformancePath": act}])
        self.simple_perf(act, [8001])
        self.write(
            "Config/Level/NPCDialogue/P10000/F10000003_G175/DialogueMain_F10000003_G175_N400001.json",
            {"OnStartSequece": [{"TaskList": [{"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "E", "PerformanceID": 504048001}]}]},
        )

        db = Path(self.temp.name) / "map-world.db"
        import_data(self.root, db)
        self.assertEqual(get_mission(db, "5040480")["mission"]["world"], "星穹列车")

    def test_slim_catalog_and_character_search(self):
        texts = json.loads((self.root / "TextMap/TextMapCHS.json").read_text(encoding="utf-8"))
        sentences = json.loads((self.root / "ExcelOutput/TalkSentenceConfig.json").read_text(encoding="utf-8"))
        talk_items: list[dict] = []
        base_id = 30000
        named_speakers = [("瓦尔特", 2), ("三月七", 2), ("小机器人", 2), ("尼古莱", 1)]
        for i in range(401):
            named_speakers.append((f"路人甲{i:03d}", 2))
        for idx, (spk, repeat) in enumerate(named_speakers):
            spk_hash = base_id + idx * 10
            texts[str(spk_hash)] = spk
            for rep in range(repeat):
                sid = base_id + idx * 10 + 1 + rep
                texts[str(sid)] = f"{spk}台词{rep}"
                sentences.append({"TalkSentenceID": sid, "TalkSentenceText": {"Hash": sid}, "TextmapTalkSentenceName": {"Hash": spk_hash}})
                talk_items.append({"TalkSentenceID": sid})
        self.write("TextMap/TextMapCHS.json", texts)
        self.write("ExcelOutput/TalkSentenceConfig.json", sentences)
        self.write("Config/Level/Mission/1/Act/Act1.json", {"OnStartSequece": [{"TaskList": [
            {"$type": "RPG.GameCore.PlayAndWaitSimpleTalk", "SimpleTalkList": talk_items},
        ]}]})

        db = Path(self.temp.name) / "characters.db"
        import_data(self.root, db)
        slim = get_catalog(db, full=False)
        self.assertNotIn("missions", slim)
        self.assertNotIn("stats", slim)
        self.assertEqual(len(slim["characters"]), 400)
        self.assertEqual(slim["total_characters"], 405)
        self.assertNotIn("尼古莱", slim["characters"])
        full = get_catalog(db)
        self.assertIn("missions", full)
        self.assertIn("stats", full)
        self.assertEqual(search_characters(db, "尼古莱"), ["尼古莱"])
        self.assertEqual(search_characters(db, "老杨"), ["瓦尔特"])
        xiao = search_characters(db, "小")
        self.assertEqual(xiao[0], "小机器人")

    def test_indexed_literal_matches_keep_title_and_legacy_results(self):
        db = Path(self.temp.name) / "indexed.db"
        import_data(self.root, db)
        # The title can change independently of the dialogue index.
        with open_db(db, readonly=False) as conn:
            conn.execute("UPDATE missions SET name='列车的新任务' WHERE id='1'")
        queries = ["新任务", "星穹列车", "欢迎来到星穹列车。", "老杨", "三月七", "我选择", "《列车的新任务》", "车", "列 车"]
        current = [lexical_search(db, q) for q in queries]
        self.assertTrue(current[0] and current[0][0]["matched_field"] == "mission")
        with open_db(db, readonly=False) as conn:
            conn.execute("DELETE FROM info WHERE key='importer_version'")
        self.assertEqual(current, [lexical_search(db, q) for q in queries])

    def test_matching_missions_exact_and_filters(self):
        texts = json.loads((self.root / "TextMap/TextMapCHS.json").read_text(encoding="utf-8"))
        texts.update({
            "9001": "失控",
            "9002": "星际·和平！公司",
            "9003": "雅利洛-Ⅵ",
            "9004": "匹诺康尼",
            "9005": "别让它失控了。",
            "9006": "任务二台词",
            "9007": "公司台词",
        })
        self.write("TextMap/TextMapCHS.json", texts)
        worlds = json.loads((self.root / "ExcelOutput/WorldDataConfig.json").read_text(encoding="utf-8"))
        worlds.extend([{"ID": 10, "WorldName": {"Hash": 9003}}, {"ID": 20, "WorldName": {"Hash": 9004}}])
        self.write("ExcelOutput/WorldDataConfig.json", worlds)
        missions = json.loads((self.root / "ExcelOutput/MainMission.json").read_text(encoding="utf-8"))
        missions.extend([
            {"MainMissionID": 2011101, "Name": {"Hash": 9001}, "WorldID": 10, "Type": "Main"},
            {"MainMissionID": 2099999, "Name": {"Hash": 9002}, "WorldID": 20, "Type": "Branch"},
        ])
        self.write("ExcelOutput/MainMission.json", missions)
        sentences = json.loads((self.root / "ExcelOutput/TalkSentenceConfig.json").read_text(encoding="utf-8"))
        sentences.extend([
            {"TalkSentenceID": 9005, "TalkSentenceText": {"Hash": 9005}, "TextmapTalkSentenceName": {"Hash": 4}},
            {"TalkSentenceID": 9006, "TalkSentenceText": {"Hash": 9006}, "TextmapTalkSentenceName": {"Hash": 4}},
            {"TalkSentenceID": 9007, "TalkSentenceText": {"Hash": 9007}, "TextmapTalkSentenceName": {"Hash": 4}},
        ])
        self.write("ExcelOutput/TalkSentenceConfig.json", sentences)
        self.simple_perf("Config/Level/Mission/1/Act/Act1.json", [9005])
        self.simple_perf("Config/Level/Mission/2011101/Act/Act201110101.json", [9006])
        self.simple_perf("Config/Level/Mission/2099999/Act/Act209999901.json", [9007])

        db = Path(self.temp.name) / "matching.db"
        import_data(self.root, db)
        self.assertEqual(matching_missions(db, "失控")[0]["mission_id"], "2011101")
        self.assertEqual(matching_missions(db, "《失控》")[0]["mission_id"], "2011101")
        self.assertEqual(matching_missions(db, "星际和平公司")[0]["mission_id"], "2099999")
        self.assertEqual(matching_missions(db, "失控", filters={"world": "匹诺康尼"}), [])
        self.assertEqual(matching_missions(db, "失控", filters={"world": "雅利洛-Ⅵ"})[0]["mission_id"], "2011101")
        self.assertEqual(matching_missions(db, "失控", {"character": "老杨"}), [])
        self.assertEqual(matching_missions(db, "失控", {"character": "三月"})[0]["line_count"], 1)
        self.assertEqual(matching_missions(db, "这是一句无关的台词"), [])
        with open_db(db, readonly=False) as conn:
            conn.execute("UPDATE missions SET name='失控' WHERE id='2099999'")
        self.assertEqual({m["mission_id"] for m in matching_missions(db, "失控")}, {"2011101", "2099999"})
        self.assertEqual(matching_missions(db, "失控", {"world": "匹诺康尼"})[0]["mission_id"], "2099999")

    def test_xxhash64_and_timeline_tier1a_recovery(self):
        self.assertEqual(xxhash64(b""), 0xEF46DB3751D8E999)
        self.assertEqual(xxhash64(b"a"), 0xD24EC4F1A98C6E5B)
        actor_a = "TalkSentenceName_SpeakerA"
        actor_b = "TalkSentenceName_SpeakerB"
        hash_a = xxhash64(actor_a.encode("utf-8"))
        hash_b = xxhash64(actor_b.encode("utf-8"))

        texts = json.loads((self.root / "TextMap/TextMapCHS.json").read_text(encoding="utf-8"))
        texts.update({
            str(hash_a): "角色甲",
            str(hash_b): "角色乙",
            "146789801": "锚点前一句",
            "146789901": "跨百位前一句",
            "146790001": "跨百位后一句",
            "146790101": "空白Actor应拒绝",
            "146790201": "错误Actor应拒绝",
            "146790301": "右锚点一句",
        })
        self.write("TextMap/TextMapCHS.json", texts)
        self.write("ExcelOutput/MainMission.json", [
            {"MainMissionID": 1043701, "Name": {"Hash": 1}, "WorldID": 3, "ChapterID": 2, "Type": "Main"},
        ])
        self.write("ExcelOutput/TalkSentenceConfig.json", [
            {"TalkSentenceID": 146789801, "TalkSentenceText": {"Hash": 146789801}, "TextmapTalkSentenceName": {"Hash": hash_a}},
            {"TalkSentenceID": 146789901, "TalkSentenceText": {"Hash": 146789901}, "TextmapTalkSentenceName": {"Hash": hash_b}},
            {"TalkSentenceID": 146790001, "TalkSentenceText": {"Hash": 146790001}, "TextmapTalkSentenceName": {"Hash": hash_b}},
            {"TalkSentenceID": 146790101, "TalkSentenceText": {"Hash": 146790101}, "TextmapTalkSentenceName": {"Hash": hash_b}},
            {"TalkSentenceID": 146790201, "TalkSentenceText": {"Hash": 146790201}, "TextmapTalkSentenceName": {"Hash": hash_b}},
            {"TalkSentenceID": 146790301, "TalkSentenceText": {"Hash": 146790301}, "TextmapTalkSentenceName": {"Hash": hash_a}},
        ])
        self.write("Config/Level/Mission/1043701/Act/Act104370101.json", {"OnStartSequece": [
            {"TaskList": [{"$type": "RPG.GameCore.PlayAndWaitSimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 146789801}]}]},
        ]})
        self.write("Story/Discussion/Mission/1043701/DS104370102.json", {"OnStartSequece": [
            {"TaskList": [{"$type": "RPG.GameCore.PlayTimeline", "TimelineName": "DS10437010201.playable"}]},
        ]})
        self.write("Story/Discussion/Mission/1043701/DS104370103.json", {"OnStartSequece": [
            {"TaskList": [{"$type": "RPG.GameCore.PlayTimeline", "TimelineName": "DS10437010301.playable"}]},
        ]})
        self.write("Story/Discussion/Mission/1043701/DS104370104.json", {"OnStartSequece": [
            {"TaskList": [{"$type": "RPG.GameCore.PlayTimeline", "TimelineName": "DS10437010401.playable"}]},
        ]})
        self.write("Story/Discussion/Mission/1043701/DS104370105.json", {"OnStartSequece": [
            {"TaskList": [{"$type": "RPG.GameCore.PlayTimeline", "TimelineName": "DS10437010501.playable"}]},
        ]})
        self.write("Config/Level/Mission/1043701/Act/Act104370106.json", {"OnStartSequece": [
            {"TaskList": [{"$type": "RPG.GameCore.PlayAndWaitSimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 146790301}]}]},
        ]})
        self.write("ExcelOutput/PerformanceSkipFlagD.json", [
            {"PerformanceID": 104370102, "ActorList": [actor_b]},
            {"PerformanceID": 104370103, "ActorList": [actor_b]},
            {"PerformanceID": 104370104, "ActorList": []},
            {"PerformanceID": 104370105, "ActorList": [actor_a]},
        ])

        db = Path(self.temp.name) / "tier1a.db"
        stats = import_data(self.root, db)
        with open_db(db) as conn:
            recovered_sids = {r[0] for r in conn.execute("SELECT sentence_id FROM lines WHERE mission_id='1043701'")}
        self.assertIn("146789901", recovered_sids)
        self.assertIn("146790001", recovered_sids)
        self.assertNotIn("146790101", recovered_sids)
        self.assertNotIn("146790201", recovered_sids)
        self.assertEqual(stats["source_quality_audit"]["timeline_recovery_tiers"]["1A-sand"], 2)

    def test_timeline_tier1b_recovery_and_ambiguity_rejection(self):
        a1 = "TalkSentenceName_UniqueOne"
        a2 = "TalkSentenceName_UniqueTwo"
        a_amb = "TalkSentenceName_Ambiguous"
        h1, h2, h_amb = (xxhash64(x.encode("utf-8")) for x in (a1, a2, a_amb))

        texts = json.loads((self.root / "TextMap/TextMapCHS.json").read_text(encoding="utf-8"))
        texts.update({
            str(h1): "角色一", str(h2): "角色二", str(h_amb): "角色三",
            "146788001": "锚点基准",
            "146791001": "纯演出连续一", "146791101": "一如初见",
            "146792001": "同章唯一精确匹配",
            "146793001": "歧义甲", "146793101": "歧义乙",
        })
        self.write("TextMap/TextMapCHS.json", texts)
        self.write("ExcelOutput/MainMission.json", [
            {"MainMissionID": 1043701, "Name": {"Hash": 1}, "WorldID": 3, "ChapterID": 2, "Type": "Main"},
            {"MainMissionID": 1043714, "Name": {"Hash": 1}, "WorldID": 3, "ChapterID": 2, "Type": "Main"},
            {"MainMissionID": 1043715, "Name": {"Hash": 1}, "WorldID": 3, "ChapterID": 2, "Type": "Main"},
        ])
        self.write("ExcelOutput/TalkSentenceConfig.json", [
            {"TalkSentenceID": 146788001, "TalkSentenceText": {"Hash": 146788001}, "TextmapTalkSentenceName": {"Hash": h1}},
            {"TalkSentenceID": 146791001, "TalkSentenceText": {"Hash": 146791001}, "TextmapTalkSentenceName": {"Hash": h1}},
            {"TalkSentenceID": 146791101, "TalkSentenceText": {"Hash": 146791101}, "TextmapTalkSentenceName": {"Hash": h2}},
            {"TalkSentenceID": 146792001, "TalkSentenceText": {"Hash": 146792001}, "TextmapTalkSentenceName": {"Hash": h1}},
            {"TalkSentenceID": 146792002, "TalkSentenceText": {"Hash": 146792001}, "TextmapTalkSentenceName": {"Hash": h2}},
            {"TalkSentenceID": 146793001, "TalkSentenceText": {"Hash": 146793001}, "TextmapTalkSentenceName": {"Hash": h_amb}},
            {"TalkSentenceID": 146793101, "TalkSentenceText": {"Hash": 146793101}, "TextmapTalkSentenceName": {"Hash": h_amb}},
        ])
        self.simple_perf("Config/Level/Mission/1043701/Act/Act104370101.json", [146788001])
        self.write("Story/Discussion/Mission/1043714/DS104371401.json", {"OnStartSequece": [
            {"TaskList": [{"$type": "RPG.GameCore.PlayTimeline", "TimelineName": "DS10437140101.playable"}]},
        ]})
        self.write("Story/Discussion/Mission/1043714/DS104371402.json", {"OnStartSequece": [
            {"TaskList": [{"$type": "RPG.GameCore.PlayTimeline", "TimelineName": "DS10437140201.playable"}]},
        ]})
        self.write("Story/Discussion/Mission/1043714/DS104371403.json", {"OnStartSequece": [
            {"TaskList": [{"$type": "RPG.GameCore.PlayTimeline", "TimelineName": "DS10437140301.playable"}]},
        ]})
        self.write("Story/Discussion/Mission/1043715/DS104371501.json", {"OnStartSequece": [
            {"TaskList": [{"$type": "RPG.GameCore.PlayTimeline", "TimelineName": "DS10437150101.playable"}]},
        ]})
        self.write("ExcelOutput/PerformanceSkipFlagD.json", [
            {"PerformanceID": 104371401, "ActorList": [a1]},
            {"PerformanceID": 104371402, "ActorList": [a2]},
            {"PerformanceID": 104371403, "ActorList": [a1, a2]},
            {"PerformanceID": 104371501, "ActorList": [a_amb]},
        ])

        db = Path(self.temp.name) / "tier1b.db"
        stats = import_data(self.root, db)
        with open_db(db) as conn:
            m14 = {r[0] for r in conn.execute("SELECT sentence_id FROM lines WHERE mission_id='1043714'")}
            m15 = {r[0] for r in conn.execute("SELECT sentence_id FROM lines WHERE mission_id='1043715'")}
        self.assertEqual(m14, {"146791001", "146791101", "146792001", "146792002"})
        self.assertEqual(m15, set())
        self.assertEqual(stats["source_quality_audit"]["timeline_recovery_tiers"], {"1B-run": 2, "1B-uniq": 1})

    def test_named_timeline_captions_preserve_order_and_ignore_unreviewed_names(self):
        self.add_mission_with_sentences(1010302, [])
        for name in ("CS_Chap01_Act050", "CS_Chap01_Act999"):
            self.write(f"Config/CutSceneCaption/{name}_Caption.json", {
                "CaptionList": [{"CaptionTextID": {"Hash": n}} for n in (11, 12)]
            })
        self.write("Config/Level/Mission/1010302/Act/Act101030204.json", {
            "OnStartSequece": [{"TaskList": [
                {"$type": "RPG.GameCore.PlayTimeline", "TimelineName": name}
                for name in ("CS_Chap01_Act050", "CS_Chap01_Act050", "CS_Chap01_Act999", "../CS_Chap01_Act050")
            ]}]
        })
        db = Path(self.temp.name) / "timeline-captions.db"
        import_data(self.root, db)
        lines = get_mission(db, "1010302")["lines"]
        self.assertEqual([(line["sentence_id"], line["text"]) for line in lines], [
            ("caption:CS_Chap01_Act050:0", BASE_TEXTS["11"]),
            ("caption:CS_Chap01_Act050:1", BASE_TEXTS["12"]),
        ])

    def test_reviewed_clips_use_playback_order_and_preserve_explicit_owners(self):
        ids = [103447911, 103447912, 103447913, 103447914, *range(103447111, 103447122),
               *range(103447211, 103447215), 103447215, 103447311, 103447611]
        self.add_mission_with_sentences(1034212, [(n, f"片段{n}") for n in ids])
        for slot in (2, 3, 4, 5, 8):
            stem = f"Story/Discussion/Mission/1034212/DS1034212{slot:02d}"
            self.write(stem + ".json", {"OnStartSequece": [{"TaskList": [{
                "$type": "RPG.GameCore.PlayTimeline",
                "TimelineName": stem + ("02.playable" if slot == 8 else "01.playable"),
            }]}]})
        self.simple_perf("Config/Level/Mission/1/Act/Act2.json", [103447311])
        db = Path(self.temp.name) / "reviewed.db"
        import_data(self.root, db)
        lines = get_mission(db, "1034212")["lines"]
        self.assertEqual([int(line["sentence_id"]) for line in lines], [
            103447911, 103447912, *range(103447111, 103447122), 103447913, 103447914,
            *range(103447211, 103447215),
        ])
        with open_db(db) as conn:
            self.assertEqual([r[0] for r in conn.execute(
                "SELECT mission_id FROM lines WHERE sentence_id='103447311'"
            )], ["1"])

    def test_death_banana_clips_follow_voice_order_across_parallel_mission_groups(self):
        starts = [103447011, 103447911, 103447111, 103447913, 103447311,
                  103447411, 103447511, 103447611, 103447711, 103447811]
        lengths = [7, 2, 11, 2, 11, 17, 2, 1, 2, 5]
        ids = [sid for first, count in zip(starts, lengths) for sid in range(first, first + count)]
        ids.extend(range(103447211, 103447215))
        self.add_mission_with_sentences(1034212, [(n, f"场景 {n}") for n in ids])
        for slot in range(1, 11):
            stem = f"Story/Discussion/Mission/1034212/DS1034212{slot:02d}"
            self.write(stem + ".json", {"OnStartSequece": [{"TaskList": [{
                "$type": "RPG.GameCore.PlayTimeline", "TimelineName": stem + "01.playable",
            }]}]})
        db = Path(self.temp.name) / "voice-order.db"
        import_data(self.root, db)
        with open_db(db) as conn:
            ranks = conn.execute("SELECT script FROM script_order WHERE mission_id='1034212' ORDER BY rank")
            self.assertEqual([Path(r[0]).stem[-2:] for r in ranks], [f"{i:02d}" for i in range(1, 11)])
        lines = get_mission(db, "1034212")["lines"]
        self.assertEqual([int(l["sentence_id"]) for l in lines if l["position"] == 0], starts)
        self.assertEqual(len(lines), 64)

    def test_play_video_captions_container_dedup_and_order(self):
        texts = json.loads((self.root / "TextMap/TextMapCHS.json").read_text(encoding="utf-8"))
        texts.update({"201": "动画第一句", "202": "动画第二句"})
        self.write("TextMap/TextMapCHS.json", texts)
        self.write("ExcelOutput/VideoConfig.json", [
            {"VideoID": 500, "CaptionPath": "Config/CutSceneCaption/CS_Test_Caption.json"},
        ])
        self.write("Config/CutSceneCaption/CS_Test_Caption.json", {
            "CaptionList": [
                {"CaptionTextID": {"Hash": 201}},
                {"CaptionTextID": {"Hash": 202}},
            ],
        })
        self.write("ExcelOutput/PerformanceVideo.json", [
            {"PerformanceID": 10000199, "PerformancePath": "Config/Level/Mission/1/Act/Act10000199.json", "PlaneID": 0},
        ])
        self.write("Config/Level/Mission/1/MissionInfo_1.json", {
            "MainMissionID": 1,
            "StartSubMissionList": [101],
            "FinishSubMissionList": [102],
            "SubMissionList": [
                {"ID": 101, "TakeType": "Auto", "MissionJsonPath": "Config/Level/Mission/1/Mission_101.json"},
                {"ID": 102, "TakeType": "AnySequence", "TakeParamIntList": [101], "MissionJsonPath": "Config/Level/Mission/1/Mission_102.json"},
            ],
        })
        self.write("Config/Level/Mission/1/Mission_101.json", {"OnStartSequece": [
            {"TaskList": [{"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "E", "PerformanceID": 10000101}]},
        ]})
        self.write("Config/Level/Mission/1/Mission_102.json", {"OnStartSequece": [
            {"TaskList": [{"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "PlayVideo", "PerformanceID": 10000199}]},
        ]})
        self.write("ExcelOutput/PerformanceE.json", [
            {"PerformanceID": 10000101, "PerformancePath": "Config/Level/Mission/1/Act/Act1.json"},
        ])
        self.write("Config/Level/Mission/1/Act/Act10000199.json", {"OnStartSequece": [
            {"TaskList": [
                {"$type": "RPG.GameCore.RandomConfig", "TaskList": [
                    {"$type": "RPG.GameCore.PlayVideo", "VideoID": 500},
                ]},
                {"$type": "RPG.GameCore.PlayVideo", "VideoID": 500},
                {"$type": "RPG.GameCore.PlaySimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 10}]},
            ]},
        ]})

        db = Path(self.temp.name) / "captions.db"
        stats = import_data(self.root, db)
        update_script_order(db, self.root)
        with open_db(db) as conn:
            caps = [dict(r) for r in conn.execute(
                "SELECT sentence_id, kind, speaker, text, chunk_id FROM lines WHERE script LIKE '%Act10000199%' ORDER BY position"
            )]
            ranks = dict(conn.execute("SELECT script, rank FROM script_order WHERE mission_id='1'"))
        self.assertEqual([(c["sentence_id"], c["kind"], c["speaker"], c["text"]) for c in caps], [
            ("caption:500:0", "caption", "", "动画第一句"),
            ("caption:500:1", "caption", "", "动画第二句"),
            ("10", "dialogue", "三月七", "欢迎来到星穹列车。"),
        ])
        self.assertEqual(caps[0]["chunk_id"], caps[1]["chunk_id"])
        self.assertNotEqual(caps[0]["chunk_id"], caps[2]["chunk_id"])
        self.assertEqual(stats["source_quality_audit"]["caption_stats"]["imported_caption_lines"], 2)
        self.assertLess(ranks["Config/Level/Mission/1/Act/Act1.json"], ranks["Config/Level/Mission/1/Act/Act10000199.json"])

    def test_missing_video_file_requires_exact_video_path_and_complete_text_digest(self):
        from backend.data import DatasetBuilder

        builder = DatasetBuilder(self.root, None)
        path = "Config/CutSceneCaption/CS_Check_Caption.json"
        builder.video_captions = {"501": path, "502": path}
        builder.caption_fallbacks = {path: {
            "video_ids": [501], "source": "srt", "hashes": ["12", "11"],
            "sha256": hashlib.sha256((BASE_TEXTS["12"] + "\n" + BASE_TEXTS["11"]).encode()).hexdigest(),
        }}
        task = {"$type": "RPG.GameCore.PlayVideo", "VideoID": 501}
        self.assertEqual(builder._extract_video_captions(task), [(0, BASE_TEXTS["12"]), (1, BASE_TEXTS["11"])])
        self.assertEqual(builder._extract_video_captions(dict(task, VideoID=502)), [])
        self.assertEqual(builder.caption_stats["fallback_mismatch"], 0)
        builder._extract_video_captions(dict(task, VideoID=502), count_stats=True)
        builder._extract_video_captions(dict(task, VideoID=502), count_stats=True)
        builder.texts["11"] = "变更"
        self.assertEqual(builder._extract_video_captions(task, "changed", count_stats=True), [])
        del builder.texts["11"]
        self.assertEqual(builder._extract_video_captions(task, "missing", count_stats=True), [])
        self.assertEqual(builder.caption_stats["fallback_mismatch"], 3)
        self.assertEqual([i["reason"] for i in builder.caption_issues], ["video_id", "text_digest", "missing_text"])
        self.assertEqual(builder.caption_stats["missing_caption_file"], 0)
        builder.video_captions["503"] = "Config/CutSceneCaption/Unknown.json"
        builder._extract_video_captions(dict(task, VideoID=503), count_stats=True)
        self.assertEqual(builder.caption_stats["missing_caption_file"], 1)
        builder.texts["11"] = BASE_TEXTS["11"]
        self.write(path, {"CaptionList": [{"CaptionTextID": {"Hash": 10}}]})
        self.assertEqual(builder._extract_video_captions(task), [(0, BASE_TEXTS["10"])])

    def test_reviewed_battle_qte_and_ending_replay(self):
        for mid in (1033807, 1043677, 1054703):
            self.add_mission_with_sentences(mid, [])
        path = "Config/CutSceneCaption/CS_Test_Caption.json"
        self.write(path, {"CaptionList": [{"CaptionTextID": {"Hash": 11}}]})
        self.write("ExcelOutput/VideoConfig.json", [
            {"VideoID": vid, "CaptionPath": path} for vid in (3760, 4670, 4680, 5613, 5614, 5617)
        ])

        def clip(script, *tasks):
            self.write(script, {"OnStartSequece": [{"TaskList": list(tasks)}]})

        def play(vid):
            return {"$type": "RPG.GameCore.PlayVideo", "VideoID": vid}

        clip("Story/BattlePerformance/10307040/BattlePerform1030704001.json",
             {"$type": "RPG.GameCore.BattlePlayVideo", "VideoID": 3760})
        clip("Config/Level/Mission/1043677/Act/Act104367701.json", play(4670), play(4680))
        clip("Config/Level/Mission/1043677/Act/Act104367702.json", play(4680))
        clip("Config/Level/Mission/1054703/Act/Act105470317.json", {
            "$type": "changed", "outro": 5614, "intro": 5613, "loop": 5617, "extra": [{}],
            "panel": "UI/Talk/Qte/QTEPanel_CS_Chap05_Act641.prefab",
        })
        clip("Config/Level/Mission/1054703/Act/Act105470318.json", play(5614))
        anchor = "Story/Mission/1054703/Story105470316.json"
        self.simple_perf(anchor, [10])
        self.write("ExcelOutput/PerformanceC.json", [{"PerformanceID": 105470316, "PerformancePath": anchor}])
        self.write("Config/Level/Mission/1054703/MissionInfo_1054703.json", {
            "MainMissionID": 1054703, "StartSubMissionList": [105470301], "FinishSubMissionList": [105470301],
            "SubMissionList": [{"ID": 105470301, "TakeType": "Auto",
                                "MissionJsonPath": "Config/Level/Mission/1054703/Mission_105470301.json"}],
        })
        clip("Config/Level/Mission/1054703/Mission_105470301.json",
             {"$type": "RPG.GameCore.TriggerPerformance", "PerformanceType": "C", "PerformanceID": 105470316})
        db = Path(self.temp.name) / "reviewed-captions.db"
        import_data(self.root, db)
        with open_db(db) as conn:
            ordered = [r[0] for r in conn.execute(
                "SELECT script FROM script_order WHERE mission_id='1054703' ORDER BY rank")]
            self.assertEqual(ordered, [anchor, "Config/Level/Mission/1054703/Act/Act105470317.json",
                                       "Config/Level/Mission/1054703/Act/Act105470318.json"])
            actual = [tuple(r) for r in conn.execute(
                "SELECT mission_id, sentence_id FROM lines WHERE kind='caption' ORDER BY mission_id, script, position")]
        self.assertEqual(actual, [
            ("1033807", "caption:3760:0"), ("1043677", "caption:4670:0"), ("1043677", "caption:4680:0"),
            ("1054703", "caption:5613:0"), ("1054703", "caption:5614:0"),
        ])

    def test_caption_audit_reports_unrecognized_qte_and_missing_text(self):
        from backend.data_maintenance import audit_database

        self.add_mission_with_sentences(1054703, [])
        self.write("ExcelOutput/VideoConfig.json", [
            {"VideoID": 3780, "CaptionPath": "Config/CutSceneCaption/CS_Chap03_Act131_Caption.json"},
        ])
        self.write("Config/Level/Mission/1054703/Act/Act105470317.json", {"OnStartSequece": [{"TaskList": [
            {"$type": "changed", "intro": 5613, "loop": 5617, "outro": 5614, "panel": "other.prefab"},
            {"$type": "RPG.GameCore.PlayVideo", "VideoID": 3780},
        ]}]})
        db = Path(self.temp.name) / "mismatch.db"
        import_data(self.root, db)
        audit = audit_database(db)
        self.assertTrue({"fallback_mismatch", "qte_unrecognized"} <= set(audit["warnings"]))
        quality = audit["source_quality_audit"]
        self.assertEqual(quality["caption_stats"]["missing_caption_file"], 0)
        self.assertEqual([(e["video_id"], e["reason"]) for e in quality["caption_issues"]],
                         [("5613", "qte_unrecognized"), ("3780", "missing_text")])

    def test_unnamed_mission_plane_world_override_and_conflict_audit(self):
        texts = json.loads((self.root / "TextMap/TextMapCHS.json").read_text(encoding="utf-8"))
        texts.update({"301": "翁法罗斯", "302": "哀丽秘榭", "303": "有名冲突任务"})
        self.write("TextMap/TextMapCHS.json", texts)
        self.write("ExcelOutput/WorldDataConfig.json", [
            {"ID": 401, "WorldName": {"Hash": 3}},
            {"ID": 404, "WorldName": {"Hash": 301}},
        ])
        self.write("ExcelOutput/MazePlane.json", [
            {"PlaneID": 10441, "WorldID": 404, "PlaneName": {"Hash": 302}},
        ])
        self.write("ExcelOutput/MainMission.json", [
            {"MainMissionID": 1, "Name": {"Hash": 1}, "WorldID": 401, "ChapterID": 2, "Type": "Main"},
            {"MainMissionID": 4340180, "WorldID": 401, "Type": "Branch"},
            {"MainMissionID": 2031001, "Name": {"Hash": 303}, "WorldID": 401, "Type": "Branch"},
        ])
        self.write("ExcelOutput/PerformanceDS.json", [
            {"PerformanceID": 434018001, "PerformancePath": "Story/Discussion/Mission/4340180/DS434018001.json", "PlaneID": 10441},
            {"PerformanceID": 203100101, "PerformancePath": "Story/Discussion/Mission/2031001/DS203100101.json", "PlaneID": 10441},
        ])
        self.simple_perf("Story/Discussion/Mission/4340180/DS434018001.json", [10])
        self.simple_perf("Story/Discussion/Mission/2031001/DS203100101.json", [16])

        db = Path(self.temp.name) / "world_override.db"
        stats = import_data(self.root, db)
        with open_db(db) as conn:
            m_unnamed = dict(conn.execute("SELECT name, world FROM missions WHERE id='4340180'").fetchone())
            m_named = dict(conn.execute("SELECT name, world FROM missions WHERE id='2031001'").fetchone())
        self.assertEqual(m_unnamed["world"], "翁法罗斯")
        self.assertTrue(m_unnamed["name"].startswith("翁法罗斯 · "))
        self.assertEqual(m_named, {"name": "有名冲突任务", "world": "匹诺康尼"})
        conflicts = stats["source_quality_audit"]["world_conflict_samples"]
        self.assertEqual([(c["mission_id"], c["mission_world"], c["map_world"]) for c in conflicts], [
            ("2031001", "匹诺康尼", "翁法罗斯"),
        ])

    def test_timeline_fingerprints_skip_claimed_and_packed_namespaces(self):
        actor_a = "TalkSentenceName_PackedActor"
        hash_a = xxhash64(actor_a.encode("utf-8"))
        texts = json.loads((self.root / "TextMap/TextMapCHS.json").read_text(encoding="utf-8"))
        texts.update({
            str(hash_a): "角色丙",
            "156000101": "已匹配的一句",
            "156020601": "属于另一个打包任务的台词",
        })
        self.write("TextMap/TextMapCHS.json", texts)
        self.write("ExcelOutput/MainMission.json", [
            {"MainMissionID": 1054600, "Name": {"Hash": 1}, "WorldID": 3, "ChapterID": 2, "Type": "Main"},
            {"MainMissionID": 1054602, "Name": {"Hash": 1}, "WorldID": 3, "ChapterID": 2, "Type": "Main"},
        ])
        self.write("ExcelOutput/TalkSentenceConfig.json", [
            {"TalkSentenceID": 156000101, "TalkSentenceText": {"Hash": 156000101}, "TextmapTalkSentenceName": {"Hash": hash_a}},
            {"TalkSentenceID": 156020601, "TalkSentenceText": {"Hash": 156020601}, "TextmapTalkSentenceName": {"Hash": hash_a}},
        ])
        self.write("ExcelOutput/PerformanceDS.json", [
            {"PerformanceID": 105460001, "PerformancePath": "Story/Discussion/Mission/1054600/DS105460001.json"},
            {"PerformanceID": 105460002, "PerformancePath": "Story/Discussion/Mission/1054600/DS105460002.json"},
        ])
        self.write("ExcelOutput/PerformanceSkipFlagD.json", [
            {"PerformanceID": 105460001, "ActorList": [actor_a]},
            {"PerformanceID": 105460002, "ActorList": [actor_a]},
        ])
        for i in (1, 2):
            self.write(f"Story/Discussion/Mission/1054600/DS10546000{i}.json", {"OnStartSequece": [
                {"TaskList": [{"$type": "RPG.GameCore.PlayTimeline", "TimelineName": f"DS10546000{i}01.playable"}]},
            ]})

        db = Path(self.temp.name) / "packed_ns.db"
        stats = import_data(self.root, db)
        with open_db(db) as conn:
            m0 = [dict(r) for r in conn.execute("SELECT script, sentence_id FROM lines WHERE mission_id='1054600'")]
            m2 = [dict(r) for r in conn.execute("SELECT script, sentence_id FROM lines WHERE mission_id='1054602'")]
        self.assertEqual(m0, [{"script": "Story/Discussion/Mission/1054600/DS105460001.json::timeline-1560001", "sentence_id": "156000101"}])
        self.assertEqual(m2, [{"script": "Recovered/Mission/1054602/1560206.json", "sentence_id": "156020601"}])
        self.assertEqual(stats["source_quality_audit"]["timeline_recovery_tiers"], {})


if __name__ == "__main__":
    unittest.main()


def test_first_48_order_retires_when_scene_scripts_change():
    from backend.mission_order import _early_48_order, _reviewed_48_order

    mid = "1054802"
    groups = [f"Recovered/Mission/{mid}/15802{i:02d}.json" for i in range(47) if i != 34]
    order = _early_48_order(mid, groups[::-1])
    assert list(order) == groups
    assert all(source == "provisional_48" for _, source in order.values())
    assert not _early_48_order(mid, groups[:-1])
    assert not _early_48_order(mid, groups + [f"Story/Mission/{mid}/Story105480250.json"])
    assert not _reviewed_48_order(mid, groups)
    reviewed = _reviewed_48_order(mid, [
        "Story/Discussion/Mission/1054802/DS105480200.json",
        "Story/Discussion/Mission/1054802/DS105480205.json",
        "Recovered/Mission/1054802/1580202.json",
        "Recovered/Mission/1054802/1580414.json",
    ])
    assert reviewed["Story/Discussion/Mission/1054802/DS105480205.json"][0] < reviewed["Recovered/Mission/1054802/1580202.json"][0]
    assert reviewed["Recovered/Mission/1054802/1580414.json"][1] == "optional_sub_mission"


def test_verified_message_section_and_cross_script_edges(tmp_path):
    root = tmp_path / "src"
    def write(rel, obj):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")

    write("TextMap/TextMapCHS.json", {
        "1": "「祂」的盲点", "2": "开拓", "3": "二相乐园",
        "10": "丹恒", "11": "开拓者",
        "100": "前段台词", "101": "后段台词",
        "200": "你没事吧？", "201": "没事", "202": "我没事。", "203": "我在对面", "204": "我在对面。", "205": "注意安全。",
        "300": "仿佛昔日又重来", "301": "前往无名域。", "302": "决定好了。", "303": "再犹豫片刻。", "304": "再想想。",
        "305": "果断前进。", "306": "犹豫并无意义。",
    })
    write("ExcelOutput/MainMission.json", [
        {"MainMissionID": 1054802, "Name": {"Hash": 1}, "WorldID": 1, "ChapterID": 1, "Type": "Main"},
        {"MainMissionID": 1054804, "Name": {"Hash": 300}, "WorldID": 1, "ChapterID": 1, "Type": "Main"},
    ])
    write("ExcelOutput/MissionChapterConfig.json", [{"ID": 1, "ChapterName": {"Hash": 2}, "StageName": {"Hash": 3}}])
    write("ExcelOutput/WorldDataConfig.json", [{"ID": 1, "WorldName": {"Hash": 3}}])
    write("ExcelOutput/TalkSentenceConfig.json", [
        {"TalkSentenceID": 158021400, "TalkSentenceText": {"Hash": 100}, "TextmapTalkSentenceName": {"Hash": 11}},
        {"TalkSentenceID": 158021404, "TalkSentenceText": {"Hash": 101}, "TextmapTalkSentenceName": {"Hash": 11}},
        {"TalkSentenceID": 158040402, "TalkSentenceText": {"Hash": 301}},
        {"TalkSentenceID": 158040403, "TalkSentenceText": {"Hash": 302}, "TextmapTalkSentenceName": {"Hash": 11}},
        {"TalkSentenceID": 158040408, "TalkSentenceText": {"Hash": 303}},
        {"TalkSentenceID": 158040409, "TalkSentenceText": {"Hash": 304}, "TextmapTalkSentenceName": {"Hash": 11}},
        {"TalkSentenceID": 158040500, "TalkSentenceText": {"Hash": 305}, "TextmapTalkSentenceName": {"Hash": 11}},
        {"TalkSentenceID": 158040600, "TalkSentenceText": {"Hash": 306}, "TextmapTalkSentenceName": {"Hash": 11}},
    ])
    write("ExcelOutput/PerformanceDS.json", [
        {"PerformanceID": 105480214, "PerformancePath": "Story/Discussion/Mission/1054802/DS105480214.json"},
        {"PerformanceID": 105480404, "PerformancePath": "Story/Discussion/Mission/1054804/DS105480404.json"},
    ])
    write("ExcelOutput/PerformanceC.json", [
        {"PerformanceID": 105480405, "PerformancePath": "Story/Mission/1054804/Story105480405.json"},
        {"PerformanceID": 105480406, "PerformancePath": "Story/Mission/1054804/Story105480406.json"},
    ])
    write("ExcelOutput/MessageContactsConfig.json", [{"ID": 1002, "Name": {"Hash": 10}}])
    write("ExcelOutput/MessageSectionConfig.json", [{"ID": 1509601, "StartMessageItemIDList": [150960100]}])
    write("ExcelOutput/MessageItemConfig.json", [
        {"ID": 150960100, "SectionID": 1509601, "ContactsID": 1002, "Sender": "NPC", "ItemType": "Text", "MainText": {"Hash": 200}, "NextItemIDList": [150960101, 150960102]},
        {"ID": 150960101, "SectionID": 1509601, "ContactsID": 1002, "Sender": "Player", "ItemType": "Text", "OptionText": {"Hash": 201}, "MainText": {"Hash": 202}, "NextItemIDList": [150960103]},
        {"ID": 150960102, "SectionID": 1509601, "ContactsID": 1002, "Sender": "Player", "ItemType": "Text", "OptionText": {"Hash": 203}, "MainText": {"Hash": 204}, "NextItemIDList": [150960103]},
        {"ID": 150960103, "SectionID": 1509601, "ContactsID": 1002, "Sender": "NPC", "ItemType": "Text", "MainText": {"Hash": 205}, "NextItemIDList": []},
    ])
    write("Story/Discussion/Mission/1054802/DS105480214.json", {"OnStartSequece": [{"TaskList": [
        {"$type": "RPG.GameCore.PlayTimeline", "TimelineName": "Story/Discussion/Mission/1054802/DS10548021401.playable"},
        {"$type": "RPG.GameCore.PlayTimeline", "TimelineName": "Story/Discussion/Mission/1054802/DS10548021402.playable"},
    ]}]})
    write("Story/Discussion/Mission/1054804/DS105480404.json", {"OnStartSequece": [
        {"TaskList": [{"$type": "RPG.GameCore.PlayOptionTalk", "OptionList": [
            {"TalkSentenceID": 158040402, "TriggerCustomString": "TalkSentence_158040403"},
            {"TalkSentenceID": 158040408, "TriggerCustomString": "TalkSentence_158040409"},
        ]}]},
        {"TaskList": [{"$type": "RPG.GameCore.WaitCustomString", "CustomString": {"Value": "TalkSentence_158040403"}}]},
        {"TaskList": [{"$type": "RPG.GameCore.WaitCustomString", "CustomString": {"Value": "TalkSentence_158040409"}}]},
    ]})
    write("Story/Mission/1054804/Story105480405.json", {"OnStartSequece": [{"TaskList": [
        {"$type": "RPG.GameCore.PlayTimeline", "TimelineName": "Story/Mission/1054804/Story10548040501.playable"},
    ]}]})
    write("Story/Mission/1054804/Story105480406.json", {"OnStartSequece": [{"TaskList": [
        {"$type": "RPG.GameCore.PlayTimeline", "TimelineName": "Story/Mission/1054804/Story10548040601.playable"},
    ]}]})

    db = tmp_path / "m48.db"
    import_data(root, db)
    m2 = get_mission(db, "1054802")
    assert any(l["kind"] == "message" and l["speaker"] == "丹恒" for l in m2["lines"])
    assert sum(l["kind"] == "message_option" for l in m2["lines"]) == 2
    assert any(l["branch"] == "post_msg:1509601" and l["sentence_id"] == "158021404" for l in m2["lines"])
    assert any(e["source"] == "sequence:0" and e["target"] == "msg:150960100" for e in m2["edges"])
    assert any(e["source"] == "msg:150960103" and e["target"] == "post_msg:1509601" for e in m2["edges"])

    m4 = get_mission(db, "1054804")
    cross = {(e["source"], e["target"]) for e in m4["edges"] if e["kind"] == "cross_script"}
    assert cross == {
        ("TalkSentence_158040403", "Story/Mission/1054804/Story105480405.json::timeline-1580405"),
        ("TalkSentence_158040409", "Story/Mission/1054804/Story105480406.json::timeline-1580406"),
    }
