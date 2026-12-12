"""Simulated API and file reads only. No vendor module, hardware or OS processes."""

import sys
from types import SimpleNamespace

import pytest

from examples import nvidia_probe as probe


@pytest.fixture
def sensor(monkeypatch):
    class API:
        def __init__(self):
            self.events = []
            self.compute = [SimpleNamespace(pid=71, usedGpuMemory=9 * probe.MIB)]
            self.graphics = [SimpleNamespace(pid=71, usedGpuMemory=9 * probe.MIB + 1)]
            self.uuid = "GPU-paper"
            self.start = 123
            self.unstable = False

        def nvmlInit(self):
            self.events.append("start")

        def nvmlShutdown(self):
            self.events.append("end")

        def nvmlDeviceGetHandleByUUID(self, uuid):
            return uuid

        def nvmlDeviceGetUUID(self, handle):
            return self.uuid

        def nvmlDeviceGetComputeRunningProcesses(self, handle):
            return self.compute

        def nvmlDeviceGetGraphicsRunningProcesses(self, handle):
            return self.graphics

        def nvmlDeviceGetMemoryInfo(self, handle):
            if self.unstable:
                self.start += 1
            return SimpleNamespace(free=201 * probe.MIB - 1)

        def file(self, path):
            if path.endswith("boot_id"):
                return SimpleNamespace(read_text=lambda: "paper-boot\n")
            assert path == "/proc/71/stat"
            return SimpleNamespace(read_text=lambda: "71 (name with ) ) S " + "0 " * 18 + str(self.start))

    api = API()
    monkeypatch.setitem(sys.modules, "pynvml", api)
    monkeypatch.setattr(probe, "Path", api.file)
    return api


def test_reference_probe_merges_duplicates_and_rounds_conservatively(sensor):
    sample = probe.run({"kind": "probe", "devices": [sensor.uuid]})
    assert sample[sensor.uuid] == dict(free=200, pids=[dict(pid=71, mib=10, start="paper-boot/123")])
    assert sensor.events == ["start", "end"]


@pytest.mark.parametrize("failure", ["reuse", "counter", "wrong_uuid", "ordinal", "permission"])
def test_reference_probe_rejects_ambiguous_snapshots(sensor, failure):
    device = sensor.uuid
    if failure == "reuse":
        sensor.unstable = True
    if failure == "counter":
        sensor.compute[0].usedGpuMemory = None
    if failure == "wrong_uuid":
        device = "GPU-pap"
    if failure == "ordinal":
        device = "ordinal"
    if failure == "permission":

        def denied(handle):
            raise PermissionError("no visibility")

        sensor.nvmlDeviceGetGraphicsRunningProcesses = denied
    with pytest.raises((ValueError, PermissionError)):
        probe.run({"kind": "probe", "devices": [device]})
    assert sensor.events == ["start", "end"]
