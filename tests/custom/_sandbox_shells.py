"""Shell helpers shared by the sandbox rename tests (imported, not collected)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path


def busybox_bin_dir(tmp_path: Path) -> str:
    """A directory of busybox applet links, to put first on ``PATH`` for a ``busybox sh`` test.

    A busybox built without "prefer applets" (Ubuntu's ``busybox`` package) runs ``mv`` and the
    other commands it finds on ``PATH``, i.e. GNU coreutils, unless its own applets come first.
    Callers skip the busybox case when ``busybox`` is not installed.
    """
    busybox = shutil.which("busybox")
    assert busybox is not None, "busybox is not installed"
    bin_dir = tmp_path / "busybox-bin"
    bin_dir.mkdir()
    applets = subprocess.run([busybox, "--list"], check=True, capture_output=True, text=True).stdout.split()
    for applet in applets:
        if applet != "busybox":
            (bin_dir / applet).symlink_to(busybox)
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    probe = subprocess.run([busybox, "sh", "-c", "mv --help 2>&1"], env=env, capture_output=True, text=True)
    assert "BusyBox" in probe.stdout, f"`mv` under busybox sh is not busybox's: {probe.stdout!r}"
    return str(bin_dir)
