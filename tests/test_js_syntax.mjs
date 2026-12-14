// The JavaScript of the GNOME extension must load. The browser loads the
// settings page as one module graph, so one module that does not parse, one
// import of a name that is not exported, or one module that the server does
// not serve stops all of them and leaves the page at its static
// "Loading settings…" text. The other tests read most of these files as text
// only and cannot detect that.

import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {existsSync, readdirSync, readFileSync} from 'node:fs';
import {join, relative, sep} from 'node:path';
import test from 'node:test';
import {fileURLToPath} from 'node:url';

const extensionDir = new URL('../gnome-shell-extension/', import.meta.url);
const webDir = new URL('web-settings/', extensionDir);

// Paths relative to the extension directory, subdirectories included.
// parentPath needs Node >= 20.12.0 (18.20.0); entry.path is the older name.
// node_modules and hidden directories (build output, editor state) hold files
// that are not ES modules and must not be parsed as such.
const files = readdirSync(extensionDir, {withFileTypes: true, recursive: true})
    .filter(entry => entry.isFile() && /\.m?js$/.test(entry.name))
    .map(entry => relative(
        fileURLToPath(extensionDir),
        join(entry.parentPath ?? entry.path, entry.name),
    ))
    .filter(name => !name.split(sep).some(part => part === 'node_modules' || part.startsWith('.')))
    .sort();

/**
 * Module specifiers of static imports, side-effect imports, dynamic imports
 * and re-exports. Comments, strings and regex literals are skipped, so text
 * that merely looks like an import is not reported.
 *
 * The scanner is a small tokenizer rather than a regex because the tests must
 * not mistake a commented-out import or an apostrophe inside a regex literal
 * for a real module edge.
 */
function importSpecifiers(source) {
    const tokens = scanTokens(source);
    const specifiers = [];
    for (let i = 0; i < tokens.length; i += 1) {
        const token = tokens[i];
        if (token.type !== 'word')
            continue;
        const before = tokens[i - 1];
        if (before?.type === 'punct' && before.value === '.')
            continue;  // import.meta, obj.import
        if (token.value === 'import') {
            const next = tokens[i + 1];
            if (!next)
                continue;
            if (next.type === 'punct' && next.value === '(') {
                const argument = tokens[i + 2];
                if (argument?.type === 'string'
                    || (argument?.type === 'template' && argument.value !== null))
                    specifiers.push(argument.value);
                continue;
            }
            if (next.type === 'string') {
                specifiers.push(next.value);  // import './side-effect.js'
                continue;
            }
            const specifier = fromSpecifier(tokens, i + 2);
            if (specifier !== null)
                specifiers.push(specifier);
        } else if (token.value === 'export') {
            const next = tokens[i + 1];
            if (next?.type !== 'punct' || (next.value !== '*' && next.value !== '{'))
                continue;
            const specifier = fromSpecifier(tokens, i + 2);
            if (specifier !== null)
                specifiers.push(specifier);
        }
    }
    return specifiers;
}

// The string after `from` in an import/export clause, or null. Stops at the
// end of the statement and at a new top-level statement so a missing semicolon
// cannot make it report a `from` from a later line.
function fromSpecifier(tokens, start) {
    for (let i = start; i < tokens.length; i += 1) {
        const token = tokens[i];
        if (token.type === 'punct' && token.value === ';')
            return null;
        if (token.type === 'word' && (token.value === 'import' || token.value === 'export'))
            return null;
        if (token.type === 'word' && token.value === 'from' && tokens[i + 1]?.type === 'string')
            return tokens[i + 1].value;
    }
    return null;
}

function scanTokens(source) {
    const tokens = [];
    const state = {previous: null};
    const push = token => {
        tokens.push(token);
        state.previous = token;
    };
    scanCode(source, 0, push, state, false);
    return tokens;
}

function regexAllowed(previous) {
    return previous === null
        || (previous.type === 'punct' && REGEX_PRECEDING_PUNCTUATION.has(previous.value))
        || (previous.type === 'word' && REGEX_PRECEDING_WORDS.has(previous.value));
}

