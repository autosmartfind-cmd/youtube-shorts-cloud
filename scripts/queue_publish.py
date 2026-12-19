"""Process a source-checked editorial queue with a cap of 30 scheduled uploads."""
import argparse
from datetime import datetime, time, timedelta
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time as clock
from zoneinfo import ZoneInfo

from upload_youtube import get_token, get, verify

KYIV = ZoneInfo("Europe/Kyiv")
QUEUE = Path("content/queue")


def validate_retention(item):
    """Check structural annotations, not the semantic quality of the narration."""
    key = item["id"]
    plan = item.get("retention")
    if not isinstance(plan, dict) or plan.get("version") != 1:
        raise ValueError("Missing retention plan: " + key)
    loops = plan.get("loops")
    if not isinstance(loops, list) or len(loops) < 3:
        raise ValueError("At least three story loops required: " + key)
    positions = []
    for loop in loops:
        if not isinstance(loop, dict):
            raise ValueError("Invalid story loop: " + key)
        for role in ("stakes", "question", "twist", "rehook"):
            position = loop.get(role)
            if type(position) is not int:
                raise ValueError("Missing story beat " + role + ": " + key)
            positions.append(position)
    callback = plan.get("callback")
    if type(callback) is not int:
        raise ValueError("Missing closing callback: " + key)
    positions.append(callback)
    if positions != list(range(1, len(item["scenes"]) + 1)):
        raise ValueError("Story beats must cover every scene in order: " + key)
    for loop in loops:
        if "?" not in item["scenes"][loop["question"] - 1][1]:
            raise ValueError("Main question must be explicit: " + key)


def load_queue():
    records = []
    identifiers = set()
    titles = set()
    for path in sorted(QUEUE.glob("*.json")):
        item = json.loads(path.read_text(encoding="utf-8"))
        key, title = item["id"], item["title"]
        if not re.fullmatch(r"[a-z0-9-]{3,80}", key) or key in identifiers:
            raise ValueError("Duplicate or invalid content id: " + key)
        if title.casefold() in titles or not 1 <= len(title) <= 100:
            raise ValueError("Duplicate or invalid title: " + title)
        if not 1 <= len(item["opening"]) <= 48 or not item["sources"]:
            raise ValueError("Missing opening or scientific sources: " + key)
        if not all(isinstance(s,str) and s.startswith("https://") for s in item["sources"]):
            raise ValueError("Invalid science source: " + key)
        if not isinstance(item["made_for_kids"],bool):
            raise ValueError("Audience designation is required: " + key)
        if not 1 <= len(item["scenes"]) <= 15:
            raise ValueError("Invalid number of scenes: " + key)
        for query, narration in item["scenes"]:
            if not 1 <= len(query) <= 120 or not 1 <= len(narration) <= 170:
                raise ValueError("Invalid scene length: " + key)
            if any(c in narration for c in "{}\\<>\r\n") or "|" in query:
                raise ValueError("Invalid scene characters: " + key)
        validate_retention(item)
        identifiers.add(key)
        titles.add(title.casefold())
        records.append(item)
    return records


def existing():
    headers = {"Authorization": "Bearer " + get_token()}
    playlist = verify(headers)
    ids, used, titles = [], set(), set()
    page = None
    while True:
        params = {"part":"snippet,contentDetails","playlistId":playlist,"maxResults":50}
        if page:
            params["pageToken"] = page
        response = get("playlistItems",headers,**params)
        for row in response.get("items",[]):
            snippet = row.get("snippet",{})
            used.update(re.findall(r"(?m)^Fact Orbit ID: ([a-z0-9-]{3,80})\s*$",snippet.get("description","")))
            titles.add(snippet.get("title","").casefold())
            video = row.get("contentDetails",{}).get("videoId")
            if video:
                ids.append(video)
        page = response.get("nextPageToken")
        if not page:
            break
    occupied = set()
    for start in range(0,len(ids),50):
        for v in get("videos",headers,part="status,snippet",id=",".join(ids[start:start+50])).get("items",[]):
            s = v.get("status",{})
            stamp = s.get("publishAt")
            if stamp:
                dt = datetime.fromisoformat(stamp.replace("Z","+00:00")).astimezone(KYIV)
                occupied.add(dt.replace(second=0,microsecond=0))
    return used,titles,occupied


