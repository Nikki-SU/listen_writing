"""Offline verification of the icon pipeline (no Node needed).

1. Replicates embed-backend.mjs's file collection + .bat normalization and
   checks that app-icon.b64 is included, ASCII-only, and version is bumped.
2. Simulates the guided install writing all bootstrap files into a clean
   workspace, then decodes app-icon.b64 back to an ICO and checks its header.
"""

import base64
import os
import re
import struct
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def normalize(name, text):
    lf = text.replace("\r\n", "\n")
    if name.endswith(".bat"):
        bad = [ch for ch in lf if ord(ch) > 0x7F]
        assert not bad, f"{name}: non-ASCII {bad[:5]}"
        return lf.replace("\n", "\r\n")
    return lf


def main():
    # 1. Version bump check.
    models = open(os.path.join(ROOT, "backend", "models.py"), encoding="utf-8").read()
    vm = re.search(
        r'APP_VERSION\s*=\s*\{\s*"frontend":\s*(\d+),\s*"backend":\s*(\d+),\s*"model":\s*(\d+),\s*"data":\s*(\d+)',
        models,
    )
    assert vm, "APP_VERSION not found"
    fe, be = int(vm.group(1)), int(vm.group(2))
    assert fe >= 122 and be >= 76, f"expected >=122/76, got {fe}/{be}"
    print(f"version: frontend={fe} backend={be}")

    # 2. Replicate embed file collection.
    py_files = [
        "main.py", "models.py", "storage.py", "transcriber.py", "audio.py",
        "diarize.py", "llm.py", "collab.py", "peers.py", "leaf.py", "preload.py",
        "kb.py", "kb_docs.py", "kb_search.py", "kb_chat.py", "kb_embed.py",
        "mineru.py", "transcript_parse.py",
    ]
    files = []
    for f in py_files:
        files.append(("backend/" + f, normalize(f, open(os.path.join(ROOT, "backend", f), encoding="utf-8").read())))
    files.append(("requirements.txt", normalize("requirements.txt", open(os.path.join(ROOT, "backend", "requirements.txt"), encoding="utf-8").read())))
    boot_dir = os.path.join(ROOT, "bootstrap")
    for f in sorted(os.listdir(boot_dir)):
        files.append((f, normalize(f, open(os.path.join(boot_dir, f), encoding="utf-8").read())))
    names = [n for n, _ in files]
    assert "app-icon.b64" in names, "app-icon.b64 not embedded"
    assert "run-windows.bat" in names, "run-windows.bat not embedded"
    print(f"embedded files: {len(files)} (includes app-icon.b64)")

    # 3. Simulate a clean-workspace guided install into a temp dir.
    with tempfile.TemporaryDirectory() as ws:
        for rel, content in files:
            dest = os.path.join(ws, *rel.split("/"))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "w", encoding="utf-8", newline="") as fh:
                fh.write(content)
        # Decode the icon the same way run-windows.bat does.
        b64 = open(os.path.join(ws, "app-icon.b64"), encoding="ascii").read().strip()
        ico = base64.b64decode(b64)
        assert ico[:4] == b"\x00\x00\x01\x00", "bad ICO magic"
        count = struct.unpack_from("<H", ico, 4)[0]
        assert count == 4, f"bad ICO entry count {count}"
        for i in range(count):
            w, h, *_ = struct.unpack_from("<BBBBHHII", ico, 6 + 16 * i)
            assert (w, h) in ((16, 16), (32, 32), (48, 48), (64, 64))
        print(f"clean workspace: wrote {len(files)} files, decoded ICO {len(ico)} bytes / {count} sizes")
    print("ALL CHECKS PASSED")


if __name__ == "__main__":
    main()
