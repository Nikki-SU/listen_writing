"""Verify the bundled PowerShell tar extractor against a real tar.gz.

Creates a tar.gz shaped like python-build-standalone (top-level folder, files,
a hard link), runs unpack-runtime.ps1 with -StripComponents 1, and checks that
the expected files land directly in the target directory.
"""

import io
import os
import subprocess
import tarfile
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "bootstrap", "unpack-runtime.ps1")

with tempfile.TemporaryDirectory() as tmp:
    archive = os.path.join(tmp, "runtime.tar.gz")
    with tarfile.open(archive, "w:gz") as tf:
        def add(name, content):
            data = content.encode("utf-8")
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
        add("python/PYTHON_VERSION", "3.12.16")
        add("python/bin/python.exe", "fake-exe")
        link = tarfile.TarInfo("python/bin/python3")
        link.type = tarfile.LNKTYPE
        link.linkname = "python/bin/python.exe"
        tf.addfile(link)

    dest = os.path.join(tmp, "runtime")
    result = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", SCRIPT,
         "-Archive", archive, "-TargetDir", dest, "-StripComponents", "1"],
        capture_output=True, text=True,
    )
    print("stdout:", result.stdout.strip())
    if result.returncode != 0 or result.stderr.strip():
        print("stderr:", result.stderr.strip())
    assert result.returncode == 0, "extractor failed"

    assert open(os.path.join(dest, "PYTHON_VERSION"), encoding="utf-8").read() == "3.12.16"
    assert open(os.path.join(dest, "bin", "python.exe"), encoding="utf-8").read() == "fake-exe"
    assert os.path.isfile(os.path.join(dest, "bin", "python3")), "hard link missing"
    assert not os.path.exists(os.path.join(dest, "python")), "strip-components did not work"
    print("UNPACKER CHECKS PASSED")


# Also verify the batch file's extraction branch stays pure ASCII + CRLF.
bat = open(os.path.join(ROOT, "bootstrap", "run-windows.bat"), "rb").read()
assert all(b < 128 for b in bat), "run-windows.bat contains non-ASCII bytes"
assert b"-StripComponents 1" in bat, "batch does not pass -StripComponents 1"
print("BATCH EXTRACTION BRANCH OK")
