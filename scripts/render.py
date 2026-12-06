"""Render a vertical Short from a UTF-8 script, one subtitle cue per line."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import textwrap
import wave

from piper import PiperVoice


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def timestamp(milliseconds):
    seconds, ms = divmod(milliseconds, 1000)
    minutes, sec = divmod(seconds, 60)
    hours, minute = divmod(minutes, 60)
    return f"{hours:02}:{minute:02}:{sec:02},{ms:03}"


def render(script, model, output):
    lines = [" ".join(line.split()) for line in script.splitlines() if line.strip()]
    if not lines or len(lines) > 60 or sum(map(len, lines)) > 2400:
        raise SystemExit("Use 1–60 nonempty cues and at most 2400 characters.")
    captions = [textwrap.wrap(line, width=32, break_long_words=True) for line in lines]
    if any(len(caption) > 3 for caption in captions):
        raise SystemExit("Split long cues into shorter lines (at most three wrapped rows).")
    if any(re.search(r"[{}\\<>\x00-\x1f]", line) for line in lines):
        raise SystemExit("Remove braces, backslashes, angle brackets and control characters.")

    voice = PiperVoice.load(model)
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="shorts-") as directory:
        work = Path(directory)
        cues = []
        total_frames = 0
        with wave.open(str(work / "voice.wav"), "wb") as audio:
            rate = voice.config.sample_rate
            audio.setparams((1, 2, rate, 0, "NONE", "not compressed"))
            for number, (line, caption) in enumerate(zip(lines, captions), start=1):
                start = total_frames * 1000 // rate
                chunks = list(voice.synthesize(line))
                frames = b"".join(chunk.audio_int16_bytes for chunk in chunks)
                if not frames:
                    raise SystemExit(f"Piper emitted no audio for cue {number}.")
                audio.writeframes(frames)
                total_frames += len(frames) // 2
                end = total_frames * 1000 // rate
                cues.append(f"{number}\n{timestamp(start)} --> {timestamp(end)}\n" +
                            "\n".join(caption))
                pause = rate * 220 // 1000
                audio.writeframes(b"\0\0" * pause)
                total_frames += pause

        duration = total_frames / rate
        if not 1 <= duration <= 179:
            raise SystemExit(f"Rendered speech must fit in 1–179 seconds, got {duration:.1f}.")

        (work / "short.srt").write_text("\n\n".join(cues) + "\n", encoding="utf-8")
        style = ("FontName=DejaVu Sans,FontSize=8.5,Bold=1,PrimaryColour=&H00FFFFFF,"
                 "OutlineColour=&H00101A2B,Outline=0.6,Shadow=0,Alignment=2,MarginV=86,MarginL=18,MarginR=18")
        filters = ("drawbox=x=90:y=280:w=110:h=10:color=0x55DFC4:t=fill,"
                   "drawbox=x=90:y=310:w=900:h=2:color=0x284660:t=fill,"
                   "drawbox=x=80:y=1040:w=920:h=380:color=0x1A3046:t=fill,"
                   "subtitles=short.srt:force_style='" + style + "'")
        run("ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
            "color=c=0x102033:s=1080x1920:r=30", "-i", "voice.wav",
            "-vf", filters, "-af", "loudnorm=I=-16:TP=-1.5:LRA=7,aresample=48000,alimiter=limit=0.79:level=false:latency=true",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-movflags", "+faststart",
            "-t", f"{duration:.6f}", "short.mp4", cwd=work)

        report = json.loads(run("ffprobe", "-v", "error", "-show_streams", "-show_format",
                                "-of", "json", "short.mp4", cwd=work, capture_output=True).stdout)
        video, audio = report["streams"]
        if (video["width"], video["height"], video["codec_name"], audio["codec_name"]) != (
                1080, 1920, "h264", "aac"):
            raise SystemExit("Unexpected video dimensions or codecs.")
        run("ffmpeg", "-v", "error", "-xerror", "-i", "short.mp4", "-f", "null", "-", cwd=work)
        for filename in ("short.mp4", "short.srt"):
            (output / filename).write_bytes((work / filename).read_bytes())
        print(f"{len(cues)} cues, {float(report['format']['duration']):.2f} s, "
              f"{report['format']['size']} bytes, 1080×1920 H.264/AAC")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--script", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=Path("dist"))
    args = parser.parse_args()
    script = os.environ.get("SHORT_SCRIPT") or args.script.read_text(encoding="utf-8")
    render(script, args.model, args.output)


if __name__ == "__main__":
    main()
