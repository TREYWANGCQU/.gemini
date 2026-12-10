# skills/reaticle-mail/scripts/send_mailgun_attachment.py
"""Send Mailgun emails with local file attachments via RFC 7578 multipart/form-data."""

import argparse
import base64
import json
import mimetypes
import os
import sys
import urllib.error
import urllib.request
import uuid

DEFAULT_CONFIG_PATH = r"C:\Users\Reaticle\.gemini\config\mcp_config.json"
REGIONS = {
    "us": "https://api.mailgun.net/v3/{domain}/messages",
    "eu": "https://api.eu.mailgun.net/v3/{domain}/messages",
}


def load_auth_header(config_path: str) -> str:
    """Resolve Mailgun Basic Auth header from env or mcp_config.json without printing secrets."""
    env_key = os.environ.get("MAILGUN_API_KEY", "").strip()
    if env_key:
        token = base64.b64encode(f"api:{env_key}".encode("utf-8")).decode("ascii")
        return f"Basic {token}"

    with open(config_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    servers = cfg.get("mcpServers", cfg)
    mg = servers.get("mailgun")
    if not isinstance(mg, dict):
        raise RuntimeError("mailgun server entry not found in mcp_config.json")

    headers = mg.get("headers") or {}
    for k, v in headers.items():
        if k.lower() == "authorization" and isinstance(v, str) and v.strip():
            return v.strip()

    env = mg.get("env") or {}
    for key_name in ("MAILGUN_API_KEY", "API_KEY", "MAILGUN_KEY"):
        val = env.get(key_name)
        if isinstance(val, str) and val.strip():
            token = base64.b64encode(f"api:{val.strip()}".encode("utf-8")).decode("ascii")
            return f"Basic {token}"

    raise RuntimeError("No Authorization header or MAILGUN_API_KEY found")


def read_text_arg(inline_val: str | None, file_path: str | None, label: str) -> str | None:
    """Read UTF-8 body content from file or inline argument."""
    if file_path:
        if not os.path.isfile(file_path):
            raise FileNotFoundError(f"{label} file not found: {file_path}")
        with open(file_path, "r", encoding="utf-8") as f:
            return f.read()
    return inline_val


def build_multipart_body(
    fields: list[tuple[str, str]],
    file_paths: list[str],
) -> tuple[bytes, str]:
    """Construct RFC 7578 multipart/form-data payload with UTF-8 filenames."""
    boundary = f"----AntigravityBoundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []

    for name, value in fields:
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        chunks.append(value.encode("utf-8"))
        chunks.append(b"\r\n")

    for path in file_paths:
        if not os.path.isfile(path):
            raise FileNotFoundError(f"Attachment not found: {path}")
        filename = os.path.basename(path)
        ctype, _ = mimetypes.guess_type(filename)
        if not ctype:
            ctype = "application/octet-stream"
        with open(path, "rb") as f:
            data = f.read()

        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(
            f'Content-Disposition: form-data; name="attachment"; filename="{filename}"\r\n'.encode("utf-8")
        )
        chunks.append(f"Content-Type: {ctype}\r\n\r\n".encode("ascii"))
        chunks.append(data)
        chunks.append(b"\r\n")

    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    body = b"".join(chunks)
    content_type = f"multipart/form-data; boundary={boundary}"
    return body, content_type


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Send an email with local attachments via Mailgun multipart/form-data API."
    )
    parser.add_argument("--domain", default="reaticle.com", help="Mailgun sending domain")
    parser.add_argument("--region", choices=("us", "eu"), default="us", help="Mailgun API region")
    parser.add_argument("--from", dest="from_addr", default="y.wang@reaticle.com", help="Sender address")
    parser.add_argument("--to", action="append", required=True, help="Recipient email (repeatable)")
    parser.add_argument("--cc", action="append", default=[], help="CC email (repeatable)")
    parser.add_argument("--bcc", action="append", default=[], help="BCC email (repeatable)")
    parser.add_argument("--subject", required=True, help="Email subject")
    parser.add_argument("--text", default=None, help="Plain text body")
    parser.add_argument("--text-file", default=None, help="UTF-8 file containing plain text body")
    parser.add_argument("--html", default=None, help="HTML body")
    parser.add_argument("--html-file", default=None, help="UTF-8 file containing HTML body")
    parser.add_argument("--attach", action="append", required=True, help="Attachment path (repeatable)")
    parser.add_argument("--header", action="append", default=[], help="Custom header Name=Value")
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH, help="Path to mcp_config.json")
    parser.add_argument("--dry-run", action="store_true", help="Validate payload without sending")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    text_body = read_text_arg(args.text, args.text_file, "text")
    html_body = read_text_arg(args.html, args.html_file, "html")
    if text_body is None and html_body is None:
        print("ERROR: Provide --text/--text-file or --html/--html-file", file=sys.stderr)
        return 2

    fields: list[tuple[str, str]] = [("from", args.from_addr)]
    for addr in args.to:
        fields.append(("to", addr))
    for addr in args.cc:
        fields.append(("cc", addr))
    for addr in args.bcc:
        fields.append(("bcc", addr))
    fields.append(("subject", args.subject))
    if text_body is not None:
        fields.append(("text", text_body))
    if html_body is not None:
        fields.append(("html", html_body))

    for hdr in args.header:
        if "=" not in hdr:
            print(f"ERROR: Invalid --header format (expected Name=Value): {hdr}", file=sys.stderr)
            return 2
        name, value = hdr.split("=", 1)
        fields.append((f"h:{name.strip()}", value.strip()))

    body, content_type = build_multipart_body(fields, args.attach)
    api_url = REGIONS[args.region].format(domain=args.domain)
    attachment_info = [
        {"name": os.path.basename(p), "bytes": os.path.getsize(p)} for p in args.attach
    ]

    if args.dry_run:
        print(
            json.dumps(
                {
                    "status": "dry_run_ok",
                    "endpoint": api_url,
                    "from": args.from_addr,
                    "to": args.to,
                    "cc": args.cc,
                    "bcc": args.bcc,
                    "subject": args.subject,
                    "attachments": attachment_info,
                    "multipart_total_bytes": len(body),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    auth_header = load_auth_header(args.config)
    req = urllib.request.Request(
        api_url,
        data=body,
        method="POST",
        headers={
            "Authorization": auth_header,
            "Content-Type": content_type,
            "Content-Length": str(len(body)),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            resp_body = resp.read().decode("utf-8", errors="replace")
            print(f"HTTP {resp.status}: {resp_body}")
            return 0
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        print(f"HTTP {e.code} ERROR: {err_body}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
