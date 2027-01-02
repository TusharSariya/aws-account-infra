// Check mounted inputs before the sync process claims exclusive MEGA ownership.
import { accessSync, constants, statSync } from "node:fs";

try {
  const paths = process.argv.slice(1);
  if (paths.length !== 4) throw new Error();
  for (const path of paths) {
    accessSync(path, constants.R_OK);
    const file = statSync(path);
    if (!file.isFile() || file.size === 0) throw new Error();
  }
} catch {
  console.error("Portable Studio remote identity is incomplete");
  process.exit(1);
}
await import("./cluster/sync.ts");
