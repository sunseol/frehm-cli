#!/usr/bin/env python3
"""Runnable helper script to generate the self-contained Korean Frehm demo project and MP4."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from frehm.demo import create_korean_demo


def main() -> int:
    ap = argparse.ArgumentParser(description="Generate Frehm Korean demo video and re-editable project")
    ap.add_argument("--output-dir", type=Path, default=Path("./frehm_demo_out"))
    ap.add_argument("--fast", action="store_true")
    args = ap.parse_args()
    res = create_korean_demo(args.output_dir, fast=args.fast)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
