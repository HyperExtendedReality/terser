// Gemini CLI already runs on Node. Use it to locate Python without a shell.
const { spawn, spawnSync } = require('node:child_process');
const path = require('node:path');

const interpreters = process.platform === 'win32'
    ? [['python'], ['py', '-3'], ['python3']]
    : [['python3'], ['python']];
if (process.env.TERSER_PYTHON) interpreters.unshift([process.env.TERSER_PYTHON]);

const interpreter = interpreters.find(([command, ...args]) => {
    const probe = spawnSync(command, [...args, '-Es', '-c', 'import sys; sys.exit(sys.version_info < (3, 10))'], {
        stdio: 'ignore', windowsHide: true, timeout: 2500,
    });
    return probe.status === 0;
});

if (!interpreter) {
    console.error('Terser requires Python 3.10+ on PATH or in TERSER_PYTHON.');
    process.exit(1);
}

const [command, ...args] = interpreter;
const server = path.join(__dirname, '..', 'runtime', 'index_mcp.py');
const child = spawn(command, [...args, '-Es', '-X', 'utf8', server], { stdio: 'inherit', windowsHide: true });
for (const signal of ['SIGINT', 'SIGTERM']) process.once(signal, () => child.kill(signal));
child.once('error', error => {
    console.error(error.message);
    process.exitCode = 1;
});
child.once('exit', (code, signal) => { process.exitCode = code ?? (signal === 'SIGINT' ? 130 : 143); });
