"""Offline contact sheet for one private Muse run."""
from html import escape
from pathlib import Path
import re
import sys
from .cg_labels import read


def render(run: Path):
    work = run.parent.parent
    jobs = read(run / "jobs.json")
    status = {item["task_id"]: item for item in read(run / "report.json")["items"]}
    parts = ['''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src 'self' file:; style-src 'unsafe-inline'">
<title>星轨档案 · CG 标注验收</title><style>
body{background:#101623;color:#f1f3f8;margin:4%;font:15px/1.65 "Microsoft YaHei",sans-serif}
h1,h2{letter-spacing:.03em}small,summary,a{color:#8ed5ed}h2{margin:3em 0 .25em}
section{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(360px,100%),1fr));gap:18px}
article{background:#1c2638;overflow:hidden;border-radius:12px;padding:15px}
img{width:100%;border-radius:6px}b{color:#fad393}p{margin:.45em 0}
aside{border-left:3px solid #55b7ce;padding-left:10px;color:#bfebf8;margin-top:.7em}
small{display:block}summary{cursor:pointer}nav a{margin-right:20px;display:inline-block}
</style><h1>星轨档案 · CG 标注验收</h1><p>点击截图查看原始抽帧。蓝色标出连续动作，金色标出待复核项。未写入正式库。</p>''']
    parts.append("<nav>" + "".join(f'<a href="#clip{i}">{escape(j["filename"])}</a>' for i,j in enumerate(jobs)) + "</nav>")
    for i, job in enumerate(jobs):
        key, vid = job["task_id"], job["video_id"]
        if not re.fullmatch(r"muse-[a-f0-9]{24}", key) or not re.fullmatch(r"[a-f0-9]{64}", vid):
            raise ValueError("编号无效")
        item = status[key]
        parts.append(f'<h2 id="clip{i}">{escape(job["filename"])}</h2>')
        if item["status"] != "pending_review":
            parts.append("<p>等待校验</p>")
            continue
        base = work / "muse" / key
        version = read(base / "received.json")["version"]
        if not re.fullmatch(r"[0-9a-f]{64}", version):
            raise ValueError("版本无效")
        data = read(base / version / "candidate.json")
        flags = read(base / version / "review.json")
        meta = read(work / "frames" / vid / "frames.json")
        generic = [row["frame_id"] for row in data["frames"] if "开拓者" in row["people"]
                   and not {"星", "穹"}.intersection(row["people"])]
        if generic:
            parts.append(f'<p><b>{len(generic)} 帧仅标注了开拓者。请按画面核实能否区分星和穹。</b></p>')
        parts.append(f'<p>{len(data["frames"])} 帧 · {len(data["actions"])} 个动作 · {len(flags)} 项待复核</p><section>')
        for f,row in zip(meta["frames"],data["frames"],strict=True):
            fid = f["frame_id"]
            if not re.fullmatch(r"f[0-9]+",fid) or row["frame_id"] != fid:
                raise ValueError("帧号无效")
            ms = f["time_ms"]
            url = f"../../frames/{vid}/{fid}"
            parts.append(f'<article><a href="{url}.jpg"><img loading="lazy" src="{url}.webp" alt="{fid}"></a>')
            parts.append(f'<small>{ms//60000:02}:{ms%60000/1000:06.3f} · {fid} · {escape(f["shot_id"])}</small>')
            parts.append("<strong>"+escape(" / ".join(row["people"]) or "未标人物")+"</strong><p>"+escape(row["description"])+"</p>")
            for a in data["actions"]:
                if a["anchor"] == fid:
                    parts.append("<aside>"+escape(a["description"])+"<small>"+escape(" → ".join(a["evidence"]))+"</small></aside>")
            for flag in flags:
                if flag["frame_id"] == fid:
                    parts.append("<p><b>"+escape(flag["reason"])+"</b></p>")
            parts.append("</article>")
        parts.append("</section>")
    parts.append("</html>")
    (run / "review.html").write_text("".join(parts),encoding="utf-8")


if __name__ == "__main__":
    render(Path(sys.argv[1]))
