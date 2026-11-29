from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory


def merge_bytes(base: bytes, draft: bytes, current: bytes, *, directory: Path | None = None) -> bytes | None:
    if current == base or current == draft:
        return draft
    if base == draft:
        return current
    with TemporaryDirectory(dir=directory) as temporary:
        paths = [Path(temporary) / name for name in ("current", "base", "draft")]
        for path, data in zip(paths, (current, base, draft), strict=True):
            path.write_bytes(data)
        result = run(["git", "merge-file", "-p", *(str(path) for path in paths)], capture_output=True)
    if result.returncode == 0:
        return result.stdout
    if 0 < result.returncode <= 127 and result.stdout:
        return None
    raise ValueError("変更を合流できませんでした。Git と対象ファイルを確認してください。")
