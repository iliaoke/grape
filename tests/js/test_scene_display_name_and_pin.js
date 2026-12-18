/*
 * Scene presentation in the project dashboard / pipeline page (source-level assertions).
 *
 *   1. Pipeline page must prefer the scene display name returned by the API and use the
 *      built-in id label map only as a fallback, otherwise a repo scene that reuses a
 *      built-in id renders the built-in label even when the repo renamed it.
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const PIPELINE = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/Pipeline.vue'),
  'utf8',
);
let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ok ' + name);
}

check('pipeline label prefers backend scene_name', function () {
  assert.match(PIPELINE, /if \(fr && fr\.scene_name\) return fr\.scene_name/);
});

console.log('  ' + passed + '/' + passed + ' assertions passed');