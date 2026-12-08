// Every JavaScript file of the GNOME extension must parse. The browser loads
// the settings page as one module graph, so a syntax error in any module stops
// all of them and leaves the page at its static "Loading settings…" text.
// The other tests read most of these files as text only and cannot detect that.

import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {readdirSync, readFileSync} from 'node:fs';
import test from 'node:test';

const extensionDir = new URL('../gnome-shell-extension/', import.meta.url);

function scripts(directory) {
    return readdirSync(directory)
        .filter(name => name.endsWith('.js'))
        .sort()
        .map(name => new URL(name, directory));
}

const files = [...scripts(extensionDir), ...scripts(new URL('web-settings/', extensionDir))];

test('the extension has JavaScript files to check', () => {
    assert.ok(files.length > 0);
});

for (const file of files) {
    const name = file.pathname.slice(extensionDir.pathname.length);
    test(`${name} parses as an ES module`, () => {
        // --check only parses, so gi:// and resource:// imports are not resolved.
        const result = spawnSync(
            process.execPath,
            ['--check', '--input-type=module'],
            {input: readFileSync(file), encoding: 'utf8'},
        );
        assert.equal(result.status, 0, result.stderr);
    });
}