// Pushes tokens for executable code. With stopAtBrace, the scan stops at the
// `}` that closes a template substitution and returns the index after it.
function scanCode(source, start, push, state, stopAtBrace) {
    let depth = 0;
    let i = start;
    while (i < source.length) {
        const char = source[i];
        if (/\s/.test(char)) {
            i += 1;
            continue;
        }
        if (char === '/' && source[i + 1] === '/') {
            const end = source.indexOf('\n', i);
            i = end < 0 ? source.length : end;
            continue;
        }
        if (char === '/' && source[i + 1] === '*') {
            const end = source.indexOf('*/', i + 2);
            i = end < 0 ? source.length : end + 2;
            continue;
        }
        if (char === '"' || char === "'") {
            const string = scanQuoted(source, i);
            push({type: 'string', value: string.value});
            i = string.end;
            continue;
        }
        if (char === '`') {
            i = scanTemplate(source, i, push, state);
            continue;
        }
        if (char === '/' && regexAllowed(state.previous)) {
            i = skipRegex(source, i);
            push({type: 'regex'});
            continue;
        }
        if (/[A-Za-z_$]/.test(char)) {
            let end = i + 1;
            while (end < source.length && /[\w$]/.test(source[end]))
                end += 1;
            push({type: 'word', value: source.slice(i, end)});
            i = end;
            continue;
        }
        if (stopAtBrace && char === '{') {
            depth += 1;
        } else if (stopAtBrace && char === '}') {
            if (depth === 0)
                return i + 1;
            depth -= 1;
        }
        push({type: 'punct', value: char});
        i += 1;
    }
    return i;
}

const REGEX_PRECEDING_PUNCTUATION = new Set([
    '(', '[', '{', ',', ';', ':', '=', '!', '?', '&', '|', '+', '-', '*', '%', '^', '~', '<', '>',
]);
const REGEX_PRECEDING_WORDS = new Set([
    'await', 'case', 'delete', 'do', 'else', 'in', 'instanceof', 'new', 'of', 'return',
    'typeof', 'void', 'yield',
]);

const SIMPLE_ESCAPES = new Map([
    ['0', '\0'], ['b', '\b'], ['f', '\f'], ['n', '\n'], ['r', '\r'], ['t', '\t'], ['v', '\v'],
    ['\\', '\\'], ["'", "'"], ['"', '"'], ['`', '`'],
]);

// One JavaScript escape sequence, cooked as Node cooks it. `start` is at the
// backslash. Hex and Unicode escapes matter here because they can spell a
// path separator or a dot: `\x2e./probe.js` is `../probe.js`.
function decodeEscape(source, start) {
    const next = source[start + 1];
    if (next === undefined)
        return {value: '', end: start + 1};
    if (next === '\n')
        return {value: '', end: start + 2};
    if (next === '\r')
        return {value: '', end: source[start + 2] === '\n' ? start + 3 : start + 2};
    if (next === '\u2028' || next === '\u2029')
        return {value: '', end: start + 2};
    if (next === 'x') {
        const hex = source.slice(start + 2, start + 4);
        if (/^[0-9a-fA-F]{2}$/.test(hex))
            return {value: String.fromCharCode(parseInt(hex, 16)), end: start + 4};
    } else if (next === 'u') {
        if (source[start + 2] === '{') {
            const end = source.indexOf('}', start + 3);
            const hex = end < 0 ? '' : source.slice(start + 3, end);
            const code = parseInt(hex, 16);
            if (end > 0 && /^[0-9a-fA-F]+$/.test(hex) && code <= 0x10FFFF)
                return {value: String.fromCodePoint(code), end: end + 1};
        } else {
            const hex = source.slice(start + 2, start + 6);
            if (/^[0-9a-fA-F]{4}$/.test(hex))
                return {value: String.fromCharCode(parseInt(hex, 16)), end: start + 6};
        }
    } else if (SIMPLE_ESCAPES.has(next)) {
        return {value: SIMPLE_ESCAPES.get(next), end: start + 2};
    }
    // NonEscapeCharacter, or an escape Node rejects before this runs.
    return {value: next, end: start + 2};
}

function scanQuoted(source, start) {
    const quote = source[start];
    let value = '';
    let i = start + 1;
    while (i < source.length) {
        if (source[i] === '\\') {
            const escape = decodeEscape(source, i);
            value += escape.value;
            i = escape.end;
        } else if (source[i] === quote) {
            return {value, end: i + 1};
        } else {
            value += source[i];
            i += 1;
        }
    }
    return {value, end: i};
}

