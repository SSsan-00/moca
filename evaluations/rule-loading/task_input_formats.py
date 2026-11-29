"""Compare complete UTF-8 input representations without running PHP or Junie."""
import json
from pathlib import Path
import runpy


LIMIT = 24_000
HERE = Path(__file__).resolve().parent


def json_bytes(value, *, compact=True):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":") if compact else None).encode()


def framed(files):
    chunks = []
    for path, text in files.items():
        body = text.encode()
        chunks.extend((json_bytes([path, len(body)]), b"\n", body))
    return b"".join(chunks)


def unframe(payload):
    result = {}
    while payload:
        header, _, payload = payload.partition(b"\n")
        path, size = json.loads(header)
        if path in result or type(size) is not int or not 0 <= size <= len(payload):
            raise ValueError("invalid frame")
        result[path] = payload[:size].decode()
        payload = payload[size:]
    return result


def cases():
    source, _ = runpy.run_path(str(HERE.parent / "business-php" / "create_fixture.py"))["generate_php"]()
    capsule = ".migration-context.md"
    boundary = ".migration-boundary.md"
    instruction = ".migration-instruction.md"
    findings = ".migration-findings.md"
    yield "short", {capsule: '<?php\r\n$status = "承認😀";\r\nreturn $status;'}
    lines = source.splitlines(keepends=True)
    yield "multi-capsule segment", {capsule: "".join(lines[60:160]), boundary: "".join(lines[55:60] + lines[160:165])}
    yield "repair+operator", {
        ".migration-materials/source-0001.md": "".join(lines[:60]),
        findings: 'CHECK rule "E042": bind \\name\r\n',
        instruction: "保持: SQL :id、順序、末尾例外。\n",
    }
    yield "Razor+JS", {
        capsule: '@if (enabled) {\r\n <text>invoke("x\\\\y");</text>\r\n}',
        boundary: '\ufeff// ' + chr(96) * 3 + '\n["other",4]\nfake\n',
        instruction: "引用のみ: [END]",
    }
    yield "near limit, quotation heavy", {capsule: 'a"\\\n' * 5_900}
    yield "exactly at compact limit", {capsule: "a" * (LIMIT - len(json_bytes({capsule: ""})))}
    yield "one byte over compact limit", {capsule: "a" * (LIMIT + 1 - len(json_bytes({capsule: ""})))}
    yield "business-php, 2000 lines", {".migration-materials/source-0001.md": source}


def contract(original, restored):
    return list(original.items()) == list(restored.items())


def main():
    print("case | raw UTF-8 | main JSON | compact JSON | framed")
    for name, files in cases():
        legacy, compact, candidate = json_bytes(files, compact=False), json_bytes(files), framed(files)
        for restored in (json.loads(legacy), json.loads(compact), unframe(candidate)):
            assert contract(files, restored), name
        first = next(iter(files))
        for mutation in (files[first][:-1], files[first] + "\n", files[first].replace("\r", "") + " "):
            assert not contract(files, {**files, first: mutation}), name
        if len(files) > 1:
            second = list(files)[1]
            assert not contract(files, {**files, first: files[second], second: files[first]}), name
            assert not contract(files, {**files, first: files[first] + files[second]}), name
        sizes = [sum(len(value.encode()) for value in files.values()), len(legacy), len(compact), len(candidate)]
        print(name, *sizes, sep=" | ")


if __name__ == "__main__":
    main()
