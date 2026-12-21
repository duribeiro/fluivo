"""Private HTTP relay from an existing webhook router to the campaign command."""

import argparse
import json
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import BoundedSemaphore


MAX_BODY = 1_500_000


def serve(args):
    slots = BoundedSemaphore(8)

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(10)
            super().setup()

        def log_message(self, *_args):
            pass

        def reply(self, status, payload):
            body = json.dumps(payload, separators=(",", ":")).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path != "/messenger/campaign" or self.client_address[0] != args.allowed_ip:
                self.reply(403, {"error": "forbidden"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= MAX_BODY:
                    self.reply(413, {"error": "invalid_body_size"})
                    return
                raw = self.rfile.read(length)
                request = json.loads(raw)
                if not isinstance(request, dict) or request.get("phase") not in {"select", "private", "public", "postback"}:
                    self.reply(400, {"error": "invalid_request"})
                    return
            except (ValueError, OSError):
                self.reply(400, {"error": "invalid_request"})
                return
            if not slots.acquire(timeout=10):
                self.reply(503, {"error": "relay_busy"})
                return
            try:
                action = "select" if request["phase"] == "select" else "dispatch"
                completed = subprocess.run(
                    ["/usr/bin/docker", "exec", "-i", args.container, "python", "manage.py",
                     "facebook_campaign", action, "--workspace", args.workspace,
                     "--channel", args.channel],
                    input=raw, capture_output=True, timeout=55, check=False,
                )
                if completed.returncode:
                    self.reply(200, {"error": "dispatch_rejected"})
                    return
                response = json.loads(completed.stdout)
                if not isinstance(response, dict):
                    raise ValueError("Unexpected command output")
            except (OSError, subprocess.TimeoutExpired, ValueError):
                self.reply(200, {"error": "delivery_unconfirmed"})
                return
            finally:
                slots.release()
            self.reply(200, response)

    # Bound concurrent provider work while independent events can proceed.
    with ThreadingHTTPServer((args.listen, args.port), Handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--listen", required=True)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--allowed-ip", required=True)
    parser.add_argument("--container", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--channel", required=True)
    serve(parser.parse_args())
