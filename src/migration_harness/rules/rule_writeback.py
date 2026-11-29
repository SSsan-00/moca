from __future__ import annotations

import os
import re
import shutil
import stat
from codecs import BOM_UTF8
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..text_merge import merge_bytes


def merge_markdown(base: bytes, draft: bytes, current: bytes, *, directory: Path) -> bytes | None:
    if draft == base or draft == current:
        return current
    if current == base:
        return draft
    plain = [data.removeprefix(BOM_UTF8) for data in (base, draft, current)]
    endings = set(re.findall(rb"\r\n|\r|\n", plain[2]))
    if len(endings) <= 1:
        newline = next(iter(endings), b"\n")
        texts = [data.replace(b"\r\n", b"\n").replace(b"\r", b"\n") for data in plain]
        merged = merge_bytes(*texts, directory=directory)
        if merged is not None:
            merged = merged.replace(b"\n", newline)
    else:
        merged = merge_bytes(*plain, directory=directory)
    if merged is not None and current.startswith(BOM_UTF8):
        return BOM_UTF8 + merged
    return merged


@dataclass(frozen=True)
class FileUpdate:
    path: Path
    before: bytes | None
    after: bytes

    def verify(self, expected: bytes | None) -> None:
        if self.path.is_symlink() or self.path.resolve() != self.path:
            raise ValueError(f"反映先のパスが変わりました: {self.path}")
        if expected is None:
            matches = not self.path.exists()
        elif self.path.is_file():
            with self.path.open("rb") as stream:
                matches = stream.read(len(expected) + 1) == expected
        else:
            matches = False
        if not matches:
            raise ValueError(f"反映先のファイルが更新されています。もう一度差分を確認してください: {self.path}")

    def replace(self, expected: bytes | None, content: bytes | None) -> None:
        self.verify(expected)
        if content is None:
            self.path.unlink()
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=self.path.parent, delete=False) as stream:
            temporary = Path(stream.name)
        try:
            temporary.write_bytes(content)
            if expected is not None:
                if os.name == "nt" and not self.path.stat().st_mode & stat.S_IWRITE:
                    raise PermissionError(f"反映先は読み取り専用です: {self.path}")
                shutil.copymode(self.path, temporary)
            self.verify(expected)
            if expected is None:
                if os.name == "nt":
                    temporary.rename(self.path)
                else:
                    os.link(temporary, self.path)
            else:
                temporary.replace(self.path)
        finally:
            temporary.unlink(missing_ok=True)


def commit_files(draft: Path, updates: list[FileUpdate]) -> None:
    for update in updates:
        if not update.path.is_relative_to(draft.resolve()):
            raise ValueError("同期先は下書き内のファイルに限ります。")
        update.verify(update.before)
    written = []
    try:
        for update in updates:
            if update.before == update.after:
                update.verify(update.before)
                continue
            update.replace(update.before, update.after)
            written.append(update)
    except BaseException as exc:
        failed = []
        for update in reversed(written):
            try:
                update.replace(update.after, update.before)
            except (OSError, RuntimeError, ValueError):
                failed.append(str(update.path))
        if failed:
            raise RuntimeError("反映に失敗し、次のファイルを復元できませんでした。下書きと反映先を確認してください。\n"
                               + "\n".join(failed)) from exc
        raise
