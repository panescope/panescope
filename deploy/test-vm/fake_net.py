"""Two stand-ins inside the hub's guest (two.sh; test harness only, stdlib only), on its loopback.

    fake_net.py ntfy PORT LOG     an ntfy server that takes every push: one JSON line per request in LOG,
                                  {"up": the guest's uptime in seconds, "line", "headers", "body"}
    fake_net.py alarms PORT       an alarms source with one critical alarm: the two routes of Netdata's API
                                  that the product reads for alarms, and nothing else (404)
"""
import http.server
import json
import sys
import time


class Ntfy(http.server.BaseHTTPRequestHandler):
    log_path = ""

    def do_POST(self):
        up = time.clock_gettime(time.CLOCK_BOOTTIME)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8", "replace")
        with open(self.log_path, "a") as f:
            f.write(json.dumps({"up": up, "line": self.requestline, "headers": dict(self.headers.items()), "body": body}) + "\n")
        answer(self, 200, {"id": "x"})

    do_GET = do_PUT = do_POST


class Alarms(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        now = int(time.time())
        if path == "/api/v1/alarms":
            answer(self, 200, {"status": True, "now": now, "latest_alarm_log_unique_id": 1, "alarms": {
                "test.x": {"id": 1, "name": "test_alarm", "chart": "test.x", "status": "CRITICAL",
                           "value_string": "1", "info": "made up", "last_status_change": now}}})
        elif path == "/api/v1/alarm_log":
            answer(self, 200, [])
        else:
            answer(self, 404, {})


def answer(h, status, doc):
    raw = json.dumps(doc).encode()
    h.send_response(status)
    h.send_header("Content-Type", "application/json")
    h.send_header("Content-Length", str(len(raw)))
    h.end_headers()
    h.wfile.write(raw)


if __name__ == "__main__":
    what, port = sys.argv[1], int(sys.argv[2])
    if what == "ntfy":
        Ntfy.log_path = sys.argv[3]
        open(Ntfy.log_path, "a").close()
    http.server.ThreadingHTTPServer(("127.0.0.1", port), {"ntfy": Ntfy, "alarms": Alarms}[what]).serve_forever()
