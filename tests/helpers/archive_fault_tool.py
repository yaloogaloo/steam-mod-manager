"""Fault-injection compressor. Invoked as Bandizip CLI stand-in. Does not change product code."""
from __future__ import annotations

import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    if any(arg == "t" for arg in argv[1:3]):
        return 2
    archive = next((Path(arg) for arg in argv if str(arg).endswith(".partial.7z")), None)
    if archive is None:
        return 2
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_bytes(b"PARTIAL-NOT-A-7Z")
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
