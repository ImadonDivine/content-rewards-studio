#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

from huggingface_hub import HfApi

BASE_DIR = Path(__file__).resolve().parent


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Deploy Content Rewards Clipping Studio to a free Hugging Face Space (Docker SDK)."
    )
    parser.add_argument(
        "--space-name",
        default="content-rewards-studio",
        help="Target Hugging Face Space name (default: content-rewards-studio)",
    )
    parser.add_argument(
        "--private",
        action="store_true",
        default=False,
        help="Create the Space as private (default: public so mobile browsers can install the PWA without login cookies)",
    )
    args = parser.parse_args()

    token = os.environ.get("HF_TOKEN", "").strip()
    if not token:
        print("Error: HF_TOKEN environment variable is missing.", file=sys.stderr)
        print("Create a free Write token at https://huggingface.co/settings/tokens/new?tokenType=write", file=sys.stderr)
        return 1

    space_name = args.space_name.strip()
    api = HfApi(token=token)
    me = api.whoami()
    username = str(me.get("name") or "").strip()
    if not username:
        print("Error: Could not resolve Hugging Face username from HF_TOKEN.", file=sys.stderr)
        return 1

    repo_id = f"{username}/{space_name}"
    print(f"Creating or verifying Docker Space: {repo_id} (private={args.private})...")
    api.create_repo(
        repo_id=repo_id,
        repo_type="space",
        space_sdk="docker",
        private=args.private,
        exist_ok=True,
    )

    print("Uploading application files...")
    api.upload_folder(
        folder_path=str(BASE_DIR),
        repo_id=repo_id,
        repo_type="space",
        allow_patterns=[
            "README.md",
            "Dockerfile",
            ".dockerignore",
            "requirements.txt",
            "backend/**",
            "static/**",
        ],
        ignore_patterns=[
            "**/__pycache__/**",
            "**/*.pyc",
            "data/**",
        ],
        commit_message="Deploy Content Rewards Clipping Studio mobile PWA",
    )

    sub = re.sub(r"[^a-z0-9-]", "-", f"{username}-{space_name}".lower())
    sub = re.sub(r"-+", "-", sub).strip("-")
    print("")
    print(f"Space build/status page: https://huggingface.co/spaces/{repo_id}")
    print(f"Direct Phone PWA URL:    https://{sub}.hf.space")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
