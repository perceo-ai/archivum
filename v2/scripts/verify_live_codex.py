import json
import os
import socket
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import uvicorn

from archivum_v2.api import create_app, process_pending
from archivum_v2.extraction import Extractor
from archivum_v2.hooks import Spool, capture_all, send_pending
from archivum_v2.memory import Memory


with tempfile.TemporaryDirectory(prefix="archivum-live-") as directory:
    root = Path(directory)
    home = root / "codex-home"
    home.mkdir()
    (home / "auth.json").symlink_to(Path.home() / ".codex/auth.json")
    schema = {"type": "object", "properties": {"facts": {"type": "array", "items": {"type": "object", "properties": {"text": {"type": "string"}, "topic": {"type": ["string", "null"]}, "occurred_at": {"type": ["string", "null"]}, "supersedes": {"type": ["string", "null"]}}, "required": ["text", "topic", "occurred_at", "supersedes"], "additionalProperties": False}}}, "required": ["facts"], "additionalProperties": False}
    (root / "schema.json").write_text(json.dumps(schema))

    class Bridge(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            prompt = "\n\n".join(message["content"] for message in request["messages"])
            output = root / "model-output.json"
            output.unlink(missing_ok=True)
            command = ["codex", "exec", "--ignore-user-config", "--skip-git-repo-check", "--ephemeral", "--sandbox", "read-only", "-c", "features.hooks=false", "--output-schema", str(root / "schema.json"), "--output-last-message", str(output), "-"]
            result = subprocess.run(command, input=prompt, text=True, capture_output=True, cwd=root, env={**os.environ, "CODEX_HOME": str(home)}, timeout=55)
            if result.returncode or not output.exists():
                print("model call failed:", result.stderr[-3000:], flush=True)
                self.send_error(502)
                return
            for line in result.stderr.splitlines():
                if line.startswith("model:"):
                    print(line, flush=True)
            content = json.loads(output.read_text())
            print("model facts:", json.dumps(content), flush=True)
            body = json.dumps({"choices": [{"message": {"content": json.dumps(content)}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    bridge = ThreadingHTTPServer(("127.0.0.1", 0), Bridge)
    threading.Thread(target=bridge.serve_forever, daemon=True).start()
    memory = Memory(root / "brain.sqlite")
    token = memory.issue_client("synthetic agents", "agent")["token"]
    extractor = Extractor(f"http://127.0.0.1:{bridge.server_port}/v1", "unused-local-bridge", "codex-cli")
    app = create_app(memory, extractor, worker=False)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(10)
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True).start()
    while not server.started:
        time.sleep(0.01)
    url = f"http://127.0.0.1:{listener.getsockname()[1]}"
    spool = Spool(root / "spool.sqlite")
    records = [
        ("claude", [
            {"type": "user", "timestamp": "2025-02-01T10:00:00Z", "message": {"role": "user", "content": "I'm planning my week. I moved to Seattle on January 15, 2025, and I currently live in Seattle. I work on Archivum, my personal memory project."}},
            {"type": "assistant", "timestamp": "2025-02-01T10:01:00Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "I'll keep that context in mind. What should we focus on for Archivum?"}]}},
            {"type": "user", "timestamp": "2025-02-01T10:02:00Z", "message": {"role": "user", "content": "Let's focus on making the capture pipeline private and reliable."}},
        ]),
        ("codex", [
            {"type": "response_item", "timestamp": "2026-02-01T10:00:00Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Update my context before we work: I moved away from Seattle to Portland on January 15, 2026. Portland is where I live now. Archivum is still my personal memory project."}]}},
            {"type": "response_item", "timestamp": "2026-02-01T10:01:00Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Understood. I'll use Portland as your current location. What should I check?"}]}},
            {"type": "response_item", "timestamp": "2026-02-01T10:02:00Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Check that Archivum can remember project context across sessions."}]}},
            {"type": "response_item", "timestamp": "2026-02-01T10:03:00Z", "payload": {"type": "function_call_output", "output": "synthetic tool output excluded from capture"}},
        ]),
    ]
    for agent, messages in records:
        transcript = root / f"{agent}.jsonl"
        transcript.write_text("".join(json.dumps(message) + "\n" for message in messages))
        capture_all(spool, agent, f"{agent}-synthetic", transcript)
        send_pending(spool, url, token)
        process_pending(memory, extractor)
        print(agent, "source status:", [(source["agent"], source["status"], source["error"]) for source in memory.sources()], flush=True)
        print("current:", json.dumps(memory.recall()), flush=True)
        assert all(source["status"] == "done" for source in memory.sources())
    history = memory.history()
    print("history:", json.dumps(history), flush=True)
    assert any("seattle" in fact["text"].lower() for fact in history)
    assert any("portland" in fact["text"].lower() and fact["supersedes"] for fact in history)
    residences = [fact for fact in memory.recall() if fact["topic"] == "owner:residence"]
    assert len(residences) == 1 and "portland" in residences[0]["text"].lower()
    assert any(fact["id"] == residences[0]["supersedes"] and "seattle" in fact["text"].lower() for fact in history)
    print("LIVE VERIFICATION PASSED", flush=True)
    server.should_exit = True
    bridge.shutdown()
