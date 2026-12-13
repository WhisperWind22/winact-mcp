#!/usr/bin/env python3
from __future__ import annotations

import sys

from release_checks import main

if __name__ == "__main__":
    raise SystemExit(main(["check-compatibility-manifest", *sys.argv[1:]]))
