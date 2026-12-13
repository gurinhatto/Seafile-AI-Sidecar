"""When the curator may run: inside its time window (or outside it while the board is idle),
and only while the board has room.

CPU and memory are read from /proc, which in a container shows the whole board
(Seafile, MariaDB and the other containers included), which is what matters here.
"""

from __future__ import annotations

import glob
import time
from datetime import datetime, time as dtime, timedelta
from pathlib import Path

from ..config import Settings


def _cpu_times(path: str = "/proc/stat") -> tuple[int, int]:
    with open(path) as f:
        fields = [int(x) for x in f.readline().split()[1:]]
    idle = fields[3] + (fields[4] if len(fields) > 4 else 0)  # idle + iowait
    return sum(fields[:8]), idle


def cpu_percent(sample: float = 2.0, path: str = "/proc/stat") -> float | None:
    """Board-wide CPU use over `sample` seconds, 0..100. None when /proc is not readable."""
    try:
        t1, i1 = _cpu_times(path)
        time.sleep(sample)
        t2, i2 = _cpu_times(path)
    except (OSError, ValueError, IndexError):
        return None
    total = t2 - t1
    return 100.0 * (total - (i2 - i1)) / total if total > 0 else 0.0


def mem_available_mb(path: str = "/proc/meminfo") -> int | None:
    try:
        for line in Path(path).read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def max_temp_c(pattern: str = "/sys/class/thermal/thermal_zone*/temp") -> float | None:
    temps = []
    for p in glob.glob(pattern):
        try:
            temps.append(int(Path(p).read_text().strip()) / 1000.0)
        except (OSError, ValueError):
            continue
    return max(temps) if temps else None


def busy_reason(settings: Settings, cpu: float | None = None, max_cpu: float | None = None) -> str | None:
    """Why the curator should hibernate now, or None when it may work.
    max_cpu: the CPU limit, default LLM_MAX_CPU (the night's); idle time uses a lower one."""
    cpu = cpu_percent() if cpu is None else cpu
    limit = settings.llm_max_cpu if max_cpu is None else max_cpu
    if cpu is not None and cpu >= limit:
        return f"cpu {cpu:.0f}% >= {limit:.0f}%"
    mem = mem_available_mb()
    if mem is not None and mem < settings.llm_min_free_mb:
        return f"memory {mem} MB free < {settings.llm_min_free_mb} MB"
    temp = max_temp_c()
    if temp is not None and temp >= settings.llm_max_temp_c:
        return f"temperature {temp:.0f}°C >= {settings.llm_max_temp_c:.0f}°C"
    return None


def parse_window(value: str) -> tuple[dtime, dtime] | None:
    """'01:00-06:30' -> (01:00, 06:30). 'always' (or empty) -> None. May wrap midnight: '22:00-06:00'."""
    value = (value or "").strip().lower()
    if value in ("", "always", "any", "24h"):
        return None
    a, _, b = value.partition("-")
    return dtime.fromisoformat(a.strip()), dtime.fromisoformat(b.strip())


def in_window(window: tuple[dtime, dtime] | None, at: datetime) -> bool:
    if window is None:
        return True
    start, end = window
    t = at.time()
    return start <= t < end if start <= end else (t >= start or t < end)


def seconds_until_window(window: tuple[dtime, dtime] | None, at: datetime) -> float:
    if in_window(window, at):
        return 0.0
    start = datetime.combine(at.date(), window[0])  # type: ignore[index]
    if start <= at:
        start += timedelta(days=1)
    return (start - at).total_seconds()
