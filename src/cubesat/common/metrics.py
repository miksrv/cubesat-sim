"""Host health metrics, collected with ``psutil``.

Recorded alongside every telemetry row: on a satellite the computer's own
temperature and free space are as much telemetry as the battery is.
"""

from __future__ import annotations

import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

import psutil


@dataclass(frozen=True)
class SystemMetrics:
    cpu_percent: float
    ram_percent: float
    swap_percent: float
    disk_percent: float
    uptime_seconds: float
    cpu_temperature: float | None

    def as_dict(self) -> dict[str, float | None]:
        return asdict(self)


class _CpuLoad:
    """CPU load since the previous reading, for the whole process.

    ``psutil.cpu_percent(interval=None)`` keeps its previous reading per thread,
    so the first question answered on the MQTT thread compared two readings
    microseconds apart and reported an idle CPU whatever the load.
    """

    #: Closer readings than this are the same answer: the kernel counts in ticks
    #: of 10 ms, and a shorter span is mostly rounding.
    MIN_SPAN_SEC = 1.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._at = time.monotonic()
        self._busy, self._total = self._read()
        self._last: float | None = None

    @staticmethod
    def _read() -> tuple[float, float]:
        times = psutil.cpu_times()._asdict()
        # Linux counts guest time inside user and nice already.
        total = sum(times.values()) - times.get("guest", 0.0) - times.get("guest_nice", 0.0)
        return total - times["idle"] - times.get("iowait", 0.0), total

    def percent(self) -> float:
        with self._lock:
            now = time.monotonic()
            if now - self._at < self.MIN_SPAN_SEC:
                if self._last is None:
                    self._last = psutil.cpu_percent(interval=0.1)
                return self._last
            busy, total = self._read()
            span = total - self._total
            load = 100.0 * (busy - self._busy) / span if span > 0 else 0.0
            self._at, self._busy, self._total = now, busy, total
            self._last = round(min(100.0, max(0.0, load)), 1)
            return self._last


_cpu_load = _CpuLoad()


def _cpu_temperature() -> float | None:
    """CPU temperature in degrees Celsius, or None where it is not exposed.

    ``psutil.sensors_temperatures`` does not exist on macOS at all, and returns
    an empty mapping on some Linux builds, so both are treated as "unknown"
    rather than as an error: a missing reading must not stop telemetry.
    """
    getter = getattr(psutil, "sensors_temperatures", None)
    if getter is not None:
        try:
            for entries in (getter() or {}).values():
                for entry in entries:
                    if entry.current:
                        return float(entry.current)
        except OSError:
            pass
    # Raspberry Pi always has this, even when psutil reports nothing.
    sysfs = Path("/sys/class/thermal/thermal_zone0/temp")
    try:
        return int(sysfs.read_text().strip()) / 1000.0
    except (OSError, ValueError):
        return None


def collect(disk_path: str = "/") -> SystemMetrics:
    return SystemMetrics(
        cpu_percent=_cpu_load.percent(),
        ram_percent=psutil.virtual_memory().percent,
        swap_percent=psutil.swap_memory().percent,
        disk_percent=psutil.disk_usage(disk_path).percent,
        uptime_seconds=max(0.0, time.time() - psutil.boot_time()),
        cpu_temperature=_cpu_temperature(),
    )