// Pushes a template token, with its cooked value when it has no
// substitutions. A template used as a dynamic import argument is then a
// static module specifier. Any ${...} expression is tokenized as executable
// code, so an import inside it is not lost with the template text.
function scanTemplate(source, start, push, state) {
    const token = {type: 'template', value: ''};
    // Emit the template before the substitution tokens: import() must see this
    // template as its argument, not the first token of a substitution.
    push(token);
    let i = start + 1;
    let value = '';
    let hasSubstitution = false;
    while (i < source.length) {
        const char = source[i];
        if (char === '\\') {
            const escape = decodeEscape(source, i);
            value += escape.value;
            i = escape.end;
        } else if (char === '`') {
            i += 1;
            break;
        } else if (char === '$' && source[i + 1] === '{') {
            hasSubstitution = true;
            // Each substitution is a fresh expression. A regex at its start
            // must not be read as division because of the token before it,
            // and its last token must not become the next one's state.
            const enclosing = state.previous;
            state.previous = null;
            i = scanCode(source, i + 2, push, state, true);
            state.previous = enclosing;
        } else {
            value += char;
            i += 1;
        }
    }
    token.value = hasSubstitution ? null : value;
    return i;
}

function skipRegex(source, start) {
    let i = start + 1;
    let inClass = false;
    while (i < source.length) {
        const char = source[i];
        if (char === '\\') {
            i += 2;
        } else if (char === '\n') {
            return i;  // division, not a regex literal
        } else if (char === '[') {
            inClass = true;
            i += 1;
        } else if (char === ']') {
            inClass = false;
            i += 1;
        } else if (char === '/' && !inClass) {
            i += 1;
            break;
        } else {
            i += 1;
        }
    }
    while (i < source.length && /[a-z]/i.test(source[i]))
        i += 1;
    return i;
}

function withoutTrailingSeparator(path) {
    return path.length > 1 ? path.replace(/[\\/]+$/, '') : path;
}

function isWithin(root, path) {
    return path === root || path.startsWith(root + sep);
}

// Python source with comments removed, but strings and docstrings kept. The
// route scan must not read a route out of a comment, and a `}` inside a
// comment must not cut the route-set literal short.
function stripPythonComments(source) {
    let result = '';
    let i = 0;
    while (i < source.length) {
        const char = source[i];
        if (char === '#') {
            const end = source.indexOf('\n', i);
            i = end < 0 ? source.length : end;
            continue;
        }
        if (char === '"' || char === "'") {
            const delimiter = source.startsWith(char.repeat(3), i) ? char.repeat(3) : char;
            let end = i + delimiter.length;
            while (end < source.length) {
                if (source[end] === '\\') {
                    end += 2;
                } else if (source.startsWith(delimiter, end)) {
                    end += delimiter.length;
                    break;
                } else {
                    end += 1;
                }
            }
            result += source.slice(i, end);
            i = end;
            continue;
        }
        result += char;
        i += 1;
    }
    return result;
}

// Routes of the one set in Handler.do_GET that maps to files next to
// web-settings/. `[^}]*` keeps the match inside that one set, so routes of an
// earlier handler cannot leak in.
function parentDirectoryRoutes(serverSource) {
    const routes = stripPythonComments(serverSource).match(
        /if route in (\{[^}]*\}):\s*\n\s*self\._static\(self\.app\.web_dir\.parent/,
    );
    assert.ok(routes, 'the parent-directory route set was not found in settings_server.py');
    return new Set([...routes[1].matchAll(/"\/([^"]+)"/g)].map(match => match[1]));
}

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
    // A page without a token must not fetch: load() is not awaited, so a fetch
    // would run after this test restores the globals. Any fetch is an error.
    const originalFetch = globalThis.fetch;
    let fetches = 0;
    globalThis.fetch = () => {
        fetches += 1;
        throw new Error('unexpected fetch during module load');
    };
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
        assert.equal(
            fetches, 0,
            'settings.js called fetch while its module graph loaded; the page must not fetch before a token is present',
        );
    } finally {
        if (originalFetch === undefined)
            delete globalThis.fetch;
        else
            globalThis.fetch = originalFetch;
        delete globalThis.window;
        delete globalThis.document;
    }
});

