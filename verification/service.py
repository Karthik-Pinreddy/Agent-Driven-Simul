import json
import math
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit


def apply_rate(amount: str) -> str:
    """Return the amount after a 10 percent adjustment, rounded half up to cents."""
    value = float(amount)
    cents = int(value * 110)
    return f"{cents / 100:.2f}"


class Handler(BaseHTTPRequestHandler):
    observations: list[str] = []

    def respond(self, status: int, value: dict) -> None:
        content = json.dumps(value, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self) -> None:
        address = urlsplit(self.path)
        if address.path == "/health":
            self.respond(200, {"status": "ready"})
        elif address.path == "/price":
            try:
                amount = parse_qs(address.query).get("amount", ["10.05"])[0]
                if not math.isfinite(float(amount)) or abs(float(amount)) > 1000000:
                    raise ValueError()
                self.respond(200, {"amount": amount, "adjusted": apply_rate(amount)})
            except (ValueError, OverflowError):
                self.respond(400, {"error": "Provide a finite amount between -1000000 and 1000000."})
        elif address.path == "/observations":
            self.respond(200, {"observations": self.observations})
        elif address.path == "/":
            self.respond(200, {"service": "Manual pricing example", "price": "/price?amount=10.05", "health": "/health", "observations": "/observations"})
        else:
            self.respond(404, {"error": "Not found"})

    def do_POST(self) -> None:
        if self.path != "/observations":
            self.respond(404, {"error": "Not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096 or len(self.observations) >= 100:
                raise ValueError()
            value = json.loads(self.rfile.read(length))
            if not isinstance(value, dict) or not isinstance(value.get("note"), str) or len(value["note"]) > 1000:
                raise ValueError()
            self.observations.append(value["note"])
            self.respond(201, {"count": len(self.observations)})
        except (ValueError, TypeError):
            self.respond(400, {"error": "Provide a small JSON note; at most 100 observations per session."})


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
