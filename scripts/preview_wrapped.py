#!/usr/bin/env python3
"""Loopback-only audiovisual fixture for the existing web and Android Wrapped entry points."""

import io
import math
import sys
import wave
from array import array
from functools import lru_cache
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "android"))

from visual_reference import TRACKS, Reference

ARTISTS = [
    {"artist": track["artist"], "stream_count": 440 - 54 * i, "artist_image": f"/fixture/art/{i + 1}.png"}
    for i, track in enumerate(TRACKS[:5])
]
ARTISTS[4]["artist"] = "Radio Atlas and the Midnight Orchestra"
ARTISTS[4]["stream_count"] = 141


@lru_cache(maxsize=6)
def preview_audio(track_id):
    rate = 22050
    pitch = (130.81, 146.83, 164.81, 174.61, 196.0, 220.0)[(track_id - 1) % 6]
    samples = array("h")
    for frame in range(rate * 18):
        t = frame / rate
        pulse = math.exp(-7 * (t % 0.5))
        body = math.sin(2 * math.pi * pitch * t) + 0.39 * math.sin(3 * math.pi * pitch * t)
        samples.append(int(7800 * body * (0.32 + 0.58 * pulse)))
    if sys.byteorder == "big":
        samples.byteswap()
    out = io.BytesIO()
    with wave.open(out, "wb") as file:
        file.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        file.writeframes(samples.tobytes())
    return out.getvalue()


class WrappedPreview(Reference):
    def send(self, *args, **kwargs):
        try:
            super().send(*args, **kwargs)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        path = urlsplit(self.path).path
        if path.startswith("/api/stream/") and path.rsplit("/", 1)[-1].isdigit():
            track_id = int(path.rsplit("/", 1)[-1])
            data = preview_audio(track_id)
            offset = self.headers.get("Range", "bytes=0-").partition("=")[2].partition("-")[0]
            start = int(offset) if offset.isdigit() else 0
            if start >= len(data):
                return self.send(b"", "audio/wav", 416, {"Content-Range": f"bytes */{len(data)}"})
            headers = {"Accept-Ranges": "bytes"}
            if "Range" in self.headers:
                headers["Content-Range"] = f"bytes {start}-{len(data) - 1}/{len(data)}"
            return self.send(data[start:], "audio/wav", 206 if "Range" in self.headers else 200, headers)
        if path.startswith("/api/track/") and path.endswith("/gain"):
            return self.send({"gain_db": 0.0, "peak": 0.55})
        if path == "/api/wrapped/2026/party":
            users = ["visual", "nightshift", "mar", "lena", "jay"]
            return self.send(
                {
                    "enabled": True,
                    "visible": True,
                    "most_minutes_listened": [
                        {"rank": i + 1, "username": name, "minutes_listened": 26341 - i * 3110}
                        for i, name in enumerate(users)
                    ],
                    "biggest_repeaters": [
                        {"rank": i + 1, "username": name, "stream_count": 296 - i * 37}
                        for i, name in enumerate(users[1:] + users[:1])
                    ],
                }
            )
        if path == "/api/wrapped/2026":
            return self.send(
                {
                    "enabled": True,
                    "visible": True,
                    "year": 2026,
                    "minutes_listened": 26341,
                    "qualified_event_count": 4821,
                    "top_artists": ARTISTS,
                    "top_songs_playlist": {
                        "tracks": [
                            {**track, "duration": 18, "stream_count": 296 - i * 27} for i, track in enumerate(TRACKS)
                        ]
                    },
                    "top_artist_sprint": [
                        {
                            "month": month,
                            "artists": [
                                {
                                    **ARTISTS[(month + i) % 5],
                                    "stream_count": 42 - i * 6,
                                    "played_seconds": 3140 - i * 470,
                                }
                                for i in range(5)
                            ],
                        }
                        for month in range(1, 13)
                    ],
                    "artist_clip": {
                        "title": "A message from Aoede",
                        "message": "Some songs mark the weeks. Others make a place feel like yours. "
                        "These are the sounds you came back to, and the year only you could make.",
                    },
                }
            )
        return super().do_GET()


if __name__ == "__main__":
    print("Aoede Wrapped development preview at http://127.0.0.1:8765/wrapped/story/2026", flush=True)
    ThreadingHTTPServer(("127.0.0.1", 8765), WrappedPreview).serve_forever()
