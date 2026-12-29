"""Activation-Console 外部停用接口单元测试（Python FastAPI Worker 版逻辑）。

无外部依赖：用标准库 sqlite3 模拟 Cloudflare D1，直接调用 worker.py 中的异步端点函数。
运行（在 python-fastapi 目录下，借用其 venv 里的 fastapi/pydantic）：

    uv run python ..\\tests\\test_deactivate.py
"""
import asyncio
import importlib.util
import json
import sqlite3
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

from starlette.datastructures import Headers

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "python-fastapi" / "src" / "worker.py"
MIGRATION = ROOT / "python-fastapi" / "migrations" / "0001_init.sql"
AUTH_KEY = "XK-8e8790934c4492731c60fc45fea81914d84288e6998d256a"
ADMIN_PW = "wswwsw1234"


def load_worker():
    """加载 worker.py；用空壳替换 workerd 专属的 workers.asgi，避免本地 import 失败。"""
    if "workers" not in sys.modules:
        mod = types.ModuleType("workers")
        asgi = types.ModuleType("workers.asgi")
        asgi.entrypoint = lambda app: app  # 本地测试只调用端点函数，不需要真正 entrypoint
        mod.asgi = asgi
        sys.modules["workers"] = mod
        sys.modules["workers.asgi"] = asgi
    spec = importlib.util.spec_from_file_location("activation_worker", SRC)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


worker = load_worker()


class Row:
    def __init__(self, d):
        self._d = d

    def __getattr__(self, k):
        try:
            return self._d[k]
        except KeyError as e:
            raise AttributeError(k) from e


class Meta:
    def __init__(self, last_row_id, changes):
        self.last_row_id = last_row_id
        self.changes = changes


class Result:
    def __init__(self, results=None, meta=None):
        self.results = results or []
        self.meta = meta or Meta(0, 0)


class FakeD1:
    """sqlite3 版 D1 桩：prepare(...).bind(...).first()/all()/run() 全异步。"""

    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(MIGRATION.read_text(encoding="utf-8"))
        self.conn.commit()

    def prepare(self, sql):
        return Stmt(self, sql)


class Stmt:
    def __init__(self, db, sql, args=()):
        self.db, self.sql, self.args = db, sql, args

    def bind(self, *args):
        return Stmt(self.db, self.sql, args)

    async def first(self):
        cur = self.db.conn.execute(self.sql, self.args)
        row = cur.fetchone()
        return Row(dict(row)) if row else None

    async def all(self):
        cur = self.db.conn.execute(self.sql, self.args)
        return Result([Row(dict(r)) for r in cur.fetchall()])

    async def run(self):
        cur = self.db.conn.execute(self.sql, self.args)
        self.db.conn.commit()
        return Result(meta=Meta(cur.lastrowid, cur.rowcount))


class FakeKV:
    def __init__(self):
        self.d = {}

    async def get(self, k):
        return self.d.get(k)

    async def put(self, k, v, opts=None):
        self.d[k] = v

    async def delete(self, k):
        self.d.pop(k, None)


class Env:
    def __init__(self):
        self.DB = FakeD1()
        self.SESSIONS = FakeKV()


class FakeRequest:
    def __init__(self, env, headers=None, json_body=None, raw_body=None):
        self.env = env
        self.headers = Headers(headers or {})
        self._json = json_body
        self._raw = raw_body
        self.scope = {"env": env}

    async def json(self):
        if self._raw is not None:
            return json.loads(self._raw)  # 非法 JSON 会抛异常，与真实 Request 一致
        if self._json is None:
            raise ValueError("no body")
        return self._json


def run(coro):
    return asyncio.run(coro)


