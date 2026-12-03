// Prints the undefined names in each JavaScript file given, as JSON:
//   node check.mjs before.js after.js  ->  {"before.js": ["app"], "after.js": ["app", "json"]}
// A file that does not parse maps to null (the syntax check reports that).
// ESLint only reads the code; nothing is executed.
import { readFile } from 'node:fs/promises'
import { basename, dirname } from 'node:path'
import { ESLint } from 'eslint'
import globals from 'globals'

const ENVIRONMENT = { ...globals.builtin, ...globals.node, ...globals.browser, ...globals.commonjs }

function sourceType(path, code) {
  if (path.endsWith('.mjs')) return 'module'
  if (path.endsWith('.cjs')) return 'commonjs'
  return /^\s*(import|export)\s/m.test(code) ? 'module' : 'commonjs'
}

async function undefinedNames(path) {
  const code = await readFile(path, 'utf8')
  const eslint = new ESLint({
    // Lint from the file's own folder: ESLint ignores files outside its cwd
    cwd: dirname(path),
    overrideConfigFile: true,
    overrideConfig: [{
      // Extensions must be listed: a bare '**/*' does not make ESLint lint a file
      files: ['**/*.js', '**/*.mjs', '**/*.cjs', '**/*.jsx'],
      languageOptions: {
        ecmaVersion: 'latest',
        sourceType: sourceType(path, code),
        globals: ENVIRONMENT,
        parserOptions: { ecmaFeatures: { jsx: path.endsWith('.jsx') } },
      },
      rules: { 'no-undef': 'error' },
    }],
  })
  const [result] = await eslint.lintText(code, { filePath: basename(path) })
  // A parse error, or a file ESLint skipped ("File ignored ..."): cannot tell
  if (result.messages.some((m) => m.fatal || m.ruleId === null)) return null
  return result.messages
    .filter((m) => m.ruleId === 'no-undef')
    .map((m) => /'(.+)' is not defined/.exec(m.message)?.[1])
    .filter(Boolean)
}

const out = {}
for (const path of process.argv.slice(2)) out[path] = await undefinedNames(path)
process.stdout.write(JSON.stringify(out))
