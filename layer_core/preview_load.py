# SPDX-License-Identifier: GPL-3.0-only
"""Resource sampling only while there is preview work to do."""
import ctypes
from pathlib import Path
import signal
import subprocess
import time


def cpu_sample():
    with open("/proc/stat") as stream:
        counters = list(map(int, stream.readline().split()[1:9]))
    return sum(counters), counters[3] + counters[4]


def cpu_percent(before, after):
    total = after[0] - before[0]
    return 100 * (1 - (after[1] - before[1]) / total) if total > 0 else 100


def available_kib():
    with open("/proc/meminfo") as stream:
        for line in stream:
            if line.startswith("MemAvailable:"):
                return int(line.split()[1])
    return 0


class GpuLoad:
    """DRM busy counters and optional NVML. Never poll a suspended card."""
    def __init__(self):
        self.cards = []
        self.nvidia = []
        self.nvml = None
        for device in Path("/sys/class/drm").glob("card[0-9]*/device"):
            if not device.parent.name[4:].isdigit():
                continue
            if (device / "gpu_busy_percent").exists():
                self.cards.append(device)
            try:
                if (device / "vendor").read_text().strip() == "0x10de":
                    self.nvidia.append(device)
            except OSError:
                continue

    @staticmethod
    def active(device):
        try:
            return (device / "power/runtime_status").read_text().strip() not in ("suspended", "suspending")
        except OSError:
            return True

    def nv_load(self):
        if self.nvml is None:
            try:
                lib = ctypes.CDLL("libnvidia-ml.so.1")
                self.nvml = lib if lib.nvmlInit_v2() == 0 else False
            except (OSError, AttributeError):
                self.nvml = False
        if not self.nvml:
            return 0
        count = ctypes.c_uint()
        peak = 0
        if self.nvml.nvmlDeviceGetCount_v2(ctypes.byref(count)) == 0:
            for i in range(count.value):
                handle = ctypes.c_void_p()
                rates = (ctypes.c_uint * 2)()
                if (self.nvml.nvmlDeviceGetHandleByIndex_v2(i, ctypes.byref(handle)) == 0
                        and self.nvml.nvmlDeviceGetUtilizationRates(handle, rates) == 0):
                    peak = max(peak, *rates)
        return peak

    def peak(self):
        peak = 0
        for device in self.cards:
            if self.active(device):
                try:
                    peak = max(peak, int((device / "gpu_busy_percent").read_text()))
                except (OSError, ValueError):
                    continue
        if self.nvidia and all(map(self.active, self.nvidia)):
            peak = max(peak, self.nv_load())
        return peak

    def close(self):
        if self.nvml:
            self.nvml.nvmlShutdown()
            self.nvml = None


class LoadGate:
    """Pause decoding under pressure. Require two cool samples before resuming."""
    def __init__(self, current):
        self.current = current
        self.gpu = GpuLoad()
        self.cpu = cpu_sample()
        self.next_check = time.monotonic() + 0.25
        self.cool = 0

    def check(self):
        if not self.current():
            raise InterruptedError("Preview preference changed")
        sample = cpu_sample()
        cpu = cpu_percent(self.cpu, sample)
        self.cpu = sample
        peak = max(cpu, self.gpu.peak())
        if peak >= 90 or available_kib() < 768 * 1024:
            self.cool = 0
        elif self.cool < 2:
            self.cool = self.cool + 1 if peak < 82 else 0
        self.next_check = time.monotonic() + (0.25 if self.cool else 1.5)
        return self.cool >= 2

    def wait(self):
        while self.cool < 2 or time.monotonic() >= self.next_check:
            time.sleep(max(0, self.next_check - time.monotonic()))
            if self.check():
                break

    def run(self, args, output, source=None, timeout=12):
        self.wait()
        with subprocess.Popen(args, stdin=source or subprocess.DEVNULL, stdout=output,
                              stderr=subprocess.DEVNULL) as child:
            remaining = timeout
            try:
                while child.poll() is None:
                    start = time.monotonic()
                    try:
                        child.wait(timeout=max(0, min(remaining, self.next_check - start)))
                        break
                    except subprocess.TimeoutExpired:
                        remaining -= time.monotonic() - start
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(args[0], timeout)
                    if not self.check():
                        child.send_signal(signal.SIGSTOP)
                        self.wait()
                        child.send_signal(signal.SIGCONT)
                if child.returncode:
                    raise subprocess.CalledProcessError(child.returncode, args[0])
            finally:
                if child.poll() is None:
                    child.kill()
