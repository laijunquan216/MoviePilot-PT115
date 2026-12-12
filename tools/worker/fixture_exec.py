"""Debian amd64 独立 Codex CLI 协议验收。随机回环端口、固定脚本、无真实上游。"""
import ctypes
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess as sp
import tempfile
from threading import Thread
import channel


def restrict(port):
    # Landlock ABI 4+，只允许连接替身端口。失败则不启动 CLI。
    libc = ctypes.CDLL(None, use_errno=True)
    mask = 2
    rules = (ctypes.c_uint64 * 2)(0, mask)
    allow = (ctypes.c_uint64 * 2)(mask, port)
    fd = libc.syscall(444, ctypes.byref(rules), ctypes.sizeof(rules), 0)
    if (fd < 0 or libc.syscall(445, fd, 2, ctypes.byref(allow), 0) != 0
            or libc.prctl(38, 1, 0, 0, 0) != 0 or libc.syscall(446, fd, 0) != 0):
        raise OSError("无法建立替身出站限制")
    os.close(fd)


class Server(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/responses" or self.headers.get("Authorization") != "Bearer local-protocol-fixture":
            return self.send_error(403)
        body = self.rfile.read(int(self.headers['Content-Length']))
        if self.server.mode == "resume":
            self.server.history = b"checkpoint-fixture-779" in body
        self.server.calls += 1
        if self.server.mode == "auth":
            self.send_error(401)
            return
        if self.server.mode == "limited":
            self.send_response(429)
            self.send_header("Retry-After", "305")
            self.end_headers()
            self.wfile.write(b'{"error":{"message":"rate limit","code":"rate_limit_exceeded"}}')
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def event(kind, **parts):
            payload = json.dumps(dict(type=kind, **parts))
            self.wfile.write(f"event: {kind}\ndata: {payload}\n\n".encode())
            self.wfile.flush()

        rid = "resp_fixture" + str(self.server.calls)
        event("response.created", response={"id": rid, "status": "in_progress"})
        if self.server.mode == "overload":
            event("response.failed", response={"id": rid, "status": "failed",
                  "error": {"code": "server_is_overloaded", "message": "503 overloaded Retry-After: 364"}})
            return
        if self.server.mode == "cut":
            return
        if self.server.calls == 1:
            item = dict(type="function_call", id="fc_fixture", call_id="call_fixture",
                        name="exec_command", arguments=json.dumps({"cmd": "cat seed.txt > copy.txt; cat copy.txt"}))
        else:
            item = dict(type="message", id="msg_fixture", role="assistant", status="completed",
                        content=[{"type": "output_text", "text": "PT115_DONE"}])
        event("response.output_item.added", output_index=0, item=item)
        event("response.output_item.done", output_index=0, item=item)
        event("response.completed", response={"id": rid, "status": "completed", "output": [item],
               "usage": {"input_tokens": 15, "output_tokens": 5, "total_tokens": 20}})


def main():
    os.umask(0o077)
    with tempfile.TemporaryDirectory() as tmp, HTTPServer(("127.0.0.1", 0), Server) as srv:
        root = Path(tmp)
        port = srv.server_port
        restrict(port)
        Thread(target=srv.serve_forever, daemon=True).start()
        for mode in ("ok", "auth", "limited", "overload", "cut"):
            srv.mode, srv.calls = mode, 0
            home = root / mode
            work = home / "repo"
            work.mkdir(parents=True)
            (home / ".codex").mkdir()
            (work / "seed.txt").write_text("fixture-ok")
            result = home / "result"
            args, env = channel.fixture(home, port, result)
            sp.run(["git", "init", "-q"], cwd=work, env=env, check=True)
            if mode == "ok":
                args.remove("--ephemeral")
            proc = sp.run(args, input="Local fixture only. Copy seed.txt to copy.txt. checkpoint-fixture-779",
                          cwd=work, env=env, timeout=35, text=True, capture_output=True)
            audit = {}
            try:
                channel.outcome(proc.stdout.splitlines(), proc.stderr, result, proc.returncode, audit)
                status = "ok"
            except channel.Halt as e:
                status = e.reason
            copied = (work / "copy.txt").is_file() and (work / "copy.txt").read_text() == "fixture-ok"
            print(mode, srv.calls, status, copied, audit.get("exit"), flush=True)

            assert (status == {"ok":"ok","auth":"auth","limited":"limited","overload":"overload","cut":"stream"}[mode]
                    and srv.calls == (2 if mode == "ok" else 1) and copied == (mode == "ok"))
            if mode == "ok":
                srv.mode = "resume"
                resumed = home / "resumed"
                args[args.index(str(result))] = str(resumed)
                args[-1:] = ["resume", audit["thread"], "-"]
                proc = sp.run(args, input="Continue from the previous test.", cwd=work, env=env,
                              timeout=35, text=True, capture_output=True)
                again = {}
                assert channel.outcome(proc.stdout.splitlines(), proc.stderr, resumed, proc.returncode, again) == 0
                assert again["thread"] == audit["thread"] and srv.calls == 3 and srv.history
                print("resume history verified", flush=True)
        srv.shutdown()


if __name__ == "__main__":
    main()