// Named imports of one file as `{source, names}` entries.  Handles `a as b`
// (the imported name is `a`) and skips side-effect, namespace and dynamic
// imports, which name no binding.
function namedImports(source) {
    const tokens = scanTokens(source);
    const imports = [];
    for (let i = 0; i < tokens.length; i += 1) {
        const token = tokens[i];
        if (token.type !== 'word' || token.value !== 'import')
            continue;
        if (tokens[i - 1]?.type === 'punct' && tokens[i - 1].value === '.')
            continue;
        let j = i + 1;
        if (tokens[j]?.type === 'punct' && tokens[j].value === '(')
            continue;
        if (tokens[j]?.type !== 'punct' || tokens[j].value !== '{')
            continue;
        const names = [];
        j += 1;
        let closed = false;
        while (j < tokens.length) {
            const current = tokens[j];
            if (current.type === 'punct' && current.value === '}') {
                closed = true;
                j += 1;
                break;
            }
            if (current.type === 'word') {
                if (tokens[j + 1]?.type === 'word' && tokens[j + 1].value === 'as') {
                    names.push(current.value);  // `a as b` imports `a`
                    j += 3;
                    continue;
                }
                names.push(current.value);
            } else if (!(current.type === 'punct' && current.value === ',')) {
                break;
            }
            j += 1;
        }
        if (!closed)
            continue;
        if (tokens[j]?.type === 'word' && tokens[j].value === 'from'
            && tokens[j + 1]?.type === 'string')
            imports.push({source: tokens[j + 1].value, names});
    }
    return imports;
}

test('every named import of a local module resolves to a real export', async () => {
    // A name that a module does not export stops the whole importer at module
    // instantiation.  The popup's extension.js cannot be imported in a test
    // (gi://), so its local imports are checked statically against the
    // modules they point at.  This is what would have caught an import of a
    // module-private constant.
    const noop = () => {};
    globalThis.window = {
        location: {search: '', hash: ''},
        addEventListener: noop,
        setInterval: () => 0,
        setTimeout: () => 0,
        clearTimeout: noop,
        matchMedia: () => ({matches: false, addEventListener: noop}),
    };
    globalThis.document = {
        visibilityState: 'hidden',
        addEventListener: noop,
        getElementById: () => null,
        querySelectorAll: () => [],
        documentElement: null,
    };
    try {
        for (const name of files) {
            const source = readFileSync(new URL(name, extensionDir), 'utf8');
            const base = new URL(name, extensionDir);
            for (const entry of namedImports(source)) {
                if (!entry.source.startsWith('.'))
                    continue;  // gi://, resource:// and node builtins
                const target = new URL(entry.source, base);
                if (!files.includes(relative(fileURLToPath(extensionDir), fileURLToPath(target))))
                    continue;
                const module = await import(target.href);
                for (const exportName of entry.names) {
                    assert.ok(
                        exportName in module,
                        `${name} imports {${exportName}} from ${entry.source}, which does not export it`,
                    );
                }
            }
        }
    } finally {
        delete globalThis.window;
        delete globalThis.document;
    }
});

test('the import scan reads dynamic imports in template expressions and template specifiers', () => {
    assert.deepEqual(
        importSpecifiers("if (false) `${import('../probe.js')}`;"),
        ['../probe.js'],
        'a dynamic import inside a template substitution was not found',
    );
    assert.deepEqual(
        importSpecifiers('if (false) import(`../probe.js`);'),
        ['../probe.js'],
        'a template literal without substitutions was not read as a module specifier',
    );
    assert.deepEqual(
        importSpecifiers('if (false) import(`\\../probe.js`);'),
        ['../probe.js'],
        'an escape in a template specifier was not cooked',
    );
    assert.deepEqual(
        importSpecifiers("import(`./${'probe'}.js`);"),
        [],
        'a substitution token was mistaken for the argument of import()',
    );
    assert.deepEqual(
        importSpecifiers('import(`\\x2e./probe.js`);'),
        ['../probe.js'],
        'a hexadecimal escape was not decoded',
    );
    assert.deepEqual(
        importSpecifiers('import(`\\u002e./probe.js`);'),
        ['../probe.js'],
        'a Unicode escape was not decoded',
    );
    assert.deepEqual(
        importSpecifiers('import(`\\u{2e}./probe.js`);'),
        ['../probe.js'],
        'a code-point escape was not decoded',
    );
    assert.deepEqual(
        importSpecifiers('import(`../${name}.js`);'),
        [],
        'a template with substitutions is not a static module specifier',
    );
    assert.deepEqual(
        importSpecifiers("const t = `${x} ${/[}]/.test(x) ? import('../probe.js') : ''}`;"),
        ['../probe.js'],
        'lexical state from one substitution leaked into the next',
    );
});