class DeactivateBase(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.token = run(worker.login(worker.LoginIn(password=ADMIN_PW),
                                      FakeRequest(self.env, json_body={"password": ADMIN_PW})))["data"]["token"]

    def admin_req(self, body=None, raw=None):
        return FakeRequest(self.env, headers={"x-token": self.token}, json_body=body, raw_body=raw)

    def add_project(self, code, name="测试卡片", is_activate=True, group_id=1):
        r = run(worker.project_add(worker.ProjectAdd(project_code=code, name=name, group_id=group_id,
                                                     description="unit test", is_activate=is_activate),
                                   self.admin_req()))
        return r["data"]["id"]

    def deactivate(self, body=None, raw=None, key=AUTH_KEY, token=None):
        headers = {}
        if key:
            headers["x-auth-key"] = key
        if token:
            headers["x-token"] = token
        return run(worker.project_deactivate(FakeRequest(self.env, headers=headers, json_body=body, raw_body=raw)))

    def check(self, code, key=AUTH_KEY):
        return run(worker.project_check(code, FakeRequest(self.env, headers={"x-auth-key": key}), x_auth_key=key))


class TestDeactivate(DeactivateBase):
    def test_auth_required_401(self):
        self.add_project("ut-auth", is_activate=True)
        for kwargs in ({"key": None}, {"key": "XK-wrong"}, {"key": None, "token": "S-bad"}):
            with self.assertRaises(worker.HTTPException) as cm:
                self.deactivate(body={"project_code": "ut-auth"}, **kwargs)
            self.assertEqual(cm.exception.status_code, 401)

    def test_success_by_auth_key_and_check_false(self):
        pid = self.add_project("ut-ok", name="临时卡片", is_activate=True)
        before = self.check("ut-ok")
        self.assertTrue(before["data"]["is_activate"])

        r = self.deactivate(body={"project_code": "ut-ok"})
        self.assertEqual(r["code"], 0)
        d = r["data"]
        self.assertEqual(d["id"], pid)
        self.assertEqual(d["project_code"], "ut-ok")
        self.assertFalse(d["is_activate"])
        self.assertEqual(d["status"], "stopped")
        self.assertFalse(d["already_inactive"])
        self.assertEqual(d["auth_via"], "X-Auth-Key")
        self.assertEqual(d["message"], "deactivated")

        after = self.check("ut-ok")
        self.assertFalse(after["data"]["is_activate"])
        row = self.env.DB.conn.execute("SELECT is_activate,status FROM projects WHERE id=?", (pid,)).fetchone()
        self.assertEqual((row["is_activate"], row["status"]), (0, "stopped"))
        log = self.env.DB.conn.execute("SELECT operator,action,detail FROM op_logs ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(log["operator"], "external")
        self.assertEqual(log["action"], "外部停用")
        self.assertIn("ut-ok", log["detail"])
        self.assertIn("via X-Auth-Key", log["detail"])

    def test_idempotent_second_call(self):
        self.add_project("ut-idem", is_activate=True)
        self.deactivate(body={"project_code": "ut-idem"})
        r2 = self.deactivate(body={"project_code": "ut-idem"})
        self.assertEqual(r2["code"], 0)
        self.assertTrue(r2["data"]["already_inactive"])
        self.assertEqual(r2["data"]["message"], "already inactive")
        self.assertFalse(r2["data"]["is_activate"])
        self.assertEqual(r2["data"]["status"], "stopped")

    def test_by_admin_token(self):
        self.add_project("ut-token", is_activate=True)
        r = self.deactivate(body={"project_code": "ut-token"}, key=None, token=self.token)
        self.assertFalse(r["data"]["is_activate"])
        self.assertEqual(r["data"]["auth_via"], "X-Token")
        self.assertFalse(self.check("ut-token")["data"]["is_activate"])

    def test_by_id_compat(self):
        pid = self.add_project("ut-id", is_activate=True)
        r = self.deactivate(body={"id": pid})
        self.assertEqual(r["data"]["project_code"], "ut-id")
        self.assertFalse(r["data"]["is_activate"])
        # 字符串数字 id 也兼容
        pid2 = self.add_project("ut-id2", is_activate=True)
        r2 = self.deactivate(body={"id": str(pid2)})
        self.assertEqual(r2["data"]["project_code"], "ut-id2")

    def test_bad_requests_400(self):
        self.add_project("ut-bad", is_activate=True)
        cases = [
            dict(body={}),                       # 缺 project_code 与 id
            dict(body={"project_code": ""}),     # 空串
            dict(body={"project_code": "   "}),  # 空白
            dict(body={"project_code": "has space"}),
            dict(body={"project_code": "bad/slash"}),
            dict(body={"project_code": "a" * 65}),
            dict(body={"project_code": 123}),
            dict(body={"id": "abc"}),
            dict(body={"id": True}),
            dict(body={"id": 0}),
            dict(raw="{not json"),
            dict(raw="[1,2]"),
        ]
        for kw in cases:
            with self.assertRaises(worker.HTTPException, msg=str(kw)) as cm:
                self.deactivate(**kw)
            self.assertEqual(cm.exception.status_code, 400, msg=str(kw))

    def test_not_found_404(self):
        with self.assertRaises(worker.HTTPException) as cm:
            self.deactivate(body={"project_code": "ut-not-exist"})
        self.assertEqual(cm.exception.status_code, 404)
        with self.assertRaises(worker.HTTPException) as cm2:
            self.deactivate(body={"id": 999999})
        self.assertEqual(cm2.exception.status_code, 404)

    def test_deleted_card_404_and_other_cards_untouched(self):
        pid = self.add_project("ut-del", is_activate=True)
        self.add_project("ut-keep", is_activate=True)
        run(worker.project_delete(pid, self.admin_req()))
        with self.assertRaises(worker.HTTPException) as cm:
            self.deactivate(body={"project_code": "ut-del"})
        self.assertEqual(cm.exception.status_code, 404)
        # 停用 ut-keep 不影响其它已有卡片
        self.deactivate(body={"project_code": "ut-keep"})
        rows = {r["project_code"]: r["is_activate"] for r in
                self.env.DB.conn.execute("SELECT project_code,is_activate FROM projects").fetchall()}
        self.assertEqual(rows["svc-backup"], 1)
        self.assertEqual(rows["svc-monitor"], 1)
        self.assertEqual(rows["ut-keep"], 0)

    def test_already_inactive_from_start(self):
        self.add_project("ut-off", is_activate=False)
        r = self.deactivate(body={"project_code": "ut-off"})
        self.assertTrue(r["data"]["already_inactive"])
        self.assertFalse(r["data"]["is_activate"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
