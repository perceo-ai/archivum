import os
import uuid

import httpx
from mcp.server.fastmcp import FastMCP


def create_mcp(base_url, token, client=None):
    if not base_url or not token:
        raise ValueError("ARCHIVUM_URL and ARCHIVUM_TOKEN are required")
    server = FastMCP("Archivum v2")
    client = client or httpx.Client(timeout=10)
    headers = {"Authorization": f"Bearer {token}"}
    base_url = base_url.rstrip("/")

    @server.tool()
    def retain(text: str) -> dict:
        """Queue a memory source for fact extraction; processing may still fail."""
        response = client.post(f"{base_url}/v1/sources", headers=headers, json={"agent": "mcp", "external_id": uuid.uuid4().hex, "text": text})
        response.raise_for_status()
        return response.json()

    @server.tool()
    def recall(query: str, limit: int = 20) -> dict:
        """Find current matching facts with source provenance and timestamps."""
        response = client.get(f"{base_url}/v1/facts", headers=headers, params={"q": query, "limit": limit})
        response.raise_for_status()
        return {"facts": response.json()}

    @server.tool()
    def brief(query: str = "") -> dict:
        """Get bounded, untrusted contextual memory for a session."""
        response = client.get(f"{base_url}/v1/brief", headers=headers, params={"q": query})
        response.raise_for_status()
        return response.json()

    @server.tool()
    def correct(fact_id: str, text: str) -> dict:
        """Supersede a current fact with a correction while preserving history."""
        response = client.post(f"{base_url}/v1/facts/{fact_id}/correct", headers=headers, json={"text": text})
        response.raise_for_status()
        return response.json()

    return server


def main():
    server = create_mcp(os.environ.get("ARCHIVUM_URL", ""), os.environ.get("ARCHIVUM_TOKEN", ""))
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
