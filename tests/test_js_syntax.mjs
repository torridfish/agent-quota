// The JavaScript of the GNOME extension must load. The browser loads the
// settings page as one module graph, so one module that does not parse, one
// import of a name that is not exported, or one module that the server does
// not serve stops all of them and leaves the page at its static
// "Loading settings…" text. The other tests read most of these files as text
// only and cannot detect that.

import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {readdirSync, readFileSync} from 'node:fs';
import {join, relative} from 'node:path';
import test from 'node:test';
import {fileURLToPath} from 'node:url';

const extensionDir = new URL('../gnome-shell-extension/', import.meta.url);
const webDir = new URL('web-settings/', extensionDir);

// Paths relative to the extension directory, subdirectories included.
const files = readdirSync(extensionDir, {withFileTypes: true, recursive: true})
    .filter(entry => entry.isFile() && /\.m?js$/.test(entry.name))
    .map(entry => relative(fileURLToPath(extensionDir), join(entry.parentPath, entry.name)))
    .sort();

test('the search finds the extension and the settings page', () => {
    for (const name of ['extension.js', 'prefs.js', 'web-settings/settings.js'])
        assert.ok(files.includes(name), `${name} was not found`);
});

for (const name of files) {
    test(`${name} parses as an ES module`, () => {
        // --check only parses, so gi:// and resource:// imports are not resolved.
        const result = spawnSync(
            process.execPath,
            ['--check', '--input-type=module'],
            {input: readFileSync(new URL(name, extensionDir)), encoding: 'utf8'},
        );
        assert.ifError(result.error);
        assert.equal(result.status, 0, result.stderr);
    });
}

test('the settings page module graph links and runs', async () => {
    // Node links the full graph before it runs settings.js: a wrong relative
    // path or an import of a name that is not exported rejects the import.
    // No token in the query string, so the page reports that and does not fetch.
    const noop = () => {};
    globalThis.window = {
        location: {search: '', hash: ''},
        addEventListener: noop,
        setInterval: () => 0,
        setTimeout: () => 0,
        clearTimeout: noop,
    };
    globalThis.document = {
        visibilityState: 'hidden',
        addEventListener: noop,
        getElementById: () => null,
        querySelectorAll: () => [],
    };
    try {
        await import(new URL('settings.js', webDir).href);
    } finally {
        delete globalThis.window;
        delete globalThis.document;
    }
});

test('the settings server serves each parent-directory module that the page imports', () => {
    const server = readFileSync(new URL('settings_server.py', extensionDir), 'utf8');
    // The route set in Handler.do_GET that maps to files next to web-settings/.
    const routes = server.match(/if route in (\{[^}]*\}):\s*\n\s*self\._static\(self\.app\.web_dir\.parent/);
    assert.ok(routes, 'the parent-directory route set was not found in settings_server.py');
    const served = new Set([...routes[1].matchAll(/"\/([^"]+)"/g)].map(match => match[1]));
    const imported = new Set();
    for (const name of files.filter(name => name.startsWith('web-settings/'))) {
        const source = readFileSync(new URL(name, extensionDir), 'utf8');
        for (const match of source.matchAll(/from\s+'\.\.\/([^']+)'/g))
            imported.add(match[1]);
    }
    assert.ok(imported.size > 0, 'no parent-directory imports were found');
    for (const name of imported)
        assert.ok(served.has(name), `settings_server.py does not serve /${name}`);
});
