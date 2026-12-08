"""Regenerate frontend/src/bootstrapFiles.ts and public/version.json from source.

Mirrors frontend/scripts/embed-backend.mjs exactly so a checkout without Node
still has generated files consistent with the source (CI rebuilds them anyway).
"""

import json
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

PY_FILES = [
    "main.py", "models.py", "storage.py", "transcriber.py", "audio.py",
    "diarize.py", "llm.py", "collab.py", "peers.py", "leaf.py", "preload.py",
    "fetch.py", "preflight.py",
    "kb.py", "kb_docs.py", "kb_search.py", "kb_chat.py", "kb_embed.py",
    "mineru.py", "transcript_parse.py",
]
LAUNCHER_ENTRIES = {"start-windows.bat", "start.sh", "start-mac.command"}
LAUNCHER_UPDATABLE = {"run-windows.bat", "run.sh"}


def normalize(name, text):
    lf = text.replace("\r\n", "\n")
    if name.endswith(".bat"):
        bad = [ch for ch in lf if ord(ch) > 0x7F]
        assert not bad, f"{name}: non-ASCII {bad[:5]}"
        return lf.replace("\n", "\r\n")
    return lf


def main():
    files = []
    for f in PY_FILES:
        text = open(os.path.join(ROOT, "backend", f), encoding="utf-8").read()
        files.append({"path": f"backend/{f}", "content": normalize(f, text)})
    req = open(os.path.join(ROOT, "backend", "requirements.txt"), encoding="utf-8").read()
    files.append({"path": "requirements.txt", "content": normalize("requirements.txt", req)})

    boot_dir = os.path.join(ROOT, "bootstrap")
    for f in sorted(os.listdir(boot_dir)):
        text = open(os.path.join(boot_dir, f), encoding="utf-8").read()
        files.append({
            "path": f,
            "launcher": f in LAUNCHER_ENTRIES,
            "promote": f in LAUNCHER_UPDATABLE,
            "content": normalize(f, text),
        })

    models = open(os.path.join(ROOT, "backend", "models.py"), encoding="utf-8").read()
    vm = re.search(
        r'APP_VERSION\s*=\s*\{\s*"frontend":\s*(\d+),\s*"backend":\s*(\d+),\s*"model":\s*(\d+),\s*"data":\s*(\d+)',
        models,
    )
    assert vm, "APP_VERSION not found"
    bundle = {
        "frontend": int(vm.group(1)), "backend": int(vm.group(2)),
        "model": int(vm.group(3)), "data": int(vm.group(4)),
    }

    header = (
        "// 自动生成（scripts/embed-backend.mjs），勿手改；后端 / bootstrap 变更后重新 build。\n"
        "export interface BootstrapFile {\n"
        "  path: string\n"
        "  content: string\n"
        "  /** 不可变入口脚本：自动更新不覆盖，只提示用户重新写入一次。 */\n"
        "  launcher?: boolean\n"
        "  /** 可更新启动主体：写到 path + '.new'，由入口脚本下次启动时换入。 */\n"
        "  promote?: boolean\n"
        "}\n\n"
    )
    version_line = "export const BUNDLE_VERSION = " + json.dumps(bundle, separators=(",", ":")) + "\n\n"
    arr = json.dumps(files, indent=2, ensure_ascii=False, separators=(",", ": "))
    ts = header + version_line + "export const BOOTSTRAP_FILES: BootstrapFile[] = " + arr + "\n"

    ts_path = os.path.join(ROOT, "frontend", "src", "bootstrapFiles.ts")
    old_ts = open(ts_path, encoding="utf-8").read()
    if old_ts != ts:
        open(ts_path, "w", encoding="utf-8", newline="\n").write(ts)
        print(f"bootstrapFiles.ts updated ({len(files)} files, {len(ts)} chars)")
    else:
        print("bootstrapFiles.ts already current")

    ver_path = os.path.join(ROOT, "frontend", "public", "version.json")
    ver = json.dumps({"frontend": bundle["frontend"], "backend": bundle["backend"]}, separators=(",", ":"))
    if open(ver_path, encoding="utf-8").read() != ver:
        open(ver_path, "w", encoding="utf-8", newline="\n").write(ver)
        print(f"version.json updated: {ver}")
    else:
        print(f"version.json already current: {ver}")


if __name__ == "__main__":
    main()
