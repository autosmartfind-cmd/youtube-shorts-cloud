from pathlib import Path

path = Path("src/facerender/modules/make_animation.py")
text = path.read_text()
text = text.replace(
    "        for frame_idx in tqdm(range(frame_count), 'Face Renderer:'):",
    "        start = int(os.environ['SADTALKER_SHARD_START'])\n"
    "        end = min(frame_count, int(os.environ['SADTALKER_SHARD_END']))\n"
    "        assert 0 <= start < end <= frame_count\n"
    "        for frame_idx in tqdm(range(start, end), 'Face Renderer:'):"
)
text = text.replace(
    "        predictions_ts = torch.stack(predictions, dim=1)",
    "        if len(predictions) != end - start:\n"
    "            raise RuntimeError('Incomplete shard')\n"
    "        raise SystemExit(0)"
)
path.write_text(text)
