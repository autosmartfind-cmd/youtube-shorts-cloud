"""Search Wikimedia Commons and retain the license and credit for each video."""
from functools import lru_cache
from html.parser import HTMLParser
import json
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from quality import MIN_SHORT_SIDE


USER_AGENT = "ShortsCloud/1.0 (https://github.com/autosmartfind-cmd/youtube-shorts-cloud)"
DOWNLOAD_LIMIT = 100 * 1024 * 1024
LICENSES = {
    "CC BY 4.0": "https://creativecommons.org/licenses/by/4.0/",
    "CC BY 3.0": "https://creativecommons.org/licenses/by/3.0/",
    "CC BY 2.5": "https://creativecommons.org/licenses/by/2.5/",
    "CC BY 2.0": "https://creativecommons.org/licenses/by/2.0/",
    "CC BY 1.0": "https://creativecommons.org/licenses/by/1.0/",
    "CC0": "https://creativecommons.org/publicdomain/zero/1.0/",
}


class CreditText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def plain_credit(markup):
    parser = CreditText()
    parser.feed(markup)
    parser.close()
    return " ".join("".join(parser.parts).split())


@lru_cache(maxsize=16)
def search(query):
    params = urlencode({
        "action": "query", "generator": "search", "gsrnamespace": 6, "gsrlimit": 50,
        "gsrsearch": f"{query} filetype:video", "prop": "imageinfo",
        "iiprop": "url|size|mime|extmetadata",
        "iiextmetadatafilter": "LicenseShortName|LicenseUrl|Artist|Attribution|Restrictions",
        "format": "json", "formatversion": 2,
    })
    request = Request("https://commons.wikimedia.org/w/api.php?" + params,
                      headers={"User-Agent": USER_AGENT})
    for attempt, delay in enumerate((5, 15, 0)):
        try:
            with urlopen(request, timeout=25) as response:
                result = json.load(response)
        except HTTPError as error:
            if error.code not in {429, 502, 503, 504} or not delay:
                raise SystemExit(f"Wikimedia Commons search failed (HTTP {error.code}).") from None
            retry_after = error.headers.get("Retry-After", "")
            if retry_after:
                if not retry_after.isdigit() or int(retry_after) > 60:
                    raise SystemExit("Wikimedia Commons asks to retry later; stopping search.") from None
                delay = max(delay, int(retry_after))
            print(f"Commons temporarily unavailable (HTTP {error.code}); retrying in {delay}s.", flush=True)
            time.sleep(delay)
            continue
        except (URLError, TimeoutError):
            if not delay:
                raise SystemExit("Wikimedia Commons search timed out.") from None
            print(f"Commons network unavailable; retrying in {delay}s.", flush=True)
            time.sleep(delay)
            continue
        if "error" not in result:
            return result.get("query", {}).get("pages", [])
        code = result["error"].get("code", "unknown")
        if code not in {"cirrussearch-too-busy-error", "maxlag", "readonly", "ratelimited"} or not delay:
            raise SystemExit(f"Wikimedia Commons search failed: {code}.")
        print(f"Commons temporarily unavailable ({code}); retrying in {delay}s.", flush=True)
        time.sleep(delay)
    raise SystemExit("Wikimedia Commons search remains unavailable.")


def licensed_video(page, duration):
    info = (page.get("imageinfo") or [{}])[0]
    metadata = {key: field.get("value", "") for key, field in info.get("extmetadata", {}).items()}
    license_name = metadata.get("LicenseShortName")
    license_url = LICENSES.get(license_name)
    reported = urlsplit(metadata.get("LicenseUrl") or "")
    canonical = urlsplit(license_url or "")
    if (not license_url or reported.hostname != "creativecommons.org"
            or not (reported.path.rstrip("/") + "/").startswith(canonical.path)):
        return None
    if plain_credit(metadata.get("Restrictions", "")):
        return None
    author = plain_credit(metadata.get("Attribution") or metadata.get("Artist") or "")
    if not author and license_name != "CC0":
        return None
    if (info.get("mime") not in {"video/webm", "video/ogg", "application/ogg", "video/mp4"}
            or (info.get("duration") or 0) < duration
            or not 0 < info.get("size", 0) <= DOWNLOAD_LIMIT
            or min(info.get("width", 0), info.get("height", 0)) < MIN_SHORT_SIDE
            or urlsplit(info.get("url") or "").hostname != "upload.wikimedia.org"
            or urlsplit(info.get("descriptionurl") or "").hostname != "commons.wikimedia.org"):
        return None
    return {
        "id": page["pageid"], "title": page["title"].removeprefix("File:"),
        "url": info["descriptionurl"], "download": info["url"],
        "author": author or "Author not listed", "license": license_name, "license_url": license_url,
        "portrait": info["height"] > info["width"],
    }


def commons_candidates(query, duration, used):
    pages = sorted(search(query), key=lambda page: page.get("index", 0))
    if len(query.split()) > 1:
        seen = {page["pageid"] for page in pages}
        pages.extend(page for page in search(query.split()[0]) if page["pageid"] not in seen)
    clips = [clip for page in pages if page.get("pageid") not in used
             if (clip := licensed_video(page, duration))]
    if not clips:
        raise SystemExit(f"No unused Commons clip with CC0 or CC BY covers this scene: {query}")
    return sorted(clips, key=lambda clip: not clip["portrait"])
