import pytest

from helpers import write_json


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "raw"
    write_json(root, "TextMap/TextMapMainCHS.json", {"1": "任务", "2": "对白", "3": "三月七"})
    write_json(root, "ExcelOutput/MainMission.json", [{"MainMissionID": 1, "Name": {"Hash": 1}, "Type": "Main"}])
    write_json(root, "ExcelOutput/TalkSentenceConfig.json", [
        {"TalkSentenceID": 10, "TalkSentenceText": {"Hash": 2}, "TextmapTalkSentenceName": {"Hash": 3}}])
    write_json(root, "Story/Mission/1/intro.json", {"OnStartSequece": [{"TaskList": [
        {"$type": "RPG.GameCore.PlayAndWaitSimpleTalk", "SimpleTalkList": [{"TalkSentenceID": 10}]}]}]})
    return root
