"""Copy the NUL-separated relative paths on stdin from one root to another."""

import shutil
import sys
from pathlib import Path

source, target = Path(sys.argv[1]), Path(sys.argv[2])
for name in sys.stdin.read().split("\0"):
    path = source / name
    # A file deleted but not yet committed is still listed by git.
    if name and (path.is_symlink() or path.is_file()):
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target / name, follow_symlinks=False)