test('the route scan reads one handler set and ignores comments and other handlers', () => {
    const source = [
        'if route in {"/", "/index.html", "/layout-model.js"}:',
        '    self._static(self.app.web_dir / "index.html", self.app.web_dir)',
        'if route in {',
        '    "/meter-layout.js",',
        '    # "/layout-model.js",',
        '    "/reset-display.js",  # served above',
        '}:',
        '    self._static(self.app.web_dir.parent / route.removeprefix("/"), self.app.web_dir.parent)',
    ].join('\n');
    const served = parentDirectoryRoutes(source);
    assert.ok(served.has('meter-layout.js'), 'the parent-directory route is missing');
    assert.ok(served.has('reset-display.js'), 'a route with a trailing comment is missing');
    assert.ok(
        !served.has('layout-model.js'),
        'a route from another handler or a comment was treated as served',
    );
});

test('the settings server serves each parent-directory module that the page imports', () => {
    const server = readFileSync(new URL('settings_server.py', extensionDir), 'utf8');
    const served = parentDirectoryRoutes(server);

    const extensionRoot = withoutTrailingSeparator(fileURLToPath(extensionDir));
    const webRoot = withoutTrailingSeparator(fileURLToPath(webDir));
    const visited = new Set();
    // Follow the graph the browser follows, resolving each specifier against
    // the module that imports it (not against the working directory).
    const pending = [{url: new URL('settings.js', webDir), importer: 'web-settings/settings.js'}];
    const external = new Map();  // route name -> first module that imports it
    while (pending.length) {
        const {url, importer} = pending.pop();
        if (visited.has(url.href))
            continue;
        visited.add(url.href);
        let source;
        try {
            source = readFileSync(url, 'utf8');
        } catch (error) {
            assert.fail(`${importer} cannot be read: ${error.message}`);
        }
        const importedBy = relative(extensionRoot, fileURLToPath(url));
        for (const specifier of importSpecifiers(source)) {
            // Only files of this tree: dot-relative paths, or a path from the
            // server root (the page is served from web-settings/). Bare
            // specifiers (gi://, node:, https:) and //host/ are not files here.
            const rootRelative = specifier.startsWith('/') && !specifier.startsWith('//');
            if (!rootRelative && !/^\.\.?\//.test(specifier))
                continue;
            const target = rootRelative
                ? new URL(specifier.slice(1), webDir)  // the server maps / to web-settings/
                : new URL(specifier, url);
            const targetPath = fileURLToPath(target);
            if (isWithin(webRoot, targetPath)) {
                // web-settings/ files are served by the fallback static route.
                if (existsSync(targetPath) && /\.m?js$/.test(targetPath))
                    pending.push({url: target, importer: relative(extensionRoot, targetPath)});
                continue;
            }
            assert.ok(
                isWithin(extensionRoot, targetPath),
                `${importedBy} imports ${specifier}, which is outside the extension directory and cannot be served`,
            );
            const name = relative(extensionRoot, targetPath);
            if (!external.has(name))
                external.set(name, importedBy);
            if (existsSync(targetPath) && /\.m?js$/.test(targetPath))
                pending.push({url: target, importer: name});
        }
    }
    assert.ok(external.size > 0, 'no parent-directory imports were found');
    for (const [name, importer] of external) {
        assert.ok(
            served.has(name),
            `settings_server.py does not serve /${name}, imported by ${importer}; `
                + 'the browser gets HTTP 404 and the page stays at "Loading settings…"',
        );
    }
});
