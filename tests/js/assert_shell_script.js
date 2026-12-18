const assert = require('node:assert');
const { createHash } = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');

module.exports = function assertShellScript(html, name, vue = false) {
  const tag = vue
    ? '<script type="module" src="/static-vue/viewjs/' + name + '.js">'
    : '<script src="/static/js/' + name + '.js" defer>';
  const index = html.indexOf(tag);
  assert.ok(index >= 0, tag);
  const dir = path.resolve(__dirname, '../../src/api/frontend', vue ? 'static-dist/viewjs' : 'shell-dist/js');
  const manifest = JSON.parse(fs.readFileSync(path.join(dir, 'scripts.json'), 'utf8'));
  const source = fs.readFileSync(path.join(dir, name + '.js'));
  const hash = createHash('sha256').update(source).digest('hex').slice(0, 16);
  const file = manifest[name + '.js'];
  assert.strictEqual(file, name + '.' + hash + '.js');
  assert.deepStrictEqual(fs.readFileSync(path.join(dir, file)), source);
  return index;
};
