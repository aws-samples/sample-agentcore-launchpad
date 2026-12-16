"""Test-only FastAPI fixture. No cloud clients, deployment or persistent test data."""

import os
import sys
from pathlib import Path

from botocore.exceptions import ClientError
from lab import Lab

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "backend"))


def run(index, folder):
    import uvicorn
    from fastapi.responses import JSONResponse
    from serve import configure, seed

    suffix = ("a", "b")[index - 1]
    lab = Lab(str(index) * 12, "us-west-2", "shop-" + suffix, suffix * 12, folder)
    lab.state = {
        "kb": suffix.upper() * 10,
        "connection": "conn-" + suffix,
        "gateway": lab.prefix + "-refund-0123456789",
        "engine": "engine_" + suffix,
    }
    lab.write_bindings()
    import json

    config = json.loads((folder / (lab.prefix + ".bindings.json")).read_bytes())
    configure(lab, config, folder / "test.db")
    from app.services import aws_clients, aws_context

    def block(*args, **kwargs):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "Offline only"}}, "Blocked")

    aws_clients.client = block
    aws_clients.get_session = block
    from app.core.db import SessionLocal
    from app.main import create_app

    aws_context.list_agent_contexts = lambda ws: [
        {
            "id": "ac-new-" + suffix,
            "name": "Student Context " + suffix.upper(),
            "status": "ACTIVE",
            "arn": None,
            "description": "Synthetic",
            "connection_count": 1,
        }
    ]
    app = create_app(resume_jobs=False)
    with SessionLocal() as db:
        assert str(folder) in str(db.get_bind().url)
    seed(lab)
    seed(lab)
    # Only the unrelated, AWS-backed catalogs use fixed empty results.
    samples = {
        "/api/registry/attachables": {"skills": [], "mcp_servers": [], "gateway_targets": []},
        "/api/knowledge-bases": {"items": []},
        "/api/identity/connections": {"connections": []},
        "/api/memory/resources": {"items": []},
    }

    @app.middleware("http")
    async def read_only(request, call_next):
        if request.method != "GET":
            return JSONResponse({"code": "local_read_only"}, status_code=405)
        path = request.url.path
        if path == "/api/local-fixture":
            return JSONResponse({"synthetic": suffix})
        if path in samples:
            return JSONResponse(samples[path])
        return await call_next(request)

    uvicorn.run(app, host="127.0.0.1", port=8030 + index, access_log=False)


if __name__ == "__main__":
    if os.getenv("REFUND_LOCAL_TEST") != "1":
        raise SystemExit("Use check_browser.py for this disposable fixture")

    def fence(name, args):
        if name == "socket.connect" and isinstance(args[1], tuple):
            if args[1][0] not in ("127.0.0.1", "::1", "localhost"):
                raise RuntimeError("Off-loopback connection blocked")

    sys.addaudithook(fence)
    run(int(sys.argv[1]), Path(sys.argv[2]))
