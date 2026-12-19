"""Upload a validated original Short only to the authorized Fact Orbit channel."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import urllib.parse
import urllib.request
import urllib.error

CHANNEL = "UC1glqmkGimNMPSFpA_rmEjw"
API = "https://www.googleapis.com/youtube/v3/"
TOKEN = "https://oauth2.googleapis.com/token"


def fail(message):
    raise SystemExit(message)


def request(url, *, data=None, headers=None, method=None):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers or {}, method=method), timeout=180) as response:
            return response.headers, response.read()
    except urllib.error.HTTPError as e:
        reason = ""
        try:
            err = json.loads(e.read())
            value = err.get("error")
            if isinstance(value, dict):
                reason = value.get("errors", [{}])[0].get("reason", "")
            elif isinstance(value, str):
                reason = value
        except Exception:
            pass
        if not re.fullmatch(r"[A-Za-z0-9_]{1,80}", reason):
            reason = "unknown"
        fail(f"Google API HTTP {e.code}: {reason}. Do not blindly retry an uncertain upload.")
    except Exception:
        fail("Network request failed. Check YouTube Studio before retrying any upload.")


def get_token():
    names = ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN")
    if any(not os.environ.get(n, "").strip() for n in names):
        fail("Missing required YouTube repository secrets.")
    data = urllib.parse.urlencode(dict(zip(("client_id","client_secret","refresh_token"), (os.environ[n].strip() for n in names))) | {"grant_type":"refresh_token"}).encode()
    _, raw = request(TOKEN, data=data, headers={"Content-Type":"application/x-www-form-urlencoded"})
    access = json.loads(raw).get("access_token")
    if not access:
        fail("No OAuth access token.")
    return access


def get(endpoint, headers, **params):
    _, raw = request(API + endpoint + "?" + urllib.parse.urlencode(params), headers=headers)
    return json.loads(raw)


def verify(headers):
    data = get("channels", headers, part="id,contentDetails", mine="true", maxResults=50)
    items = data.get("items", [])
    if [x["id"] for x in items] != [CHANNEL]:
        fail("Wrong or ambiguous YouTube channel; no upload attempted.")
    return items[0]["contentDetails"]["relatedPlaylists"]["uploads"]


def check_duplicate(headers, playlist, marker, title):
    page = None
    while True:
        params = {"part":"snippet","playlistId":playlist,"maxResults":50}
        if page:
            params["pageToken"] = page
        data = get("playlistItems", headers, **params)
        for item in data.get("items", []):
            s = item["snippet"]
            if marker in s.get("description", "") or s.get("title", "").casefold() == title.casefold():
                fail("An upload with the same identifier or title already exists; skipping.")
        page = data.get("nextPageToken")
        if not page:
            break


def validate(path):
    for name in ("short.mp4", "credits.txt", "quality.json", "captions-review.srt"):
        if not (path / name).is_file() or not (path / name).stat().st_size:
            fail("Missing required render output: " + name)
    video = path / "short.mp4"
    info = json.loads(subprocess.check_output(["ffprobe","-v","error","-show_streams","-show_format","-of","json",str(video)]))
    v = [x for x in info["streams"] if x["codec_type"]=="video"]
    a = [x for x in info["streams"] if x["codec_type"]=="audio"]
    if len(v)!=1 or len(a)!=1 or (v[0]["width"],v[0]["height"],v[0]["codec_name"],a[0]["codec_name"])!=(1080,1920,"h264","aac"):
        fail("Incorrect output dimensions or codecs.")
    duration = float(info["format"]["duration"])
    if not 60 < duration <= 179:
        fail(f"Duration {duration:.2f} s; expected over 60 and at most 179 seconds.")
    if not json.loads((path/"quality.json").read_text()):
        fail("Empty footage quality report.")
    subprocess.run(["ffmpeg","-v","error","-xerror","-i",str(video),"-f","null","-"],check=True)
    return video


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--directory", type=Path, default=Path("dist"))
    p.add_argument("--title", required=True)
    p.add_argument("--description", required=True)
    p.add_argument("--content-id", required=True)
    p.add_argument("--privacy", choices=["private","public","unlisted"], default="private")
    p.add_argument("--publish-at")
    p.add_argument("--made-for-kids", choices=["true","false"], required=True)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    if not re.fullmatch(r"[a-z0-9-]{3,80}", args.content_id):
        fail("Invalid content identifier.")
    if not 1 <= len(args.title) <= 100 or any(c in args.title for c in "<>"):
        fail("Invalid title.")
    if args.publish_at and args.privacy != "private":
        fail("Scheduled videos must initially be private.")
    video = validate(args.directory)
    marker = "Fact Orbit ID: " + args.content_id
    desc = args.description.strip() + "\n\n" + (args.directory/"credits.txt").read_text(encoding="utf-8").strip() + "\n\n" + marker
    if len(desc.encode("utf-8")) > 5000 or any(c in desc for c in "<>"):
        fail("Description with full attributions is too long or invalid.")
    headers = {"Authorization":"Bearer " + get_token()}
    playlist = verify(headers)
    check_duplicate(headers, playlist, marker, args.title)
    if args.dry_run:
        print("Validated file, channel and duplicate check. No video uploaded.")
        return
    status = {"privacyStatus":args.privacy,"selfDeclaredMadeForKids":args.made_for_kids=="true"}
    if args.publish_at:
        status["publishAt"] = args.publish_at
    body = json.dumps({"snippet":{"title":args.title,"description":desc,"categoryId":"28","defaultLanguage":"ru"},"status":status},ensure_ascii=False).encode()
    size = video.stat().st_size
    session_headers,_ = request("https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status", data=body, headers=headers|{"Content-Type":"application/json; charset=UTF-8","X-Upload-Content-Type":"video/mp4","X-Upload-Content-Length":str(size)}, method="POST")
    location = session_headers.get("Location")
    if not location or urllib.parse.urlparse(location).hostname not in {"www.googleapis.com","youtube.googleapis.com","upload.youtube.com"}:
        fail("No trusted resumable upload URL returned.")
    _,raw = request(location, data=video.read_bytes(), headers=headers|{"Content-Type":"video/mp4","Content-Length":str(size)}, method="PUT")
    item = json.loads(raw)
    vid = item.get("id","")
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}",vid):
        fail("Upload response lacks a valid video ID. Check Studio before retrying.")
    print("Uploaded: https://www.youtube.com/watch?v="+vid)
    actual = get("videos",headers,part="status,snippet",id=vid).get("items",[])
    if len(actual)!=1 or actual[0]["snippet"]["channelId"]!=CHANNEL:
        fail("Upload returned an ID, but final channel verification failed.")
    print("Confirmed upload status:",actual[0]["status"]["privacyStatus"])


if __name__ == "__main__":
    main()
