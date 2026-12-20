"""Render the approved 25-episode comedy collection without publishing."""
import argparse, json, os, re, shutil, signal, subprocess, sys, time
from pathlib import Path
import render_visual as rv
from quality import RejectedFootage, inspect

DATA = Path("content/animals-comedy-25.json")
MODEL = Path(".voice/ru_RU-denis-medium.onnx")

def records():
    data = json.loads(DATA.read_text(encoding="utf-8"))
    assert len(data) == 25 and len({d["id"] for d in data}) == 25
    for d in data:
        assert 1 <= len(d["title"]) <= 48
        assert len(d["scenes"]) == 6
        assert all(1 <= len(s["text"]) <= 170 for s in d["scenes"])
    return data

def normalized(text):
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))

def chooser(item):
    aliases = [normalized(s) for s in item["aliases"]]
    def relevant(clip):
        title = normalized(clip["title"])
        if item["id"].endswith("-panda") and "red panda" in title:
            return False
        if item["id"].endswith("-mantis") and "mantis shrimp" in title:
            return False
        if item["id"].endswith("-hyena") and any(x in title for x in ("striped hyena", "brown hyena")):
            return False
        return any(re.search(r"\b" + re.escape(a) + r"(?:s|es)?\b", title) for a in aliases)
    def choose(scene, source, duration, used, key, path):
        query = scene["query"]
        providers = ["pexels", "commons"] if key else ["commons"]
        for provider in providers:
            ids = {int(s.split(":",1)[1]) for s in used if s.startswith(provider+":")}
            try:
                candidates = (list(rv.pexels_candidates(query, duration, ids, key))
                              if provider == "pexels" else rv.commons_candidates(query, duration, ids))
            except (SystemExit, OSError, ValueError) as exc:
                print(f"Provider {provider} unavailable for {query}: {exc}", flush=True)
                continue
            for clip in [c for c in candidates if relevant(c)][:6]:
                try:
                    rv.download(clip, path)
                    report = inspect(path, duration)
                    rv.check_motion(path, duration)
                except (RejectedFootage, SystemExit, OSError, ValueError) as exc:
                    print(f"Rejected {provider} clip {clip['id']}: {exc}", flush=True)
                    continue
                clip["id"] = provider+":"+str(clip["id"])
                if provider == "pexels":
                    clip["license"] = "Pexels License"
                    clip["license_url"] = "https://www.pexels.com/license/"
                report["provider"] = provider
                report["species_title_match"] = True
                return clip, report
        raise SystemExit(f"No unused, full-length, relevant, licensed HD clip for {query}")
    return choose

def episode(item, root):
    target = root / item["id"]
    tmp = root / (item["id"] + "-INCOMPLETE")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    rv.choose_footage = chooser(item)
    # Both providers supply author, source, and license details to the existing
    # attribution output. The visual and technical quality checks stay intact.
    rv.render(item["scenes"], MODEL, tmp, "commons", item["title"])
    mp4 = tmp / "short.mp4"
    final = tmp / (item["id"] + ".mp4")
    mp4.rename(final)
    info = json.loads(subprocess.check_output(["ffprobe","-v","error","-show_streams","-show_format","-of","json",str(final)]))
    v = next(s for s in info["streams"] if s["codec_type"]=="video")
    a = next(s for s in info["streams"] if s["codec_type"]=="audio")
    length = float(info["format"]["duration"])
    assert (v["width"],v["height"],v["codec_name"],a["codec_name"]) == (1080,1920,"h264","aac")
    assert 30 <= length <= 90, f"duration outside quality bounds: {length}"
    (tmp/"probe.json").write_text(json.dumps(info, ensure_ascii=False,indent=2),encoding="utf-8")
    with (tmp/"credits.txt").open("a",encoding="utf-8") as f:
        f.write("\nPexels License: https://www.pexels.com/license/\nFact sources:\n"+"\n".join(item["fact_sources"])+"\n")
    (tmp/"publishing.txt").write_text(item["title"]+"\n\n"+item["description"]+"\n\nTags: "+", ".join(item["tags"])+"\n\n"+(tmp/"credits.txt").read_text(encoding="utf-8"),encoding="utf-8")
    (tmp/"script.txt").write_text("\n".join(s["text"] for s in item["scenes"]),encoding="utf-8")
    (tmp/"metadata.json").write_text(json.dumps({"id":item["id"],"seconds":length,"title":item["title"]},ensure_ascii=False,indent=2),encoding="utf-8")
    tmp.rename(target)
    print(f"VERIFIED {item['id']}: {length:.2f}s 1080x1920 H264/AAC",flush=True)

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--check",action="store_true")
    p.add_argument("--episode")
    p.add_argument("--output",type=Path,default=Path("animal-dist"))
    p.add_argument("--deadline",type=int,default=0)
    p.add_argument("--start",type=int,default=1)
    p.add_argument("--limit",type=int,default=25)
    args=p.parse_args()
    data=records()
    if args.check:
        print("Validated all 25 unique scripts.")
        return
    args.output.mkdir(parents=True,exist_ok=True)
    if args.episode:
        episode(next(s for s in data if s["id"]==args.episode),args.output)
        return
    summary = []
    chosen = data[args.start-1:args.start-1+args.limit]
    for d in chosen:
        remaining = args.deadline-time.time()
        if remaining<65:
            summary.append({"id":d["id"],"status":"not_started","reason":"budget deadline"})
            continue
        # Timeout is enforced on the whole process group, including FFmpeg.
        proc = subprocess.Popen([sys.executable,__file__,"--episode",d["id"],"--output",str(args.output)],
                                start_new_session=True)
        try:
            ret = proc.wait(timeout=min(160,max(1,remaining-5)))
            reason = "renderer exit "+str(ret) if ret else ""
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid,signal.SIGTERM)
            try: proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid,signal.SIGKILL)
                proc.wait()
            ret=124; reason="per-episode/budget timeout"
        target=args.output/d["id"]
        complete=(target/"metadata.json").is_file() and (target/(d["id"]+".mp4")).is_file()
        if not complete:
            shutil.rmtree(args.output/(d["id"]+"-INCOMPLETE"),ignore_errors=True)
        summary.append({"id":d["id"],"status":"verified" if ret==0 and complete else "failed",
                        "reason":reason})
        (args.output/"summary.json").write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding="utf-8")
    (args.output/"summary.json").write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding="utf-8")
    print("BATCH SUMMARY "+json.dumps(summary,ensure_ascii=False),flush=True)
if __name__=="__main__":
    main()
