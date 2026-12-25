#!/usr/bin/env python3
"""
beru_send.py — Push ANY file, video, link, note, rich UI, chat thread, table, checklist, code,
or instant phone notification straight into Beru from any T3 Code thread.

Examples:
  # Files / videos / APKs
  python beru_send.py "C:\\path\\to\\video.mp4" --to neo

  # Plain note
  python beru_send.py --text "Client meeting at 7 PM" --to neo

  # Chat UI bubbles (JSON array of {role, author, text, time})
  python beru_send.py --format chat --title "Salon Lead @rahul651" --messages-json "[{\"role\":\"them\",\"author\":\"Rahul\",\"text\":\"Interested!\"},{\"role\":\"me\",\"author\":\"Neo\",\"text\":\"Sending demo\"}]" --to neo

  # Custom free-form HTML/CSS UI
  python beru_send.py --format html --title "Campaign Summary" --html-file card.html --to neo

  # Composable rich blocks JSON file
  python beru_send.py --format blocks --json-file payload.json --to neo

  # Instant notification ping only (no card saved)
  python beru_send.py --notify-only --title "Build Complete" --text "APK v4.0 is ready" --priority high --to neo
"""
import argparse
import json
import os
import sys
from pathlib import Path
import requests

BERU_URL = os.environ.get("BERU_URL", "https://beru-server.onrender.com").rstrip("/")


def main() -> int:
    parser = argparse.ArgumentParser(description="Send files, rich adaptive drops, or instant notifications to Beru.")
    parser.add_argument("file", nargs="?", help="Path to file to upload")
    parser.add_argument("--text", "-t", help="Text note, code, markdown, or notification body")
    parser.add_argument("--to", default="neo", choices=["all", "neo", "krish", "beru"], help="Recipient route (default: neo)")
    parser.add_argument("--folder", default="", help="Optional folder/subfolder path")
    parser.add_argument("--sender", default="Beru", help="Sender label (default: Beru)")
    parser.add_argument("--title", default="", help="Card / notification title")
    parser.add_argument("--subtitle", default="", help="Short subtitle shown under title")
    parser.add_argument("--format", default="", choices=["", "auto", "note", "chat", "blocks", "html", "markdown", "checklist", "table", "code", "json"], help="Adaptive UI format")
    parser.add_argument("--language", default="", help="Code language label for --format code")
    parser.add_argument("--html-file", default="", help="Path to HTML file for --format html")
    parser.add_argument("--json-file", default="", help="Path to JSON payload for /api/share (blocks, messages, table, etc.)")
    parser.add_argument("--messages-json", default="", help="Inline JSON array for --format chat")
    parser.add_argument("--copy-text", default="", help="Override text copied by the main Copy button")
    parser.add_argument("--tags", default="", help="Comma-separated tags (e.g. lead,urgent)")
    parser.add_argument("--priority", default="normal", choices=["normal", "high"], help="Notification priority")
    parser.add_argument("--no-notify", action="store_true", help="Suppress push notification")
    parser.add_argument("--notify-only", action="store_true", help="Send an instant push notification without saving a drop")
    parser.add_argument("--drop-id", default="", help="Optional drop ID to open when tapping --notify-only")
    args = parser.parse_args()

    # Mode 1: Instant notification ping only
    if args.notify_only:
        body = (args.text or "").strip()
        if not body:
            parser.error("--notify-only requires --text.")
        payload = {
            "target": args.to,
            "sender": args.sender,
            "title": args.title or f"Beru · {args.sender}",
            "body": body,
            "priority": args.priority,
            "drop_id": args.drop_id,
        }
        try:
            r = requests.post(f"{BERU_URL}/api/notify", json=payload, timeout=30)
            r.raise_for_status()
            out = r.json()
            print(f"NOTIFIED: target={args.to} sse={out.get('sse_clients', 0)} ws={out.get('ws_clients', 0)}")
            return 0
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

    # Mode 2: Rich adaptive share (/api/share)
    is_rich = bool(args.format or args.json_file or args.html_file or args.messages_json or args.subtitle or args.tags or args.copy_text)
    if is_rich and not args.file:
        payload: dict = {}
        if args.json_file:
            jp = Path(args.json_file)
            if not jp.is_file():
                print(f"ERROR: json file not found: {jp}", file=sys.stderr)
                return 1
            payload = json.loads(jp.read_text(encoding="utf-8"))
        if args.html_file:
            hp = Path(args.html_file)
            if not hp.is_file():
                print(f"ERROR: html file not found: {hp}", file=sys.stderr)
                return 1
            payload["html"] = hp.read_text(encoding="utf-8")
            payload.setdefault("format", "html")
        if args.messages_json:
            payload["messages"] = json.loads(args.messages_json)
            payload.setdefault("format", "chat")
        if args.format:
            payload["format"] = args.format
        if args.text:
            payload.setdefault("text", args.text)
        if args.title:
            payload["title"] = args.title
        if args.subtitle:
            payload["subtitle"] = args.subtitle
        if args.folder:
            payload["folder"] = args.folder
        if args.language:
            payload["language"] = args.language
        if args.copy_text:
            payload["copy_text"] = args.copy_text
        if args.tags:
            payload["tags"] = [t.strip() for t in args.tags.split(",") if t.strip()]
        payload["sender"] = args.sender
        payload["target"] = args.to
        payload["priority"] = args.priority
        payload["notify"] = not args.no_notify

        endpoint = {
            "neo": f"{BERU_URL}/api/neo/share",
            "krish": f"{BERU_URL}/api/krish/share",
        }.get(args.to, f"{BERU_URL}/api/share")
        try:
            r = requests.post(endpoint, json=payload, timeout=60)
            r.raise_for_status()
            drop = r.json()["drop"]
            print(f"SHARED [{drop.get('format', 'rich').upper()}]: {drop['name']} -> id={drop['id']}")
            return 0
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

    # Mode 3: File upload or plain note (classic /api/send)
    if not args.file and not args.text:
        parser.error("Provide a file path, --text, --json-file, --html-file, or --notify-only.")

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
