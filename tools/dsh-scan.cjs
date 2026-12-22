// Inspect the installed DSH package without unpacking its ASAR.
// Run through the installed Electron executable with ELECTRON_RUN_AS_NODE=1.
const fs = require('node:fs');
const path = require('node:path');
const dsh = process.env.DSH_INSTALL_DIR;
const scope = path.dirname(dsh);
const wanted = process.argv.slice(2);
if (!wanted.length) {
  for (const name of fs.readdirSync(scope).sort()) {
    if (/computer|cua|mcp|tool/i.test(name)) {
      const manifest = path.join(scope, name, 'package.json');
      try {
        const json = JSON.parse(fs.readFileSync(manifest, 'utf8'));
        process.stdout.write(`${name}@${json.version}\n`);
      } catch {
        process.stdout.write(`${name} [no manifest]\n`);
      }
    }
  }
  process.exit(0);
}
for (const rel of wanted) {
  const target = path.join(scope, rel);
  const stat = fs.statSync(target);
  if (stat.isDirectory()) {
    for (const name of fs.readdirSync(target).slice(0, 200)) {
      process.stdout.write(`${rel}/${name}\n`);
    }
  } else {
    process.stdout.write(fs.readFileSync(target, 'utf8'));
  }
}
