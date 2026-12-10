"""CFQuant 目录/发布 HTTP handler: 参数校验与状态码映射 (不起 server)。"""
from __future__ import annotations

import pytest

from unihive.core.config_lint import LintIssue, LintRejected
from unihive.core.entity_edit import (
    DangerousConfirmationRequired,
    ToolNameConflict,
)
from unihive.storage.config_store import RevisionConflict
from unihive.utils import console_api as ca


class _FakeRequest:
    def __init__(self, body=None, path_params=None):
        self._body = body
        self.path_params = path_params or {}

    async def json(self):
        if self._body is None:
            raise ValueError("no JSON body")
        return self._body


class _FakeStore:
    def __init__(self, bundle=None, revision=7):
        self.bundle = bundle or {"upstreams": [], "tools": [], "sections": {}}
        self.revision = revision

    async def read_bundle(self):
        return self.bundle, self.revision


class _FakeServer:
    def __init__(self):
        self.exc: Exception | None = None
        self.calls: list[dict] = []
        self._published_tools = {"cfquant_health"}
        self.config = {
            "upstreams": {
                "cfquant": {
                    "enabled": True,
                    "account_id": "A",
                    "account_type": "STOCK",
                    "bridge_id": "B",
                }
            }
        }

    async def publish_cfquant_tools(
        self, ids, *, confirm_dangerous=False, expected_revision=None
    ):
        self.calls.append(
            {
                "ids": list(ids),
                "confirm_dangerous": confirm_dangerous,
                "revision": expected_revision,
            }
        )
        if self.exc is not None:
            raise self.exc
        return {
            "changed": True,
            "revision": 8,
            "published": ["cfquant_health"],
            "configured": ["cfquant_health"],
            "skipped": [],
            "upstream_enabled": True,
            "dangerous_blocked": False,
        }


class _FakeClient:
    """最小上游客户端: 只实现目录/发布用到的能力探测。"""

    def __init__(self, caps):
        self._caps = caps
        self.is_available = True

    async def capabilities(self):
        return self._caps


def _patch(monkeypatch, *, db_mode=True, store=None, server=None, client=None):
    monkeypatch.setattr(ca, "_db_mode", db_mode)
    monkeypatch.setattr(ca, "_config_store", store)
    monkeypatch.setattr(ca, "_gateway_server", server)
    # 上游注册表是模块级全局, 不隔离会让其他用例的假客户端漏进来。
    monkeypatch.setattr(
        ca, "_upstream_registry", {"cfquant": client} if client else {}
    )


@pytest.mark.asyncio
async def test_catalog_in_yaml_mode_is_read_only(monkeypatch):
    _patch(monkeypatch, db_mode=False)
    resp = await ca.config_cfquant_catalog_api(_FakeRequest())
    assert resp.status_code == 200
    body = resp.body
    import json

    payload = json.loads(body)
    assert payload["source"] == "yaml"
    assert payload["entries"]
    assert all(entry["configured"] is False for entry in payload["entries"])
    assert all(entry["published"] is False for entry in payload["entries"])
    # yaml 模式拿不到 Key 权限, 不臆断不可发布
    assert all(entry["publishable"] is True for entry in payload["entries"])


@pytest.mark.asyncio
async def test_catalog_reports_configured_and_published(monkeypatch):
    bundle = {
        "sections": {},
        "upstreams": [
            {"name": "cfquant", "type": "cfquant", "enabled": True, "config": {}}
        ],
        "tools": [
            {
                "name": "cfquant_health",
                "routing": "cfquant_health",
                "description": "x",
                "cache_ttl_key": None,
                "requires_env": None,
                "publish_mode": "default",
                "mapping": {"cfquant": "health"},
                "spec": {"name": "cfquant_health"},
                "source_file": "cfquant_catalog",
                "origin": "user",
            }
        ],
    }
    store = _FakeStore(bundle, revision=9)
    server = _FakeServer()
    _patch(monkeypatch, store=store, server=server)

    import json

    resp = await ca.config_cfquant_catalog_api(_FakeRequest())
    payload = json.loads(resp.body)
    by_id = {entry["id"]: entry for entry in payload["entries"]}
    assert payload["source"] == "db"
    assert payload["revision"] == 9
    assert by_id["health"]["configured"] is True
    assert by_id["health"]["published"] is True
    assert by_id["account"]["configured"] is False
    assert payload["upstream"]["account_bound"] is True


