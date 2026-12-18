const assert = require('assert');
const fs = require('fs');
const path = require('path');

const SHELL = path.resolve(__dirname, '../../src/api/frontend/shell');
const APP = fs.readFileSync(path.join(SHELL, 'js/app.js'), 'utf8');
const INDEX = fs.readFileSync(path.join(SHELL, 'index.html'), 'utf8');

const router = fs.readFileSync(path.resolve(SHELL, '../app/src/router/workspace.ts'), 'utf8')
const normalize = new Function(APP.slice(APP.indexOf('function normalizeView('), APP.indexOf('async function nav(')) + ';return normalizeView')()

assert.equal(normalize('plugins'), 'skills')
assert.equal(normalize('scene-market'), 'scene-market')
assert.match(INDEX, /id="nav-scene-market"/)
assert.doesNotMatch(INDEX, /viewjs\/plugins\.js/)
assert.match(router, /'skills skill skill-sub'.*import\('.*skills-view\.js'\)/)
assert.match(APP, /normalizeView\(_hp\[0\]\)/)
console.log('Legacy market route and lazy entry OK')
