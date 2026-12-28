"""Component test verifying RemoteFS._range executes the dd slice command via sh."""
from __future__ import annotations

import subprocess

from openprogram.host.machines.remote import RemoteFS


def test_remote_range_uses_dd_and_reads_exact_slice(tmp_path):
    sample = tmp_path / "data.bin"
    payload = bytes(range(256)) * 600  # 153600 bytes (> 2 * 65536)
    sample.write_bytes(payload)

    for first, last in [(0, 99), (65530, 65545), (70000, 140000)]:
        cmd = RemoteFS._range(str(sample), first, last, most=50000)
        assert "dd if=" in cmd
        proc = subprocess.run(["sh", "-c", cmd], capture_output=True, check=True)
        head, _, body = proc.stdout.partition(b"\n")
        size, a, e = (int(x) for x in head.split())
        expected_len = min(e - a + 1, 50000)
        assert size == len(payload)
        assert body == payload[first : first + expected_len]
