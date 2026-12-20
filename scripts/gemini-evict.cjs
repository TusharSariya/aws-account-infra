// Run only in the isolated migration pod after restoring the S3 catalog backup.
// The Mac originals, historical variants, unknown files and MEGA are never touched.
const { createHash } = require("node:crypto");
const { existsSync, readFileSync, lstatSync, unlinkSync } = require("node:fs");
const Database = require("better-sqlite3");
const root = "/data/generated-images";
const apply = process.argv.includes("--verified-restore");
if (process.env.HOSTNAME !== "gemini-migration" || !existsSync("/data/before-jxl.sqlite")) {
  throw Error("Expected the migration pod and rollback database");
}
const db = new Database(root + "/library-index.sqlite", { fileMustExist: true, readonly: !apply });
if (db.pragma("integrity_check", { simple: true }) !== "ok" ||
    db.prepare("SELECT 1 FROM remote_ops WHERE status!='done'").get() ||
    db.prepare("SELECT 1 FROM compression_jobs WHERE status IN ('running','pending')").get()) {
  throw Error("Resolve unfinished uploads and catalog errors first");
}
const rows = db.prepare(`SELECT * FROM image_storage JOIN library_entries USING(fileName)
 WHERE deleted=0 AND archived=1 AND handle IS NOT NULL AND jxlHash IS NOT NULL`).all();
if (rows.length !== 7026 || new Set(rows.map(row => row.handle)).size !== rows.length) {
  throw Error("Incomplete remote receipts");
}
const finish = apply && db.prepare("UPDATE image_storage SET retained=0 WHERE fileName=?");
let bytes = 0;
for (const [i, row] of rows.entries()) {
  if (i % 250 === 0) console.log("Checked", i);
  if (!row.retained) continue;
  const name = row.fileName;
  if (!/^[\w.-]+$/.test(name) || name.includes("..") ||
      !existsSync(root + "/metadata/" + name + ".meta.json") ||
      !existsSync(root + "/thumbnails/" + name + ".thumb.webp")) throw Error("Incomplete item");
  const paths = [];
  for (const [path, hash] of [[root + "/images/" + name, row.sourceHash],
    [root + "/jpegxl-max/images/" + name + ".jxl", row.jxlHash]]) {
    if (!existsSync(path)) continue; // resume a verified, interrupted removal
    const info = lstatSync(path);
    if (!info.isFile() || createHash("sha256").update(readFileSync(path)).digest("hex") !== hash) {
      throw Error("Retained copy changed");
    }
    bytes += info.size;
    paths.push(path);
  }
  if (apply) {
    for (const path of paths) unlinkSync(path);
    finish.run(name);
  }
}
console.log({ apply, bytes, discoverable: rows.length });
db.close();
