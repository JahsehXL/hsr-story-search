"""Build a frozen allowlist of CGs with no completed annotations."""
import argparse
from pathlib import Path
from zipfile import ZipFile

from .cg_build import inventory
from .cg_labels import read, digest, validate_labels
from .cg_muse import pack
from .settings import atomic_json
import json


def freeze(work, run):
    run.mkdir(parents=True, exist_ok=True)
    excluded = {}
    for video in inventory(work / 'scan.json'):
        vid = video['video_id']
        label = work / 'labels' / vid / 'labels.json'
        if label.exists():
            data = read(label)
            frames = read(work / 'frames' / vid / 'frames.json')['frames']
            validate_labels(data, frames)
            if data['video_id'] != vid or data['frame_signature'] != digest(json.dumps(frames,sort_keys=True).encode()):
                raise ValueError(f"Stale labels {vid}")
            excluded[vid] = 'complete'
    for receipt in (work/'muse').glob('muse-*/received.json'):
        dest = receipt.parent / read(receipt)['version']
        data = read(dest/'candidate.json')
        vid = data['video_id']
        validate_labels(data, read(work/'frames'/vid/'frames.json')['frames'])
        excluded.setdefault(vid,'received')
    videos = [v for v in inventory(work/'scan.json') if v['video_id'] not in excluded]
    videos.sort(key=lambda v: (len(read(work/'frames'/v['video_id']/'frames.json')['frames']),v['video_id']))
    atomic_json(run/'inventory.json',videos)
    atomic_json(run/'excluded.json',excluded)
    return videos


def build(work, run):
    videos = inventory(run/'inventory.json') if (run/'inventory.json').exists() else freeze(work,run)
    contexts = read(work/'links.json')['videos']
    jobs = []
    for v in videos:
        vid = v['video_id']
        job = pack(work,work/'muse-exchange',v,contexts.get(vid) or {})
        path = Path(job['path'])
        with ZipFile(path) as z:
            if z.testzip() or json.loads(z.read('receipt.json'))['task_id'] != job['task_id']:
                raise ValueError(path)
        jobs.append(dict(job, video_id=vid,filename=v['filename'],size=path.stat().st_size))
        if len(jobs)%25==0:
            print(len(jobs),flush=True)
    target = run/'jobs.json'
    if target.exists() and read(target)!=jobs:
        raise ValueError("Run changed, refusing to overwrite frozen queue")
    atomic_json(target,jobs)
    atomic_json(run/'queue.json',dict(run=run.name, tasks=[{k:j[k] for k in ['task_id','size','frames','batches']} for j in jobs]))
    print(len(jobs),sum(j['frames'] for j in jobs),sum(j['size'] for j in jobs),max(j['size'] for j in jobs))


if __name__=='__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('run',type=Path)
    args=parser.parse_args()
    build(args.run.parent.parent,args.run)
