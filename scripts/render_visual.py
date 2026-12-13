"""Cut narration-length stock scenes, then burn in animated captions and mix music."""
import argparse
from subprocess import CalledProcessError
import json
import os
from pathlib import Path
import re
import tempfile
import textwrap
import wave

from piper import PiperVoice

from commons import commons_candidates
from music import underscore
from render import run, timestamp
from stock import download, pexels_candidates
from quality import MAX_CANDIDATES, RejectedFootage, inspect, relevance, render_crop
from short_presets import TITLES


FPS = 30
TITLE_FRAMES = 36
ASS_HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,DejaVu Sans,78,&H00FFFFFF,&H008EF9F7,&H00161C22,&H75000000,-1,0,0,0,100,100,0,0,1,7,3,2,100,100,490,1
Style: Title,DejaVu Sans,96,&H00FFFFFF,&H008EF9F7,&H00161C22,&H75000000,-1,0,0,0,100,100,0,0,1,8,4,5,90,90,0,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def ass_time(seconds):
    value = timestamp(round(seconds * 1000))
    return f"{int(value[:2])}{value[2:-1]}".replace(",", ".")


def caption_groups(line):
    groups = []
    current = []
    for word in line.split():
        if current and (current[-1].endswith((".", "?", "!")) or
                        len(current) == 4 or len(" ".join([*current, word])) > 19):
            groups.append(current)
            current = []
        current.append(word)
    return groups + [current]


def build_captions(line, start, duration, ass, srt):
    groups = caption_groups(line)
    weights = [sum(map(len, words)) + len(words) for words in groups]
    total = sum(weights)
    consumed = 0
    for words, weight in zip(groups, weights):
        begin = start + duration * consumed / total
        consumed += weight
        end = start + duration * consumed / total
        words = [word.upper() for word in words]
        ms = round((end - begin) * 1000)
        scale = r"{\fscx88\fscy88\fad(65,65)\t(0,110,\fscx105\fscy105)\t(110,180,\fscx100\fscy100)}"
        if begin == 0:
            scale = ""
        changes = "".join(
            r"{\1c&HFFFFFF&\t(" + f"{round(ms * i / len(words))},{round(ms * i / len(words)) + 45}" +
            r",\1c&H8EF9F7&)}" + word + " " for i, word in enumerate(words))
        ass.append(f"Dialogue: 0,{ass_time(begin)},{ass_time(end)},Caption,,0,0,0,,{scale}{changes}")
        srt.append(f"{len(srt) + 1}\n{timestamp(round(begin * 1000))} --> "
                   f"{timestamp(round(end * 1000))}\n{' '.join(words)}")


def scenes_from_input(demo, script, topic):
    if not script.strip():
        return demo
    if not topic.strip() and any("|" not in line for line in script.splitlines() if line.strip()):
        raise SystemExit("Supply a topic or begin each scene with 'search keywords | narration'.")
    scenes = []
    for line in script.splitlines():
        if not line.strip():
            continue
        query, separator, narration = line.partition("|")
        if not separator:
            query, narration = topic, line
        scenes.append({"query": query.strip(), "text": " ".join(narration.split())})
    return scenes


