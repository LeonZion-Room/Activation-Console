// Activation-Console 外部停用接口测试（JS Worker 回滚版 src/index.js）
// 零外部依赖：Node >=22 自带 node:sqlite，模拟 D1 / KV，直接调用 Worker 的 fetch 入口。
// 运行：node tests/test_deactivate_js.mjs
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { DatabaseSync } from "node:sqlite";

const ROOT = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
const src = fs.readFileSync(path.join(ROOT, "src", "index.js"), "utf8");
const migration = fs.readFileSync(path.join(ROOT, "migrations", "0001_init.sql"), "utf8");
const mod = await import("data:text/javascript;base64," + Buffer.from(src, "utf8").toString("base64"));
const worker = mod.default;

const AUTH_KEY = "XK-8e8790934c4492731c60fc45fea81914d84288e6998d256a";
const ADMIN_PW = "wswwsw1234";

class Stmt {
  constructor(db, sql, args = []) { this.db = db; this.sql = sql; this.args = args; }
  bind(...args) { return new Stmt(this.db, this.sql, args); }
  async first() { const r = this.db.prepare(this.sql).get(...this.args); return r ? { ...r } : null; }
  async all() { return { results: this.db.prepare(this.sql).all(...this.args).map((r) => ({ ...r })) }; }
  async run() {
    const r = this.db.prepare(this.sql).run(...this.args);
    return { meta: { last_row_id: Number(r.lastInsertRowid), changes: Number(r.changes) } };
  }
}
class FakeDB {
  constructor() { this.db = new DatabaseSync(":memory:"); this.db.exec(migration); }
  prepare(sql) { return new Stmt(this.db, sql); }
}
function makeEnv() {
  const sessions = new Map();
  const DB = new FakeDB();
  // 根目录 migrations 的种子 auth_key 是首部署旧值；线上 D1 已轮换为当前值，这里对齐线上状态
  DB.db.prepare("UPDATE settings SET value=? WHERE key='auth_key'").run("XK-8e8790934c4492731c60fc45fea81914d84288e6998d256a");
  return {
    DB,
    SESSIONS: {
      async get(k) { return sessions.get(k) ?? null; },
      async put(k, v) { sessions.set(k, v); },
      async delete(k) { sessions.delete(k); },
    },
  };
}
async function call(env, method, p, { headers = {}, body } = {}) {
  const init = { method, headers: { ...headers } };
  if (body !== undefined) {
    init.body = typeof body === "string" ? body : JSON.stringify(body);
    if (!init.headers["content-type"]) init.headers["content-type"] = "application/json";
  }
  const resp = await worker.fetch(new Request("https://control.szdptk.com" + p, init), env);
  let j = null;
  try { j = await resp.json(); } catch (e) {}
  return { status: resp.status, json: j };
}

let passed = 0;
function ok(name) { passed++; console.log("ok -", name); }

// 登录 + 准备测试卡片
const env = makeEnv();
const login = await call(env, "POST", "/api/v1/login", { body: { password: ADMIN_PW } });
assert.equal(login.json.code, 0);
const token = login.json.data.token;
ok("login");
const add = await call(env, "POST", "/api/v1/project/add", { headers: { "x-token": token }, body: { project_code: "ut-js", name: "JS 测试卡片", group_id: 1, description: "", is_activate: true } });
assert.equal(add.json.code, 0);
const pid = add.json.data.id;
ok("add project");

// 401：缺失/错误密钥
for (const h of [{}, { "x-auth-key": "XK-wrong" }, { "x-token": "S-bad" }]) {
  const r = await call(env, "POST", "/api/v1/project/deactivate", { headers: h, body: { project_code: "ut-js" } });
  assert.equal(r.status, 401);
  assert.equal(r.json.code, 401);
}
ok("auth required 401");

// 正常停用（X-Auth-Key）
const r1 = await call(env, "POST", "/api/v1/project/deactivate", { headers: { "x-auth-key": AUTH_KEY }, body: { project_code: "ut-js" } });
assert.equal(r1.status, 200);
assert.equal(r1.json.code, 0);
assert.equal(r1.json.data.is_activate, false);
assert.equal(r1.json.data.status, "stopped");
assert.equal(r1.json.data.already_inactive, false);
assert.equal(r1.json.data.auth_via, "X-Auth-Key");
assert.equal(r1.json.data.id, pid);
ok("deactivate by X-Auth-Key");
const row = env.DB.db.prepare("SELECT is_activate,status FROM projects WHERE id=?").get(pid);
assert.deepEqual({ ...row }, { is_activate: 0, status: "stopped" });
const log = env.DB.db.prepare("SELECT operator,action,detail FROM op_logs ORDER BY id DESC LIMIT 1").get();
assert.equal(log.operator, "external");
assert.equal(log.action, "外部停用");
assert.match(log.detail, /via X-Auth-Key/);
ok("db state + op log");

// check 返回 false
const chk = await call(env, "GET", "/api/v1/project/check?project_code=ut-js", { headers: { "x-auth-key": AUTH_KEY } });
assert.equal(chk.json.data.is_activate, false);
ok("check returns false");

// 幂等
const r2 = await call(env, "POST", "/api/v1/project/deactivate", { headers: { "x-auth-key": AUTH_KEY }, body: { project_code: "ut-js" } });
assert.equal(r2.status, 200);
assert.equal(r2.json.data.already_inactive, true);
assert.equal(r2.json.data.message, "already inactive");
ok("idempotent second call");

// X-Token 鉴权 + id 入参
const add2 = await call(env, "POST", "/api/v1/project/add", { headers: { "x-token": token }, body: { project_code: "ut-js2", name: "JS 测试2", group_id: 1, is_activate: true } });
const pid2 = add2.json.data.id;
const r3 = await call(env, "POST", "/api/v1/project/deactivate", { headers: { "x-token": token }, body: { id: pid2 } });
assert.equal(r3.status, 200);
assert.equal(r3.json.data.auth_via, "X-Token");
assert.equal(r3.json.data.project_code, "ut-js2");
assert.equal(r3.json.data.is_activate, false);
ok("X-Token auth + id param");

// 400 分支
for (const body of [{}, { project_code: "" }, { project_code: "  " }, { project_code: "has space" }, { project_code: "a/b" }, { project_code: "a".repeat(65) }, { project_code: 123 }, { id: "abc" }, { id: true }, { id: 0 }]) {
  const r = await call(env, "POST", "/api/v1/project/deactivate", { headers: { "x-auth-key": AUTH_KEY }, body });
  assert.equal(r.status, 400, JSON.stringify(body));
  assert.equal(r.json.code, 400);
}
const badJson = await call(env, "POST", "/api/v1/project/deactivate", { headers: { "x-auth-key": AUTH_KEY }, body: "{not json" });
assert.equal(badJson.status, 400);
ok("400 bad requests");

// 404
const nf = await call(env, "POST", "/api/v1/project/deactivate", { headers: { "x-auth-key": AUTH_KEY }, body: { project_code: "ut-not-exist" } });
assert.equal(nf.status, 404);
ok("404 not found");

// 已有卡片不受影响
const keep = env.DB.db.prepare("SELECT is_activate FROM projects WHERE project_code='svc-backup'").get();
assert.equal({ ...keep }.is_activate, 1);
ok("other cards untouched");

console.log(`\nALL ${passed} JS CHECKS PASSED`);