@pytest.mark.asyncio
async def test_catalog_marks_entries_blocked_by_key_scope(monkeypatch):
    """受限 Key 只有 query 权限: trade/admin 行标不可发布, query 行可发布。"""
    import json

    bundle = {
        "sections": {},
        "upstreams": [
            {"name": "cfquant", "type": "cfquant", "enabled": True, "config": {}}
        ],
        "tools": [],
    }
    client = _FakeClient({"scoped_access": True, "permissions": ["query"]})
    _patch(
        monkeypatch,
        store=_FakeStore(bundle, revision=9),
        server=_FakeServer(),
        client=client,
    )

    resp = await ca.config_cfquant_catalog_api(_FakeRequest())
    payload = json.loads(resp.body)
    by_id = {entry["id"]: entry for entry in payload["entries"]}

    assert payload["upstream"]["scoped_access"] is True
    assert payload["upstream"]["permissions"] == ["query"]
    assert payload["upstream"]["account_type"] == "STOCK"

    assert by_id["health"]["publishable"] is True
    assert by_id["health"]["blocked_reason"] is None
    assert by_id["order"]["publishable"] is False
    assert by_id["order"]["blocked_reason"] == "trade_scope"
    assert by_id["version"]["blocked_reason"] == "admin_scope"
    # query 白名单内, 但需要 CREDIT 绑定
    assert by_id["credit_query"]["blocked_reason"] == "account_type_mismatch"
    assert by_id["credit_query"]["account_type"] == "CREDIT"


@pytest.mark.asyncio
async def test_publish_success(monkeypatch):
    server = _FakeServer()
    _patch(monkeypatch, store=_FakeStore(), server=server)
    resp = await ca.config_cfquant_publish_api(
        _FakeRequest({"ids": ["health"], "confirm_dangerous": True, "revision": 7})
    )
    assert resp.status_code == 200
    assert server.calls == [
        {"ids": ["health"], "confirm_dangerous": True, "revision": 7}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        {},
        {"ids": []},
        {"ids": "health"},
        {"ids": ["health"], "revision": "7"},
    ],
)
async def test_publish_rejects_bad_body(monkeypatch, body):
    _patch(monkeypatch, store=_FakeStore(), server=_FakeServer())
    resp = await ca.config_cfquant_publish_api(_FakeRequest(body))
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_publish_yaml_mode_503(monkeypatch):
    _patch(monkeypatch, db_mode=False)
    resp = await ca.config_cfquant_publish_api(_FakeRequest({"ids": ["health"]}))
    assert resp.status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "status", "code"),
    [
        (
            DangerousConfirmationRequired(["cfquant_order"]),
            400,
            "dangerous_confirmation_required",
        ),
        (ToolNameConflict(["cfquant_health"]), 409, "tool_name_conflict"),
        (RevisionConflict(1, 2), 409, "revision_conflict"),
        (
            LintRejected([LintIssue("error", "M001", "dangling mapping")]),
            422,
            "lint_rejected",
        ),
        (ValueError("unknown cfquant catalog id: 'x'"), 400, None),
    ],
)
async def test_publish_error_mapping(monkeypatch, exc, status, code):
    import json

    server = _FakeServer()
    server.exc = exc
    _patch(monkeypatch, store=_FakeStore(), server=server)
    resp = await ca.config_cfquant_publish_api(_FakeRequest({"ids": ["health"]}))
    assert resp.status_code == status
    payload = json.loads(resp.body)
    if code is not None:
        assert payload["error"] == code
