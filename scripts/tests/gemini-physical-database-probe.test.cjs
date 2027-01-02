"use strict";

const assert = require("node:assert/strict");
const { test } = require("node:test");
const { probe } = require("../gemini-physical-database-probe.cjs");

const flags = ["exact_role", "exact_database", "read_only", "session_limit", "limited_role",
  "gemini_scope", "no_privilege_membership", "sibling_scope"];
const fixture = {
  run: "a".repeat(32), expectedWorker: "talos-worker-01", scheduledWorker: "talos-worker-01",
  password: "x".repeat(32), ca: "fixture-pinned-ca",
};
const exactHost = "aws-2-us-east-1.pooler.supabase.com";

function database({ negative = "ERR_TLS_CERT_ALTNAME_INVALID", flag = null } = {}) {
  const connections = [];
  const queries = [];
  return {
    connections, queries,
    connect(settings) {
      connections.push(settings);
      return {
        connection: { stream: { authorized: true, encrypted: true } },
        on() {},
        async connect() {
          assert.equal(settings.host, exactHost);
          assert.equal(settings.ssl.rejectUnauthorized, true);
          if (settings.ssl.checkServerIdentity) {
            const error = settings.ssl.checkServerIdentity(exactHost, { subjectaltname: "DNS:" + exactHost });
            assert.equal(error.code, "ERR_TLS_CERT_ALTNAME_INVALID");
            throw Object.assign(Error("fixture"), { code: negative });
          }
          if (Array.isArray(settings.ssl.ca)) {
            assert.deepEqual(settings.ssl.ca, []);
            throw Object.assign(Error("fixture"), { code: "UNABLE_TO_GET_ISSUER_CERT_LOCALLY" });
          }
        },
        async query(query, args) {
          queries.push(query);
          if (query.trim().startsWith("SELECT")) {
            assert.deepEqual(args, ["gemini_sandbox_runtime"]);
            assert.match(query, /has_schema_privilege/);
            assert.match(query, /FROM pg_roles WHERE rolname = current_user/);
            assert.doesNotMatch(query, /(?:INSERT|UPDATE|DELETE|CREATE TABLE|SET ROLE)/i);
            return { rows: [Object.fromEntries(flags.map(key => [key, key !== flag]))] };
          }
          return { rows: [] };
        },
        async end() {},
      };
    },
  };
}

test("credential reaches only the verified sandbox session and queries remain read-only", async () => {
  const db = database();
  const result = await probe({ ...fixture, connect: db.connect });
  assert.equal(result.maxRoleSessions, 4);
  assert.equal(result.wrongCaDenied, true);
  assert.equal(result.wrongHostDenied, true);
  assert.equal(db.connections.length, 3);
  assert.ok(db.connections.slice(0, 2).every(connection => connection.password !== fixture.password));
  assert.equal(db.connections[2].password, fixture.password);
  assert.equal(db.connections[2].ssl.ca, fixture.ca);
  assert.equal(db.queries[0], "BEGIN READ ONLY");
  assert.equal(db.queries[2], "ROLLBACK");
});

test("transport failure is not certificate denial and a wrong schema grant fails", async () => {
  const refused = database({ negative: "ECONNREFUSED" });
  await assert.rejects(probe({ ...fixture, connect: refused.connect }), /certificate verification/);
  assert.equal(refused.connections.length, 1);
  const wrongScope = database({ flag: "sibling_scope" });
  await assert.rejects(probe({ ...fixture, connect: wrongScope.connect }), /role scope/);
  await assert.rejects(probe({ ...fixture, scheduledWorker: "talos-worker-02", connect: wrongScope.connect }), /environment/);
});
