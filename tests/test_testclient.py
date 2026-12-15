from httpx2 import Client
from starlette.testclient import TestClient


def test_starlette_testclient_uses_httpx2():
    assert TestClient.__bases__ == (Client,)
