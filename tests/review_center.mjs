import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
const source = await readFile(new URL("../echobot/app/web/features/review-center.js", import.meta.url), "utf8");
assert.match(source, /#review-memory/);
assert.match(source, /#review-tools/);
assert.match(source, /expected_revision/);
assert.doesNotMatch(source, /\/resume/);
console.log("review center static contract passed");
