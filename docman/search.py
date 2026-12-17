"""Meilisearch client (typo tolerant, fast, runs locally). Plain httpx, no SDK."""
import time
from typing import Iterable, Optional

import httpx

from .env import env

INDEX = "docs"
PRE, POST = "[[[", "]]]"  # escaped later, so document text can never inject HTML


def _client() -> httpx.Client:
    headers = {"Authorization": "Bearer " + env.meili_key} if env.meili_key else {}
    return httpx.Client(base_url=env.meili_url, headers=headers, timeout=30)


def ensure_index() -> None:
    with _client() as c:
        for _ in range(30):
            try:
                if c.get("/health").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(1)
        c.post("/indexes", json={"uid": INDEX, "primaryKey": "id"})
        c.patch(
            "/indexes/%s/settings" % INDEX,
            json={
                "searchableAttributes": ["name", "path", "content"],
                "filterableAttributes": ["kind", "ext"],
                "sortableAttributes": ["mtime"],
                "displayedAttributes": ["*"],
            },
        )


def upsert(docs: Iterable[dict]) -> None:
    docs = list(docs)
    if docs:
        with _client() as c:
            c.post("/indexes/%s/documents" % INDEX, json=docs).raise_for_status()


def delete(ids: Iterable[int]) -> None:
    ids = list(ids)
    if ids:
        with _client() as c:
            c.post("/indexes/%s/documents/delete-batch" % INDEX, json=ids).raise_for_status()


def content_of(node_id: int) -> str:
    with _client() as c:
        r = c.get("/indexes/%s/documents/%d" % (INDEX, node_id), params={"fields": "content"})
        return r.json().get("content", "") if r.status_code == 200 else ""


def query(q: str, kind: Optional[str] = None, offset: int = 0, limit: int = 30) -> dict:
    body = {
        "q": q,
        "offset": offset,
        "limit": limit,
        "attributesToHighlight": ["name", "content"],
        "attributesToCrop": ["content"],
        "cropLength": 40,
        "highlightPreTag": PRE,
        "highlightPostTag": POST,
        "attributesToRetrieve": ["id", "name", "path", "folder", "ext", "kind", "size", "mtime"],
    }
    if kind:
        body["filter"] = ['kind = "%s"' % kind.replace('"', "")]
    with _client() as c:
        r = c.post("/indexes/%s/search" % INDEX, json=body)
        r.raise_for_status()
        return r.json()


def stats() -> dict:
    with _client() as c:
        r = c.get("/indexes/%s/stats" % INDEX)
        r.raise_for_status()
        return r.json()
