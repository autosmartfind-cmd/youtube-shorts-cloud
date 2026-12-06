"""Original synthesized underscore. No third-party composition or samples."""
from array import array
from math import exp, pi, sin
import wave


def underscore(path, duration):
    rate = 24000
    notes = (45, 52, 57, 60, 48, 55, 60, 64, 43, 50, 55, 59, 41, 48, 53, 57)
    beat = rate * 3 // 5
    count = round(rate * duration)
    buffer = [0.0] * count
    for step, start in enumerate(range(0, count, beat)):
        frequency = 440 * 2 ** ((notes[step % len(notes)] - 69) / 12)
        angular = 2 * pi * frequency / rate
        for index in range(min(2 * beat, count - start)):
            t = index / rate
            attack = min(1, t / 0.035)
            tone = sin(angular * index) + 0.24 * sin(angular * index * 2)
            buffer[start + index] += 0.21 * attack * exp(-4 * t) * tone
    samples = array("h", (round(32767 * sample * min(1, (count - i) / (rate * 0.7)))
                          for i, sample in enumerate(buffer)))
    with wave.open(str(path), "wb") as audio:
        audio.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        audio.writeframes(samples.tobytes())
