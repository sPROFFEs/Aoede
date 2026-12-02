#!/usr/bin/env python3
"""Regenerate the original Aoede 2026 soundtrack and cue with Linux libmp3lame."""

import ctypes
import math
from array import array
from pathlib import Path

RATE = 32000
TAU = math.tau
BEAT = 60 / 112
CHORDS = [(45, 52, 55, 60), (41, 48, 52, 55), (48, 55, 59, 64), (43, 50, 55, 57)]
OUTPUT = Path(__file__).resolve().parents[1] / "Aoede/assets/wrapped_story/audio"


def pitch(note):
    return 440 * 2 ** ((note - 69) / 12)


def bed(time, length):
    bar = int(time / (4 * BEAT))
    chord = CHORDS[bar % len(CHORDS)]
    phase = time % (4 * BEAT)
    eighth = phase % (BEAT / 2)
    amp = (1 - math.exp(-eighth * 92)) * math.exp(-eighth * 4.9)
    note = chord[int(phase / (BEAT / 2)) % len(chord)] + 12
    melody = amp * (math.sin(TAU * pitch(note) * eighth) + 0.21 * math.sin(TAU * pitch(note) * 2 * eighth))
    bass = math.sin(TAU * pitch(chord[0] - 12) * phase) * min(1, phase * 25) * math.exp(-phase / 2.8)
    beat = time % BEAT
    kick = math.sin(TAU * (47 * beat + 1.4 * (1 - math.exp(-32 * beat)))) * math.exp(-beat * 18)
    tick = math.sin(TAU * 2693 * eighth) * math.sin(TAU * 3719 * eighth) * math.exp(-eighth * 65)
    fade = min(1, time / 0.42, (length - time) / 0.42)
    return fade * (0.25 * melody + 0.12 * bass + 0.16 * kick + 0.031 * tick)


def opening(time, length):
    value = 0.0
    for start, note in [(0.05, 57), (0.27, 60), (0.48, 64), (0.72, 71)]:
        elapsed = time - start
        if elapsed > 0:
            tone = math.sin(TAU * pitch(note) * elapsed) + 0.19 * math.sin(TAU * pitch(note) * 3 * elapsed)
            value += tone * math.exp(-elapsed * 5.2) * min(1, elapsed * 70)
    return 0.32 * value * min(1, (length - time) / 0.15)


def write_mp3(file, signal, length):
    encoder = ctypes.CDLL("libmp3lame.so.0")
    encoder.lame_init.restype = ctypes.c_void_p
    state = encoder.lame_init()
    assert state
    for name in ("in_samplerate", "num_channels", "brate", "quality"):
        getattr(encoder, "lame_set_" + name).argtypes = [ctypes.c_void_p, ctypes.c_int]
    encoder.lame_set_in_samplerate(state, RATE)
    encoder.lame_set_num_channels(state, 1)
    encoder.lame_set_brate(state, 96)
    encoder.lame_set_quality(state, 2)
    encoder.lame_init_params.argtypes = [ctypes.c_void_p]
    encoder.lame_close.argtypes = [ctypes.c_void_p]
    pcm = array("h", (round(30000 * signal(i / RATE, length)) for i in range(math.floor(length * RATE))))
    samples = (ctypes.c_short * len(pcm)).from_buffer(pcm)
    output = ctypes.create_string_buffer(math.ceil(1.25 * len(samples) + 7200))
    encoder.lame_encode_buffer.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    encoder.lame_encode_flush.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
    try:
        assert encoder.lame_init_params(state) == 0
        count = encoder.lame_encode_buffer(state, samples, samples, len(samples), output, len(output))
        assert count >= 0
        end = encoder.lame_encode_flush(state, ctypes.byref(output, count), len(output) - count)
        assert end >= 0
        file.write_bytes(output.raw[: count + end])
    finally:
        encoder.lame_close(state)


if __name__ == "__main__":
    write_mp3(OUTPUT / "wrapped-background.mp3", bed, 16 * BEAT * 4)
    write_mp3(OUTPUT / "light-transition.mp3", opening, 2.4)
