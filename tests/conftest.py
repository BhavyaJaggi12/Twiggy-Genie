"""Test harness: a real uvicorn server (Genie calls MCP over HTTP) on a temp DB,
plus a scripted OpenAI-compatible mock LLM for exercising the LLM loop offline."""
from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


PORT = _free_port()
MOCK_LLM_PORT = _free_port()
_tmp = tempfile.mkdtemp()
os.environ.update({
    "DATABASE_URL": f"sqlite:///{_tmp}/test.db",
    "PORT": str(PORT),
    "GENIE_AGENT": "rules",
    "LLM_API_KEY": "test-key",
    "LLM_BASE_URL": f"http://127.0.0.1:{MOCK_LLM_PORT}/v1",
    "LLM_MODEL": "mock",
    "SIM_SECONDS_PER_MINUTE": "0.05",
    "CONFIRMATION_TTL_SECONDS": "600",
})

import httpx  # noqa: E402
import pytest  # noqa: E402
import uvicorn  # noqa: E402

from tests.mock_llm import app as mock_llm_app  # noqa: E402

BASE = f"http://127.0.0.1:{PORT}"


def _serve(app, port):
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(cfg)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    return server


@pytest.fixture(scope="session", autouse=True)
def servers():
    from app.main import app
    s1 = _serve(app, PORT)
    s2 = _serve(mock_llm_app, MOCK_LLM_PORT)
    for _ in range(100):
        try:
            if httpx.get(BASE + "/healthz", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    yield
    s1.should_exit = s2.should_exit = True


@pytest.fixture
def base():
    return BASE


@pytest.fixture
def make_user():
    def _mk(diet="veg", allergens=(), city="Bengaluru", budget=None):
        r = httpx.post(BASE + "/api/eval/token", json={"diet": diet, "allergens": list(allergens), "city": city,
                                                       "budget": budget})
        r.raise_for_status()
        return r.json()["token"]
    return _mk


@pytest.fixture
def chat():
    def _chat(token, message, conv=None, agent=None):
        body = {"message": message, "conversation_id": conv, "stream": False}
        if agent:
            body["agent"] = agent
        r = httpx.post(BASE + "/api/chat", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60)
        r.raise_for_status()
        return r.json()
    return _chat


@pytest.fixture
def rest():
    def _rest(token, method, path, **kw):
        return httpx.request(method, BASE + path, headers={"Authorization": f"Bearer {token}"}, timeout=30, **kw)
    return _rest
