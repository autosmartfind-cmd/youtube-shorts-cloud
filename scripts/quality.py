"""Inspect video samples in the same center crop used for the final Short."""
import json
import re
from subprocess import CalledProcessError

import numpy as np

from render import run

SAMPLE_WIDTH = 216
SAMPLE_HEIGHT = 384
VERTICAL_CROP = "scale={width}:{height}:force_original_aspect_ratio=increase:force_divisible_by=2,crop={width}:{height}"
MIN_SHORT_SIDE = 720
MAX_CANDIDATES = 6


class RejectedFootage(ValueError):
    pass


def words(text):
    return {
        re.sub(r"(?<=[a-z]{3})s$", "", word)
        for word in re.findall(r"[^\W_]+", text.casefold())
        if len(word) > 2 and word not in {"the", "and", "with", "from", "video"}
    }


def relevance(clip, query, narration):
    # A minus-prefixed token is a search exclusion, not a positive keyword.
    terms = words(re.sub(r"(?<!\S)-\w+", "", query))
    title = words(clip["title"])
    matches = terms & title
    if terms and len(matches) * 2 < len(terms):
        return None
    return (len(matches), len(words(narration) & title))


def black_margins(frame):
    margins = []
    for edge in (frame, frame[::-1], frame.T, frame.T[::-1]):
        is_dark = (edge <= 20).mean(axis=1) >= 0.98
        dark_lines = next((i for i, dark in enumerate(is_dark) if not dark), len(is_dark))
        if 3 <= dark_lines <= len(edge) // 3:
            inside = edge[dark_lines:dark_lines + 5]
            if (inside > 30).mean() > 0.16:
                margins.append(dark_lines)
                continue
        margins.append(0)
    return margins


def persistent_margins(frames):
    return [int(np.median([x for x in edge if x])) + 2 if sum(x > 0 for x in edge) >= 2 else 0
            for edge in zip(*(black_margins(frame) for frame in frames))]


def render_crop(margins):
    base = VERTICAL_CROP.format(width=1080, height=1920)
    top, bottom, left, right = (5 * margin for margin in margins)
    if not any(margins):
        return base
    width, height = 1080 - left - right, 1920 - top - bottom
    return (f"{base},crop={width}:{height}:{left}:{top}," +
            VERTICAL_CROP.format(width=1080, height=1920))



def inspect(path, duration):
    try:
        info = json.loads(run("ffprobe", "-v", "error", "-select_streams", "v:0",
                              "-show_streams", "-of", "json", str(path), capture_output=True).stdout)
        video = info["streams"][0]
        width, height = int(video["width"]), int(video["height"])
        rotation = next((item.get("rotation", 0) for item in video.get("side_data_list", [])
                         if "rotation" in item), 0)
        if rotation % 180:
            width, height = height, width
        if min(width, height) < MIN_SHORT_SIDE:
            raise RejectedFootage(f"source is {width}x{height}; minimum short side is {MIN_SHORT_SIDE}px")
        crop = VERTICAL_CROP.format(width=SAMPLE_WIDTH, height=SAMPLE_HEIGHT)
        result = run("ffmpeg", "-v", "error", "-threads", "2", "-i", str(path),
                     "-t", f"{duration:.3f}", "-filter_threads", "2",
                     "-vf", f"fps={5 / duration:.6f},{crop},format=gray",
                     "-frames:v", "5", "-f", "rawvideo", "-", capture_output=True)
    except (CalledProcessError, IndexError, KeyError) as error:
        raise RejectedFootage("video probe or sample decoding failed") from error

    frames = np.frombuffer(result.stdout, dtype=np.uint8).reshape(-1, SAMPLE_HEIGHT, SAMPLE_WIDTH)
    if len(frames) < 3:
        raise RejectedFootage("not enough frames in the requested excerpt")
    margins = persistent_margins(frames)
    if any(margins):
        top, bottom, left, right = margins
        trimmed = frames[:, top:SAMPLE_HEIGHT - bottom, left:SAMPLE_WIDTH - right]
        trim_height, trim_width = trimmed.shape[1:]
        if min(trim_width / SAMPLE_WIDTH, trim_height / SAMPLE_HEIGHT) < 0.70:
            raise RejectedFootage("black bars would require excessive cropping")
        # The render fills the original aspect ratio after removing edge strips.
        crop_width = min(trim_width, round(trim_height * SAMPLE_WIDTH / SAMPLE_HEIGHT))
        crop_height = min(trim_height, round(trim_width * SAMPLE_HEIGHT / SAMPLE_WIDTH))
        x, y = (trim_width - crop_width) // 2, (trim_height - crop_height) // 2
        frames = trimmed[:, y:y + crop_height, x:x + crop_width]
        if any(persistent_margins(frames)):
            raise RejectedFootage("persistent black bars remain after trimming")
    upper = np.percentile(frames, 90, axis=(1, 2))
    mean = frames.mean(axis=(1, 2))
    if (upper < 47).any() or (mean > 233).sum() >= 3:
        raise RejectedFootage("sample is too dark or overexposed")
    pixels = frames.astype(np.float32)
    center = pixels[:, 1:-1, 1:-1]
    laplace = 4 * center - (pixels[:, 2:, 1:-1] + pixels[:, :-2, 1:-1]
                            + pixels[:, 1:-1, 2:] + pixels[:, 1:-1, :-2])
    sharpness = float(np.median(laplace.var(axis=(1, 2))))
    if sharpness < 9:
        raise RejectedFootage(f"blurred sample (sharpness {sharpness:.1f})")
    return {"source_width": width, "source_height": height, "sampled_frames": len(frames),
            "mean_luminance": round(float(np.median(mean)), 1),
            "sharpness": round(sharpness, 1), "black_bars_detected": False,
            "removed_black_margins_sample_px": margins}
