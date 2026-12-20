// Run from stdin inside the isolated dual-volume migration pod after web exits.
const fs = require("node:fs");
const { join } = require("node:path");
const { createHash } = require("node:crypto");
const Database = require("better-sqlite3");
const dbPath = "generated-images/library-index.sqlite";
if (process.env.HOSTNAME !== "gemini-migration" ||
    !["/data", "/catalog"].every(path => fs.readFileSync("/proc/self/mountinfo", "utf8").includes(" " + path + " "))) {
  throw Error("Expected isolated Studio volumes");
}
function validate(root) {
  const db = new Database(join(root, dbPath), { fileMustExist: true });
  try {
    if (db.pragma("wal_checkpoint(TRUNCATE)")[0].busy ||
        db.pragma("integrity_check", { simple: true }) !== "ok" ||
        db.prepare("SELECT 1 FROM remote_ops WHERE status!='done'").get() ||
        db.prepare("SELECT 1 FROM compression_jobs WHERE status IN ('running','pending')").get() ||
        db.prepare("SELECT 1 FROM image_storage WHERE archived=0 OR handle IS NULL OR retained=1").get() ||
        !db.prepare("SELECT 1 FROM catalog_backups").get()) throw Error("Unfinished work or missing backup");
    return db.prepare("SELECT count(*) AS n FROM library_entries JOIN image_storage USING(fileName) WHERE deleted=0").get().n;
  } finally { db.close(); }
}
const count = validate("/data");
if (count !== 7026) throw Error("Unexpected migration inventory");
let files = 0, bytes = 0;
const sha = path => createHash("sha256").update(fs.readFileSync(path)).digest("hex");
function copy(rel) {
  const src = join("/data", rel), dst = join("/catalog", rel);
  const info = fs.lstatSync(src);
  if (info.isDirectory()) {
    fs.mkdirSync(dst, { recursive: true });
    for (const file of fs.readdirSync(src)) copy(join(rel, file));
    return;
  }
  if (!info.isFile()) throw Error("Unexpected file type");
  if (!fs.existsSync(dst)) fs.copyFileSync(src, dst, fs.constants.COPYFILE_EXCL);
  if (!fs.lstatSync(dst).isFile() || sha(src) !== sha(dst)) throw Error("Copy verification failed");
  bytes += info.size;
  if (++files % 2000 === 0) console.log("Verified", files);
}
copy("saved-chats");
fs.mkdirSync("/catalog/generated-images", { recursive: true });
for (const dir of ["images", "metadata", "thumbnails", "stars.json", "video-metadata", "videos", "jpegxl-max/metadata"]) {
  const path = join("generated-images", dir);
  if (fs.existsSync(join("/data", path))) copy(path);
}
copy(dbPath);
if (validate("/catalog") !== count) throw Error("Copied catalog mismatch");
console.log({ count, files, bytes });
