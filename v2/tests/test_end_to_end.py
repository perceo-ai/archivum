import asyncio
import json
import os
import socket
import sys
import threading
import time

import httpx
import pytest
import uvicorn
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from archivum_v2.api import create_app, process_pending
from archivum_v2.hooks import Spool, capture_all, send_pending
from archivum_v2.memory import Memory


@pytest.fixture
def running_server(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    extractor = lambda text, candidates: [{"text": "The owner enjoys synthetic coffee"}]
    token = memory.issue_client("test owner", "owner")["token"]
    app = create_app(memory, extractor, worker=False)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(10)
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.started
    yield f"http://127.0.0.1:{port}", memory, extractor, token
    server.should_exit = True
    thread.join(timeout=10)
    listener.close()
    assert not thread.is_alive()


def test_transcript_to_http_memory_to_next_session(running_server, tmp_path):
    url, memory, extractor, token = running_server
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "I enjoy synthetic coffee"}}) + "\n")
    spool = Spool(tmp_path / "spool.sqlite")
    capture_all(spool, "claude", "session", transcript)
    with pytest.raises(httpx.HTTPError):
        send_pending(spool, "http://127.0.0.1:1", token)
    assert len(spool.pending()) == 1
    send_pending(spool, url, token)
    assert spool.pending() == []
    process_pending(memory, extractor)
    capture_all(spool, "claude", "session", transcript)
    assert spool.pending() == []
    response = httpx.get(f"{url}/v1/brief", headers={"Authorization": f"Bearer {token}"}, timeout=5)
    assert "synthetic coffee" in response.json()["text"]


def test_stdio_mcp_round_trip(running_server):
    url, memory, extractor, token = running_server
    source = memory.capture("test", "synthetic", "I enjoy synthetic coffee")
    process_pending(memory, extractor)

    async def exercise():
        env = {**os.environ, "ARCHIVUM_URL": url, "ARCHIVUM_TOKEN": token}
        params = StdioServerParameters(command=sys.executable, args=["-m", "archivum_v2.mcp_server"], env=env)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                assert {tool.name for tool in (await session.list_tools()).tools} == {"retain", "recall", "brief", "correct"}
                result = await session.call_tool("recall", {"query": "coffee"})
                assert not result.isError
                assert source in result.content[0].text

    asyncio.run(exercise())
