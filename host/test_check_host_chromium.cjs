const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } = require('node:fs');
const { tmpdir } = require('node:os');
const { join } = require('node:path');
const { test } = require('node:test');

// Execute the image check's Node payload as a subprocess. The shell syntax check
// cannot detect a bad launch option or a failure reported as success.
const script = readFileSync(join(__dirname, 'check-host-chromium.sh'), 'utf8');
const payload = script.match(/<<'NODE'\n([\s\S]+)\nNODE\n$/);
assert.ok(payload, 'Expected the Chromium check to contain its Node script.');

const playwright = `
const assert = require('node:assert/strict');
const { join } = require('node:path');
const release = process.argv[2];
const mode = process.env.CINDY_CHROMIUM_SMOKE_TEST_MODE;

exports.chromium = {
    async launch(options) {
        assert.equal(options.executablePath, join(release, 'resources', 'chromium', 'chrome'));
        assert.equal(options.headless, true);
        assert.equal(options.chromiumSandbox, true);
        assert.ok(options.args.includes('--disable-setuid-sandbox'));
        assert.ok(!options.args.includes('--no-sandbox'));
        return {
            async newPage() {
                return {
                    setDefaultTimeout() {},
                    async goto(url) {
                        assert.equal(url, 'data:text/html,<p>ok</p>');
                    },
                    locator(selector) {
                        assert.equal(selector, 'p');
                        return {
                            async textContent() {
                                return mode === 'text' ? 'wrong' : 'ok';
                            },
                        };
                    },
                    async screenshot() {
                        return mode === 'screenshot' ? Buffer.alloc(0) : Buffer.of(1);
                    },
                };
            },
            async close() {
                console.error('Fixture browser closed.');
                if (mode === 'close') throw new Error('Fixture browser could not close.');
            },
        };
    },
};
`;

for (const [mode, name, failure] of [
    ['ok', 'requires a sandboxed render, screenshot and browser shutdown', null],
    ['text', 'fails and closes the browser when the content is wrong', /did not render the expected text/],
    ['screenshot', 'fails and closes the browser when the screenshot is empty', /empty screenshot/],
    ['close', 'fails when Chromium cannot close', /browser could not close/],
]) {
    test(name, t => {
        const release = mkdtempSync(join(tmpdir(), 'cindy-chromium-check-'));
        t.after(() => rmSync(release, { recursive: true, force: true }));
        const modulePath = join(release, 'node_modules', 'playwright-core');
        mkdirSync(modulePath, { recursive: true });
        writeFileSync(join(modulePath, 'index.js'), playwright);

        const chrome = join(release, 'resources', 'chromium', 'chrome');
        const result = spawnSync(process.execPath, ['-', release, chrome], {
            input: payload[1],
            encoding: 'utf8',
            env: { ...process.env, CINDY_CHROMIUM_SMOKE_TEST_MODE: mode },
            timeout: 5_000,
        });
        assert.ifError(result.error);
        assert.equal(result.status, failure ? 1 : 0, result.stderr);
        assert.match(result.stderr, /Fixture browser closed/);
        if (failure) {
            assert.match(result.stderr, failure);
            assert.equal(result.stdout, '');
        } else {
            assert.match(result.stdout, /sandboxed render verified \(screenshot: 1 bytes\)/);
        }
    });
}
