"""Compare the committed bootstrapFiles.ts with the regenerated one.

Parses both as JSON (after stripping the TS wrapper) and reports exactly which
embedded files changed. Any change outside the intended set means the Python
regenerator does not faithfully mirror embed-backend.mjs and must be fixed.
"""

import json
import os
import subprocess

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TS_PATH = os.path.join(ROOT, "frontend", "src", "bootstrapFiles.ts")


def parse(ts_text):
    marker = "export const BOOTSTRAP_FILES: BootstrapFile[] = "
    i = ts_text.index(marker) + len(marker)
    arr_text = ts_text[i:].strip().rstrip(";").rstrip()
    return json.loads(arr_text)


def version(ts_text):
    import re
    m = re.search(r"export const BUNDLE_VERSION = (\{[^}]+\})", ts_text)
    return json.loads(m.group(1))


def main():
    old_text = subprocess.check_output(
        ["git", "show", "HEAD:frontend/src/bootstrapFiles.ts"], cwd=ROOT, text=True
    )
    new_text = open(TS_PATH, encoding="utf-8").read()

    old_files = parse(old_text)
    new_files = parse(new_text)
    print("BUNDLE_VERSION:", version(old_text), "->", version(new_text))

    old_map = {f["path"]: f for f in old_files}
    new_map = {f["path"]: f for f in new_files}
    print("file count:", len(old_files), "->", len(new_files))
    print("added:", sorted(set(new_map) - set(old_map)))
    print("removed:", sorted(set(old_map) - set(new_map)))

    changed = []
    for path in sorted(set(old_map) & set(new_map)):
        a, b = old_map[path], new_map[path]
        if a != b:
            changed.append(path)
            for key in ("content", "launcher", "promote"):
                if a.get(key) != b.get(key):
                    print(f"  changed {path}: {key} ({len(str(a.get(key, '')))} -> {len(str(b.get(key, '')))})")
    print("changed files:", changed)

    # On a fresh run the comparison baseline (HEAD) may already contain the
    # previous icon commit. Accept that as the new normal.
    added = set(new_map) - set(old_map)
    assert added <= {"app-icon.b64", "unpack-runtime.ps1", "backend/fetch.py", "backend/preflight.py", "backend/sentence_merge.py", "backend/model_state.py", "backend/netenv.py", "backend/zh_table.py", "backend/codebook_md.py"}, f"unexpected added files: {added}"
    assert set(old_map) - set(new_map) == set(), "unexpected removed files"
    allowed_changed = {
        "README.md", "backend/models.py", "backend/main.py", "run-windows.bat", "run.sh",
        "remove-shortcuts-windows.bat", "backend/transcriber.py", "backend/llm.py",
        "backend/kb_embed.py", "backend/preload.py", "backend/mineru.py",
        "backend/fetch.py", "backend/model_state.py", "backend/storage.py",
        "backend/sentence_merge.py", "backend/zh_table.py",
        "backend/diarize.py", "backend/llm_pool.py", "backend/healthcheck.py",
    }
    assert set(changed) <= allowed_changed, f"unexpected changes: {set(changed) - allowed_changed}"
    print("PASS: regeneration differs only in the intended files")


if __name__ == "__main__":
    main()
