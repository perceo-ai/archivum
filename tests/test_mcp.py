import asyncio
import json

from fastapi.testclient import TestClient

from archivum_v2.api import create_app, process_pending
from archivum_v2.mcp_server import create_mcp
from archivum_v2.memory import Memory


def test_four_tools_use_the_authenticated_memory_api(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    extractor = lambda text, candidates: [{"text": "The owner likes coffee"}]
    token = memory.issue_client("test owner", "owner")["token"]
    app = create_app(memory, extractor, worker=False)
    with TestClient(app) as client:
        server = create_mcp("http://testserver", token, client)

        async def exercise():
            async def call(name, arguments):
                return json.loads((await server.call_tool(name, arguments))[0].text)

            assert {tool.name for tool in await server.list_tools()} == {"retain", "recall", "brief", "correct"}
            captured = await call("retain", {"text": "I like coffee"})
            assert captured["status"] == "pending"
            process_pending(memory, extractor)
            result = await call("recall", {"query": "coffee"})
            assert result["facts"][0]["text"] == "The owner likes coffee"
            assert "coffee" in (await call("brief", {}))["text"]
            fact_id = result["facts"][0]["id"]
            await call("correct", {"fact_id": fact_id, "text": "The owner likes tea"})
            assert memory.recall("tea")

        asyncio.run(exercise())
