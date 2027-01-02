"use strict";

const { readFileSync } = require("node:fs");
const { performance } = require("node:perf_hooks");
const { checkServerIdentity } = require("node:tls");

const HOST = "aws-2-us-east-1.pooler.supabase.com";
const WRONG_HOST = "gemini-db-canary.invalid";
const ROLE = "gemini_sandbox_runtime";
const LOGIN = ROLE + ".bsgsghhqcveikeciqbgl";
const PROBE = `
  SELECT current_user = $1 AS exact_role,
         current_database() = 'postgres' AS exact_database,
         current_setting('transaction_read_only') = 'on' AS read_only,
         rolconnlimit = 4 AS session_limit,
         rolcanlogin AND NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls) AS limited_role,
         has_schema_privilege(current_user, 'gemini', 'USAGE') AND
           NOT has_schema_privilege(current_user, 'gemini', 'CREATE') AS gemini_scope,
         NOT pg_has_role(current_user, 'gemini_sandbox_migration', 'MEMBER') AND
           NOT pg_has_role(current_user, 'gemini_sandbox_recovery', 'MEMBER') AS no_privilege_membership,
         EXISTS (SELECT 1 FROM pg_namespace WHERE nspname='chat') AND
           EXISTS (SELECT 1 FROM pg_namespace WHERE left(nspname, 7)='portal_') AND
           NOT EXISTS (SELECT 1 FROM pg_namespace WHERE (nspname='chat' OR left(nspname, 7)='portal_') AND
           (has_schema_privilege(current_user, oid, 'USAGE') OR has_schema_privilege(current_user, oid, 'CREATE'))) AS sibling_scope
  FROM pg_roles WHERE rolname = current_user
`;
const FLAGS = ["exact_role", "exact_database", "read_only", "session_limit", "limited_role",
  "gemini_scope", "no_privilege_membership", "sibling_scope"];
const CA_ERRORS = new Set(["UNABLE_TO_VERIFY_LEAF_SIGNATURE", "UNABLE_TO_GET_ISSUER_CERT",
  "UNABLE_TO_GET_ISSUER_CERT_LOCALLY", "SELF_SIGNED_CERT_IN_CHAIN", "DEPTH_ZERO_SELF_SIGNED_CERT"]);

const config = (host, ca, password) => ({
  host, port: 5432, database: "postgres", user: LOGIN, password,
  connectionTimeoutMillis: 7500, query_timeout: 4000,
  ssl: { ca, rejectUnauthorized: true, minVersion: "TLSv1.2" },
});

async function rejectTls(connect, ca, expected, verifyHost) {
  // A hostile or misconfigured endpoint must never receive the runtime password.
  const settings = config(HOST, ca, "unused-synthetic-tls-probe");
  if (verifyHost) settings.ssl.checkServerIdentity = (_, cert) => checkServerIdentity(verifyHost, cert);
  const client = connect(settings);
  client.on("error", () => {});
  let denied = false;
  try {
    await client.connect();
  } catch (error) {
    denied = expected.has(error.code);
  } finally {
    await client.end().catch(() => {});
  }
  if (!denied) throw Error("TLS negative probe did not fail at certificate verification");
}

async function probe({ connect, password, ca, run, expectedWorker, scheduledWorker }) {
  if (!/^[a-f0-9]{32}$/.test(run) || !/^talos-worker-0[12]$/.test(expectedWorker) ||
      expectedWorker !== scheduledWorker || [...password].length < 32 || password.includes("\0")) {
    throw Error("Invalid protected probe environment");
  }
  // Keep the real SNI so the same pooler certificate is presented.
  await rejectTls(connect, ca, new Set(["ERR_TLS_CERT_ALTNAME_INVALID"]), WRONG_HOST);
  await rejectTls(connect, [], CA_ERRORS);

  const client = connect(config(HOST, ca, password));
  client.on("error", () => {});
  try {
    const started = performance.now();
    await client.connect();
    const connectMs = Math.ceil(performance.now() - started);
    if (!client.connection.stream.authorized || !client.connection.stream.encrypted)
      throw Error("Expected a certificate-verified TLS session");
    await client.query("BEGIN READ ONLY");
    const { rows } = await client.query(PROBE, [ROLE]);
    if (rows.length !== 1 || FLAGS.some(flag => rows[0][flag] !== true))
      throw Error("Runtime session or role scope did not verify");
    await client.query("ROLLBACK");
    return { run, worker: expectedWorker, connectMs, tlsVerified: true,
      wrongHostDenied: true, wrongCaDenied: true, maxRoleSessions: 4, runtimeOnly: true };
  } finally {
    await client.end().catch(() => {});
  }
}

if (require.main === module) {
  const run = () => probe({
    connect: settings => new (require("/app/node_modules/pg").Client)(settings),
    password: readFileSync("/identity/runtime", "utf8"),
    ca: readFileSync("/proof/ca.crt", "utf8"),
    run: process.env.CANARY_RUN,
    expectedWorker: process.env.EXPECTED_NODE,
    scheduledWorker: process.env.SCHEDULED_NODE,
  });
  Promise.resolve().then(run).then(result => console.log(JSON.stringify(result)), () => {
    console.error("Protected read-only database probe failed");
    process.exitCode = 1;
  });
}

module.exports = { probe };
