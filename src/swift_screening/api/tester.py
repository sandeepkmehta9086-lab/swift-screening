"""In-browser API tester at ``GET /``: runs the Postman collections (requests, payloads, test
scripts, environments) from the browser, like the Postman app or newman.

Serves the page, its runner engine and a read-only catalog of the Postman files in
``postman_dir`` (``*.postman_collection.json``, ``*.postman_environment.json`` and the
workspace-format ``environments/*.yaml``). Files are looked up by catalog id only (no paths from
the client). None of these routes are part of the API contract (not in the OpenAPI schema).

The catalog exposes environment values, which in this repository are the demo API keys. Disable
the tester in production with ``SWIFT_SCREENING_API_TESTER=false``.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import yaml
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, Response

HERE = Path(__file__).parent
TESTER_HTML = HERE / "tester.html"
TESTER_ENGINE = HERE / "tester_engine.js"
MAX_FILE_BYTES = 5 * 1024 * 1024


def _read_json(path: Path) -> Any:
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError("file too large")
    return json.loads(path.read_text(encoding="utf-8"))


def _env_values(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for v in raw or []:
        if isinstance(v, dict) and isinstance(v.get("key"), str):
            out.append(
                {
                    "key": v["key"],
                    "value": "" if v.get("value") is None else str(v.get("value")),
                    "type": str(v.get("type") or "default"),
                    "enabled": v.get("enabled", True) is not False,
                }
            )
    return out


def _catalog(postman_dir: Path | None) -> dict[str, Any]:
    collections: dict[str, dict[str, Any]] = {}
    environments: list[dict[str, Any]] = []
    errors: list[str] = []
    if postman_dir is None or not postman_dir.is_dir():
        return {"collections": [], "environments": [], "errors": [], "available": False}

    for path in sorted(postman_dir.glob("*.postman_collection.json")):
        try:
            data = _read_json(path)
            info = data.get("info") or {}
            collections[path.name] = {
                "id": path.name,
                "name": str(info.get("name") or path.stem),
                "file": path.name,
                "path": path,
            }
        except (OSError, ValueError) as exc:
            errors.append(f"{path.name}: {exc}")

    seen: set[str] = set()
    env_files: list[tuple[Path, str]] = [
        (p, "json") for p in sorted(postman_dir.glob("*.postman_environment.json"))
    ]
    env_dir = postman_dir / "environments"
    if env_dir.is_dir():
        env_files += [(p, "yaml") for p in sorted(env_dir.glob("*.y*ml"))]
    for path, kind in env_files:
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                raise ValueError("file too large")
            text = path.read_text(encoding="utf-8")
            data = json.loads(text) if kind == "json" else yaml.safe_load(text)
            if not isinstance(data, dict):
                raise ValueError("not an environment")
            values = _env_values(data.get("values"))
            name = str(data.get("name") or path.stem)
            # The workspace YAML usually mirrors the exported JSON: list identical ones once.
            digest = hashlib.sha256(
                json.dumps([name, [(v["key"], v["value"]) for v in values]]).encode()
            ).hexdigest()
            if digest in seen:
                continue
            seen.add(digest)
            rel = path.relative_to(postman_dir).as_posix()
            environments.append({"id": rel, "name": name, "file": rel, "values": values})
        except (OSError, ValueError, yaml.YAMLError) as exc:
            errors.append(f"{path.name}: {exc}")

    return {
        # By display name, so "(Phase 1)" comes before "(Phase 2)".
        "collections": sorted(collections.values(), key=lambda c: (c["name"].lower(), c["id"])),
        "environments": environments,
        "errors": errors,
        "available": True,
    }


def register_tester(app: FastAPI, postman_dir: Path | None) -> None:
    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def tester_page() -> HTMLResponse:
        return HTMLResponse(TESTER_HTML.read_text(encoding="utf-8"))

    @app.get("/tester/engine.js", include_in_schema=False)
    async def tester_engine() -> Response:
        return Response(
            TESTER_ENGINE.read_text(encoding="utf-8"), media_type="application/javascript"
        )

    @app.get("/tester/catalog", include_in_schema=False)
    async def tester_catalog() -> JSONResponse:
        cat = _catalog(postman_dir)
        for c in cat["collections"]:
            c.pop("path", None)
        return JSONResponse(cat)

    @app.get("/tester/collections/{collection_id}", include_in_schema=False)
    async def tester_collection(collection_id: str) -> JSONResponse:
        match = next(
            (c for c in _catalog(postman_dir)["collections"] if c["id"] == collection_id), None
        )
        if match is None:
            raise HTTPException(404, "not found")
        try:
            return JSONResponse(_read_json(match["path"]))
        except (OSError, ValueError) as exc:
            raise HTTPException(500, f"cannot read collection: {exc}") from exc
