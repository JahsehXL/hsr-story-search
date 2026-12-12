"""Small, local story datasets and deterministic embedding providers."""

import json
import threading

from backend.data import create_schema, open_db
from backend.runtime import Runtime


def make_database(path):
    with open_db(path, readonly=False) as connection:
        create_schema(connection)
        connection.executescript("""
        INSERT INTO info VALUES('schema_version','1');
        INSERT INTO missions VALUES('1','任务','章节','空间站','Main','','','unknown');
        INSERT INTO chunks VALUES(1,'a','1','Act1',0,'','回到列车','回到列车','a','["a"]');
        INSERT INTO chunks VALUES(2,'b','1','Act1',1,'stay','继续调查','继续调查','b','["b"]');
        INSERT INTO lines VALUES('a','1','Act1',0,0,'1','三月七','回到列车','回到列车','simple_talk','','',1);
        INSERT INTO lines VALUES('b','1','Act1',1,0,'2','瓦尔特','继续调查','继续调查','simple_talk','stay','',2);
        INSERT INTO chunk_lines VALUES(1,'a'),(2,'b');
        """)


def write_json(root, name, value):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def provenance(**overrides):
    return {"repository": "DimbreathBot/TurnBasedGameData", "commit": "a" * 40,
            "commit_title": "OSPRODWin4.7.0_D17180467_A17176203_L17175930", **overrides}


def configured_runtime(root):
    runtime = Runtime(root, "local")
    runtime.settings.update({"embedding": {
        "base_url": "https://provider-a.example/v1", "model": "shared-test-model",
        "dimensions": 3, "query_prefix": "", "document_prefix": "", "api_key": "test-key-a",
    }})
    return runtime


def job_for(runtime):
    job = {"id": "test-index", "status": "running"}
    runtime.controls[job["id"]] = {"pause": threading.Event(), "cancel": threading.Event()}
    return job


def fake_vectors(texts, *args, **kwargs):
    return [[1., 0., 0.] if "列车" in text else [0., 1., 0.] for text in texts]
