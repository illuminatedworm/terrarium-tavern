import fs from 'node:fs';
import path from 'node:path';
// Build output is disposable; remove stale hashed bundles before copying.
const root = fs.realpathSync('.');
const output = path.resolve(root, 'src/tavern/static/web');
if (!fs.realpathSync(path.dirname(output)).startsWith(root + path.sep)
    || (fs.existsSync(output) && !fs.realpathSync(output).startsWith(root + path.sep))) {
  throw new Error('Generated web directory must remain inside the project');
}
fs.rmSync(output, {recursive: true, force: true});
fs.cpSync('dist','src/tavern/static/web',{recursive:true});
fs.mkdirSync('src/tavern/static/licenses',{recursive:true});
fs.copyFileSync('vendor/mvu/LICENSE','src/tavern/static/licenses/MagVarUpdate.txt');
fs.cpSync('LICENSE','src/tavern/static/licenses',{recursive:true});

// Portable and Android builds ship the bundled code without node_modules.
// Keep each distinct upstream notice once, with all its package versions.
const { packages } = JSON.parse(fs.readFileSync('package-lock.json', 'utf8'));
const notices = new Map();
const modules = fs.realpathSync('node_modules') + path.sep;
for (const [dir, info] of Object.entries(packages)) {
  if (!dir || info.dev || (info.optional && !fs.existsSync(dir))) continue;
  const source = fs.realpathSync(dir);
  if (!source.startsWith(modules)) throw new Error(`Dependency outside node_modules: ${dir}`);
  const pkg = JSON.parse(fs.readFileSync(path.join(source, 'package.json'), 'utf8'));
  if (pkg.version !== info.version) throw new Error(`Dependency version mismatch: ${dir}`);
  const files = fs.readdirSync(source).filter((name) => /^(licen[cs]e|copying|notice)\b/i.test(name));
  // These packages put their notices in source headers.
  if (pkg.name === 'javascript-natural-sort') files.push('naturalSort.js');
  if (pkg.name === 'seedrandom') files.push('seedrandom.js', 'lib/alea.js');
  for (const file of files.sort()) {
    const real = fs.realpathSync(path.join(source, file));
    if (!real.startsWith(source + path.sep)) throw new Error(`Invalid license path: ${dir}/${file}`);
    let text = fs.readFileSync(real, 'utf8');
    if (file.endsWith('.js')) {
      text = text.match(/^(?:\/\*[\s\S]*?\*\/|(?:\/\/[^\n]*\n(?:\r?\n)*)+)/)?.[0];
      if (!text?.includes('MIT') && !text?.includes('Permission is hereby granted'))
        throw new Error(`Missing license header: ${dir}/${file}`);
    }
    if (!notices.has(text)) notices.set(text, new Set());
    notices.get(text).add(`${pkg.name}@${pkg.version} (${file})`);
  }
}
fs.writeFileSync(
  'src/tavern/static/licenses/Frontend.txt',
  [...notices].map(([text, names]) => [...names].join('\n') + '\n\n' + text).join('\n\n'),
);