def slots(day):
    return [datetime.combine(day,time(7),KYIV)+timedelta(minutes=30*i) for i in range(30)]


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--mode",choices=["check","validate","private","schedule"],default="check")
    p.add_argument("--limit",type=int,default=1)
    p.add_argument("--max-minutes",type=int,default=45)
    p.add_argument("--model",default=".voice/ru_RU-denis-medium.onnx")
    args=p.parse_args()
    if not 1 <= args.limit <= 30 or not 1 <= args.max_minutes <= 60:
        p.error("limit must be 1–30; maximum run time 1–60 minutes")
    queue=load_queue()
    print("Editorial queue:",len(queue),"unique scripts",flush=True)
    if args.mode=="check":
        return
    source = "pexels" if os.environ.get("PEXELS_API_KEY", "").strip() else "commons"
    print("Footage source:", source, flush=True)
    used,titles,occupied=existing()
    now=datetime.now(KYIV)
    # Leave at least 90 minutes before a public slot to allow encoding and processing.
    target=now.date() if now.time()<time(5,0) else now.date()+timedelta(days=1)
    available=[s for s in slots(target) if s>now+timedelta(minutes=90) and s not in occupied]
    if args.mode=="schedule" and not available:
        print("No free schedule slots; no uploads.")
        return
    deadline=clock.monotonic()+args.max_minutes*60
    completed=0
    for item in queue:
        if completed>=args.limit or clock.monotonic()>=deadline:
            break
        if item["id"] in used or item["title"].casefold() in titles:
            continue
        if args.mode=="schedule" and not available:
            break
        with tempfile.TemporaryDirectory(prefix="fact-orbit-") as tmp:
            env=os.environ.copy()
            env["SHORT_SCRIPT"]="\n".join(q+" | "+n for q,n in item["scenes"])
            env["SHORT_TITLE"]=item["opening"]
            # Credentials are not needed by the footage renderer.
            for name in ("YOUTUBE_CLIENT_ID","YOUTUBE_CLIENT_SECRET","YOUTUBE_REFRESH_TOKEN"):
                env.pop(name,None)
            remaining=int(deadline-clock.monotonic())
            if remaining<30:
                break
            try:
                subprocess.run([sys.executable,"scripts/render_visual.py","--source",source,"--language","ru","--model",args.model,"--output",tmp],env=env,check=True,timeout=remaining)
            except (subprocess.CalledProcessError,subprocess.TimeoutExpired):
                print("Render rejected; skipping topic:",item["id"],flush=True)
                continue
            command=[sys.executable,"scripts/upload_youtube.py","--directory",tmp,"--title",item["title"],
                     "--description",item["description"]+"\n\nНаучные источники:\n"+"\n".join(item["sources"]),
                     "--content-id",item["id"],"--privacy","private",
                     "--made-for-kids",str(item["made_for_kids"]).lower()]
            if args.mode=="validate":
                command.append("--dry-run")
            elif args.mode=="schedule":
                when=available[0]
                if when<=datetime.now(KYIV)+timedelta(minutes=60):
                    raise SystemExit("Not enough processing time before the scheduled slot.")
                command.extend(["--publish-at",when.isoformat()])
            # No blind retry of uploads: any ambiguous failure ends the batch.
            subprocess.run(command,check=True,timeout=max(1,int(deadline-clock.monotonic())))
            if args.mode=="schedule":
                print("Scheduled:",when.isoformat(),flush=True)
                available.pop(0)
            completed+=1
            used.add(item["id"])
            titles.add(item["title"].casefold())
            if args.mode in ("validate","private"):
                break
    print("Successfully completed:",completed,flush=True)
    if not completed:
        message = "No eligible video produced. Check queue, footage and budget."
        if args.mode in ("private", "validate"):
            raise SystemExit(message)
        print(message, flush=True)


if __name__=="__main__":
    main()
