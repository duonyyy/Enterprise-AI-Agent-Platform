"""Copy the reviewed shared ELF-closure builder into the isolated PDF context."""

import shutil
from pathlib import Path


def main() -> None:
    target = Path(__file__).resolve().parent
    root = target.parents[1]
    shutil.copy2(root / "infra/parser-runtime/build_runtime.py", target / "build_runtime.py")


if __name__ == "__main__":
    main()
