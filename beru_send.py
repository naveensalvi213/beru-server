#!/usr/bin/env python3
"""
beru_send.py — Push any file, video, link, or note straight into Beru from T3 Code.

Examples:
  python beru_send.py "C:\\path\\to\\video.mp4" --to all
  python beru_send.py "C:\\path\\to\\invoice.pdf" --to neo
  python beru_send.py --text "Client meeting at 7 PM" --to krish
"""
import argparse
import os
import sys
from pathlib import Path
import requests

BERU_URL = os.environ.get("BERU_URL", "https://beru-server.onrender.com").rstrip("/")


def main() -> int:
    parser = argparse.ArgumentParser(description="Send a file or note to Beru.")
    parser.add_argument("file", nargs="?", help="Path to file to upload")
    parser.add_argument("--text", "-t", help="Text note or link to send")
    parser.add_argument("--to", default="all", choices=["all", "neo", "krish", "beru"], help="Recipient route")
    parser.add_argument("--folder", default="", help="Optional folder/subfolder path (e.g. \"Editing Videos/Rick's Clips\")")
    parser.add_argument("--sender", default="Beru", help="Sender label (default: Beru)")
    args = parser.parse_args()

    if not args.file and not args.text:
        parser.error("Provide a file path or --text.")

    data = {"sender": args.sender, "target": args.to}
    if args.folder:
        data["folder"] = args.folder
    if args.text:
        data["text"] = args.text

    files = None
    fh = None
    try:
        if args.file:
            p = Path(args.file)
            if not p.is_file():
                print(f"ERROR: file not found: {p}", file=sys.stderr)
                return 1
            fh = p.open("rb")
            files = {"file": (p.name, fh)}

        endpoint = {
            "neo": f"{BERU_URL}/api/neo/send",
            "krish": f"{BERU_URL}/api/krish/send",
        }.get(args.to, f"{BERU_URL}/api/send")
        resp = requests.post(endpoint, data=data, files=files, timeout=300)
        resp.raise_for_status()
        out = resp.json()
        drop = out["drop"]
        print(f"SENT: {drop['name']} ({drop['size']} bytes) -> id={drop['id']}")
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        if fh:
            fh.close()


if __name__ == "__main__":
    raise SystemExit(main())
