"""Search Pexels and download clips from supported media hosts."""
import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import unquote, urlencode, urlsplit
from urllib.request import Request, urlopen

from commons import DOWNLOAD_LIMIT, USER_AGENT
from quality import MIN_SHORT_SIDE


def pexels_candidates(query, duration, used, key):
    for orientation in ("portrait", "landscape"):
        params = urlencode({"query": query, "orientation": orientation, "per_page": 12})
        request = Request("https://api.pexels.com/v1/videos/search?" + params,
                          headers={"Authorization": key, "User-Agent": "ShortsCloud/1.0"})
        try:
            with urlopen(request, timeout=20) as response:
                videos = json.load(response)["videos"]
        except HTTPError as error:
            raise SystemExit(f"Pexels search failed (HTTP {error.code}).") from None
        for video in videos:
            if video["id"] in used or video["duration"] < duration:
                continue
            files = [file for file in video["video_files"]
                     if file["file_type"] == "video/mp4" and file["width"] and file["height"]
                     and min(file["width"], file["height"]) >= MIN_SHORT_SIDE
                     and max(file["width"], file["height"]) <= 1920]
            if files:
                chosen = max(files, key=lambda file: file["width"] * file["height"])
                slug = unquote(urlsplit(video["url"]).path.rstrip("/").split("/")[-1])
                yield {"id": video["id"], "url": video["url"],
                       "title": slug.rsplit("-", 1)[0].replace("-", " "),
                        "author": video["user"]["name"], "download": chosen["link"]}


def download(clip, destination):
    url = urlsplit(clip["download"])
    if url.scheme != "https" or url.hostname not in {"videos.pexels.com", "upload.wikimedia.org"}:
        raise SystemExit("The footage provider returned an unexpected video host.")
    limit = DOWNLOAD_LIMIT
    request = Request(clip["download"], headers={"User-Agent": USER_AGENT})
    try:
        with urlopen(request, timeout=35) as response, Path(destination).open("wb") as out:
            if int(response.headers.get("Content-Length") or 0) > limit:
                raise SystemExit("Video clip exceeds the 100 MiB download limit.")
            copy_bounded(response, out, limit)
    except HTTPError as error:
        raise SystemExit(f"Video clip {clip['id']} download failed (HTTP {error.code}).") from None


def copy_bounded(source, destination, limit):
    while chunk := source.read(256 * 1024):
        limit -= len(chunk)
        if limit < 0:
            raise SystemExit("Video clip exceeds the 100 MiB download limit.")
        destination.write(chunk)