def check_motion(path, duration):
    """Require a full non-looped excerpt and detect recurring short sequences."""
    import numpy as np
    count = round(duration * 30)
    try:
        raw = run("ffmpeg", "-v", "error", "-threads", "2", "-i", str(path),
                  "-an", "-vf", "fps=30,scale=48:32,format=gray",
                  "-frames:v", str(count), "-f", "rawvideo", "-", capture_output=True).stdout
    except CalledProcessError as exc:
        raise RejectedFootage("motion sample failed") from exc
    frames = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 32, 48)
    if len(frames) < count:
        raise RejectedFootage(f"source ends after {len(frames)} of {count} frames")
    # Compare central content independently of titles and subtitle overlays.
    x = frames[:, 8:19, :].astype(np.float32)
    for lag in range(5, min(120, count // 2) + 1):
        error = np.abs(x[lag:] - x[:-lag]).mean()
        if error > 3:
            continue
        offset = min(6, lag // 2)
        baseline = np.abs(x[lag-offset:] - x[:-lag+offset]).mean()
        if baseline > 0.8 and error < baseline * 0.28:
            raise RejectedFootage(f"repeated motion every {lag / 30:.2f}s")


def choose_footage(scene, source, duration, used, key, path):
    query = scene["query"]
    if source == "demo":
        clip = scene["demo"]
        download(clip, path)
        check_motion(path, duration)
        return clip, inspect(path, duration)

    if source == "commons":
        candidates = commons_candidates(query, duration, used)
    else:
        candidates = list(pexels_candidates(query, duration, used, key))
    ranked = [(score, clip) for clip in candidates
              if (score := relevance(clip, query, scene["text"])) is not None]
    ranked.sort(key=lambda item: item[0], reverse=True)
    for score, clip in ranked[:MAX_CANDIDATES]:
        try:
            download(clip, path)
            report = inspect(path, duration)
            check_motion(path, duration)
        except (RejectedFootage, SystemExit, OSError) as error:
            print(f"Rejected clip {clip['id']}: {error}", flush=True)
            continue
        report["query_matches"], report["narration_matches"] = score
        return clip, report
    raise SystemExit(f"No relevant clip passed quality checks for: {query}")


def title_event(title):
    lines = r"\N".join(textwrap.wrap(title.upper(), width=15))
    return f"Dialogue: 0,0:00:00.00,{ass_time(TITLE_FRAMES / FPS)},Title,,0,0,0,,{lines}"


def render(scenes, model, output, source, title):
    if not 1 <= len(title) <= 48 or re.search(r"[{}\\<>\x00-\x1f]", title):
        raise SystemExit("Use a plain opening title of 1–48 characters.")
    if not 1 <= len(scenes) <= 15:
        raise SystemExit("Use 1–15 narration scenes.")
    for scene in scenes:
        if (not 1 <= len(scene["text"]) <= 170 or not 1 <= len(scene["query"]) <= 120
                or re.search(r"[{}\\<>\x00-\x1f]", scene["text"])):
            raise SystemExit("Use plain narration (1–170 characters) and a short query per scene.")
    key = os.environ.get("PEXELS_API_KEY", "")
    if source == "pexels" and not key:
        raise SystemExit("Set the GitHub Actions secret PEXELS_API_KEY for Pexels API mode.")
    if source == "demo" and any("demo" not in scene for scene in scenes):
        raise SystemExit("Demo footage matches the bundled script. Select Commons or Pexels for custom scripts.")

    voice = PiperVoice.load(model)
    rate = voice.config.sample_rate
    ass, srt, credits, used = [title_event(title)], [], [], set()
    quality_report = []
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="visual-shorts-") as directory:
        work = Path(directory)
        total = 0
        with wave.open(str(work / "voice.wav"), "wb") as audio:
            audio.setparams((1, 2, rate, 0, "NONE", "not compressed"))
            for i, scene in enumerate(scenes):
                raw = b"".join(chunk.audio_int16_bytes for chunk in voice.synthesize(scene["text"]))
                frames = len(raw) // 2
                if not frames:
                    raise SystemExit(f"Scene {i + 1} has no narration.")
                intro_frames = TITLE_FRAMES if i == 0 else 0
                shot_frames = (frames * FPS + rate - 1) // rate + 5 + intro_frames
                duration = shot_frames / FPS
                clip, report = choose_footage(scene, source, duration, used, key, work / "source.mp4")
                full_width = (report["source_width"] > report["source_height"] and
                              scene["query"].lower().startswith(("green sea turtle returning", "aerial green sea turtle", "jupiter great red spot")))
                report["framing"] = "full_width" if full_width else "vertical_crop"
                quality_report.append({"scene": i + 1, "query": scene["query"], "clip": clip["url"],
                                       "start_seconds": round(total / FPS, 3),
                                       "narration_start_seconds": round((total + intro_frames) / FPS, 3),
                                       **report})
                used.add(clip["id"])
                if source == "commons":
                    if "53921478021" in clip["url"] and clip["author"] == "[1]":
                        clip["author"] = "paramsach (https://www.flickr.com/photos/paramsach/53921478021/)"
                    if clip["author"].strip("[] ").isdigit():
                        print("::warning::Check author attribution for " + clip["url"], flush=True)
                    credits.append(
                        f"{i + 1}. {clip['title']} — {clip['author']}\n"
                        f"   Source: {clip['url']}\n"
                        f"   License: {clip['license']} — {clip['license_url']}\n"
                        "   Changes: excerpted, reframed vertically, source audio removed, "
                        "with captions, narration and music added."
                    )
                else:
                    credits.append(f"{i + 1}. {clip['author']} — {clip['url']}")
                filters = render_crop(report["removed_black_margins_sample_px"]) + ",setsar=1,fps=30,format=yuv420p"
                if full_width:
                    filters = "split=2[bg][fg];[bg]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,boxblur=16:2,eq=brightness=-0.18,scale=1080:1920,setsar=1[base];[fg]scale=1080:-2,setsar=1[front];[base][front]overlay=(W-w)/2:(H-h)/2-70,setsar=1,fps=30,format=yuv420p"
                run("ffmpeg", "-v", "error", "-y", "-i", "source.mp4",
                    "-an", "-filter_threads", "2", "-vf", filters, "-frames:v", str(shot_frames),
                    "-c:v", "libx264", "-threads", "3", "-preset", "veryfast", "-crf", "19",
                    f"scene-{i}.mp4", cwd=work)
                narration_start = total + intro_frames
                before = round(narration_start * rate / FPS) - round(total * rate / FPS)
                after = round((total + shot_frames) * rate / FPS) - round(narration_start * rate / FPS)
                build_captions(scene["text"], narration_start / FPS, frames / rate, ass, srt)
                audio.writeframes(b"\0\0" * before)
                audio.writeframes(raw)
                audio.writeframes(b"\0\0" * (after - frames))
                total += shot_frames
                if total > 179 * FPS:
                    raise SystemExit("The Short exceeds 179 seconds.")
        (work / "scenes.txt").write_text("".join(f"file scene-{i}.mp4\n" for i in range(len(scenes))))
        (work / "captions.ass").write_text(ASS_HEADER + "\n".join(ass) + "\n", encoding="utf-8")
        underscore(work / "music.wav", total / FPS)
        mix = ("[1:a]aresample=48000,volume=1.18[voice];"
               "[2:a]aresample=48000,volume=0.13[bed];"
               "[voice][bed]amix=inputs=2:duration=first:normalize=0,"
               "alimiter=limit=0.79:level=false:latency=true[a]")
        run("ffmpeg", "-v", "error", "-f", "concat", "-safe", "1", "-i", "scenes.txt",
            "-i", "voice.wav", "-i", "music.wav", "-filter_threads", "2",
            "-vf", "ass=captions.ass", "-filter_complex", mix, "-map", "0:v:0", "-map", "[a]",
            "-c:v", "libx264", "-threads", "3", "-preset", "veryfast", "-crf", "21",
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", "short.mp4", cwd=work)
        run("ffmpeg", "-v", "error", "-xerror", "-i", "short.mp4", "-f", "null", "-", cwd=work)
        probe = json.loads(run("ffprobe", "-v", "error", "-show_streams", "-of", "json",
                               "short.mp4", cwd=work, capture_output=True).stdout)
        video, audio = probe["streams"]
        if (video["width"], video["height"], video["codec_name"], audio["codec_name"]) != (
                1080, 1920, "h264", "aac"):
            raise SystemExit("Unexpected output dimensions or codecs.")
        (output / "short.mp4").write_bytes((work / "short.mp4").read_bytes())
        (output / "quality.json").write_text(json.dumps(quality_report, indent=2) + "\n")
        (output / "captions-review.srt").write_text("\n\n".join(srt) + "\n", encoding="utf-8")
        footage_license = (
            "Wikimedia Commons reuse: https://commons.wikimedia.org/wiki/Commons:Reuse"
            if source == "commons" else "Pexels License: https://www.pexels.com/license/"
        )
        (output / "credits.txt").write_text(
            f"Footage mode: {source}\n" + "\n".join(credits) +
            f"\n{footage_license}\n"
            "Music: original synthesized underscore, CC0 1.0. "
            "https://creativecommons.org/publicdomain/zero/1.0/\n", encoding="utf-8")
        print(f"{len(scenes)} shots, {len(srt)} animated captions, {total / FPS:.2f} s")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", choices=("demo", "commons", "pexels"), required=True)
    parser.add_argument("--language", choices=tuple(TITLES), default="ru")
    parser.add_argument("--preset", choices=tuple(TITLES["ru"]), default="none")
    parser.add_argument("--title", default=os.environ.get("SHORT_TITLE", ""))
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=Path("dist"))
    args = parser.parse_args()
    demo = json.loads(Path("examples/visual-demo.json").read_text(encoding="utf-8"))
    if args.language == "ru":
        for scene in demo:
            scene["text"] = scene["text_ru"]
    script = os.environ.get("SHORT_SCRIPT", "")
    topic = os.environ.get("SHORT_TOPIC", "").strip()
    if args.preset != "none":
        if script.strip() or args.source == "demo":
            raise SystemExit("Presets require an automatic footage source and an empty script field.")
        folder = Path("examples/shorts")
        localized = folder / args.language / f"{args.preset}.txt"
        path = localized if localized.exists() else folder / localized.name
        script = path.read_text(encoding="utf-8")
    if args.source == "commons" and not script.strip():
        for scene in demo:
            scene["query"] = topic or "ocean waves"
    scenes = scenes_from_input(demo, script, topic)
    title = args.title.strip()
    if not title and args.preset == "none" and script.strip():
        title = " ".join(scenes[0]["text"].split()[:5])[:48].strip(" ,.:;!?")
    render(scenes, args.model, args.output, args.source, title or TITLES[args.language][args.preset])


if __name__ == "__main__":
    main()

