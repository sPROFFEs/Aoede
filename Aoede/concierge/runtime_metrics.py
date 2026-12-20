"""One day of per-minute operational counters for the current process."""

import asyncio
import re
import time
from collections import Counter, OrderedDict, deque
from threading import Lock

import psutil

_lock = Lock()
_history = deque(maxlen=1440)
_clients = Counter()
_incidents = OrderedDict()
_count = _errors = _total = 0
_agent = re.compile(r"(AoedeAndroid|AoedeDesktop|AoedeWrapper|AoedeiOS)/([0-9.]{1,16})", re.I)


_browser = re.compile(r"(Chrome|Firefox|Edg|Version)/([0-9.]{1,16})", re.I)


def observe(route, status, duration, agent):
    global _count, _errors, _total
    match = _agent.search(agent[:512]) or _browser.search(agent[:512])
    client = match[0] if match else "Other"
    with _lock:
        _count += 1
        _errors += int(status >= 400)
        _total += duration
        _clients[client if client in _clients or len(_clients) < 64 else "Other"] += 1
        if status >= 400 or duration >= 2000:
            key = (route, status)
            item = _incidents.pop(key, None) or dict(route=route, status=status, count=0, peak=0)
            item.update(
                count=item["count"] + 1,
                peak=max(item["peak"], round(duration)),
                last=time.strftime("%H:%M UTC", time.gmtime()),
            )
            _incidents[key] = item
            if len(_incidents) > 64:
                _incidents.popitem(last=False)


async def sample():
    global _count, _errors, _total
    while True:
        await asyncio.sleep(60)
        cpu, ram = await asyncio.to_thread(lambda: (psutil.cpu_percent(None), psutil.virtual_memory().percent))
        with _lock:
            _history.append((round(cpu), round(ram), round(_total / max(_count, 1)), _errors, _count))
            _count = _errors = _total = 0


def snapshot():
    with _lock:
        history = list(_history)
        clients = _clients.most_common(12)
        incidents = [item.copy() for item in reversed(_incidents.values())][:16]
    charts = []
    for i, name in enumerate(("CPU %", "RAM %", "Mean response headers · ms", "HTTP errors", "Requests")):
        values = [row[i] for row in history]
        top = 100 if i < 2 else max([1, *values])
        points = " ".join(f"{n},{100 - round(v * 100 / top)}" for n, v in enumerate(values))
        charts.append(
            dict(
                name=name,
                points=points,
                width=max(1, len(values) - 1),
                latest=values[-1] if values else None,
                peak=max(values, default=0),
            )
        )
    return dict(charts=charts, minutes=len(history), clients=clients, incidents=incidents)
