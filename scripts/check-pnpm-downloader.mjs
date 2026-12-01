// Inspect get-pnpm's static dependencies without importing or evaluating it.
// Use Node's own package/exports resolver and bundled JavaScript parser.
import fs from 'node:fs'
import { createRequire, isBuiltin } from 'node:module'
import path from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { SourceTextModule, SyntheticModule } from 'node:vm'

const require = createRequire(import.meta.url)
const { parse } = require('internal/deps/acorn/acorn/dist/acorn')
const walk = require('internal/deps/acorn/acorn-walk/dist/walk')

function syntaxTree(source) {
  const options = { ecmaVersion: 'latest', allowHashBang: true }
  try {
    return parse(source, { ...options, sourceType: 'module' })
  } catch {
    return parse(source, { ...options, sourceType: 'script', allowReturnOutsideFunction: true })
  }
}

function requiredExports(launcher) {
  // Older wrappers construct the download options themselves. Follow the
  // bindings the selected wrapper takes from its dynamic get-pnpm import.
  const names = new Set(['downloadPnpmExecutable'])
  walk.simple(syntaxTree(fs.readFileSync(launcher, 'utf8')), {
    VariableDeclarator({ id, init }) {
      if (id.type !== 'ObjectPattern' || init?.type !== 'AwaitExpression') return
      const keys = id.properties.map(prop => prop.key?.name ?? prop.key?.value)
      if (keys.includes('downloadPnpmExecutable')) {
        for (const key of keys) if (typeof key === 'string') names.add(key)
      }
    },
  })
  return names
}

function dependencies(tree, url, importedNames) {
  const files = []
  for (const statement of tree.body) {
    if (!statement.source) continue
    const target = import.meta.resolve(statement.source.value, url)
    files.push(target)
    // Builtins, JSON and CommonJS serve as opaque leaves for ESM linking.
    // Their named values can only be obtained by executing the module.
    if (!importedNames.has(target)) importedNames.set(target, new Set(['default']))
    for (const binding of statement.specifiers ?? []) {
      const name = binding.imported ?? binding.local
      if (name) importedNames.get(target).add(name.name ?? name.value)
    }
  }
  const localRequire = createRequire(url)
  walk.simple(tree, {
    CallExpression({ callee, arguments: args }) {
      if (callee.type !== 'Identifier' || callee.name !== 'require' || args.length !== 1) return
      const specifier = args[0].value
      if (typeof specifier === 'string' && !isBuiltin(specifier)) {
        files.push(pathToFileURL(localRequire.resolve(specifier)).href)
      }
    },
  }, {
    ...walk.base,
    // A conditional, guarded or lazy CommonJS require can be optional.
    Function() {}, IfStatement() {}, TryStatement() {}, SwitchStatement() {},
    ConditionalExpression() {}, LogicalExpression() {},
  })
  return files
}

try {
  const entry = pathToFileURL(process.argv[2]).href
  const library = new URL('./', entry).href
  const pending = [entry]
  const modules = new Map()
  const importedNames = new Map()
  const seen = new Set()
  while (pending.length) {
    const url = pending.pop()
    if (isBuiltin(url)) continue
    const file = fs.realpathSync(fileURLToPath(url))
    if (seen.has(file)) continue
    seen.add(file)
    if (!fs.statSync(file).isFile()) throw new Error('Expected a file')
    if (path.extname(file) === '.node') {
      fs.accessSync(file, fs.constants.R_OK)
      continue
    }
    const source = fs.readFileSync(file, 'utf8')
    if (!source.trim()) throw new Error('Empty module')
    if (path.extname(file) === '.json') {
      JSON.parse(source)
      continue
    }
    const tree = syntaxTree(source)
    const realUrl = pathToFileURL(file).href
    // get-pnpm publishes ES modules. Keep its files in the link graph even
    // when a partial restore left a module with none of its original exports.
    const ownLibrary = realUrl.startsWith(library) && !realUrl.slice(library.length).split('/').includes('node_modules')
    if (path.extname(file) === '.mjs' || (ownLibrary && path.extname(file) === '.js')
        || tree.body.some(node => /^(Import|Export)/.test(node.type))) {
      modules.set(realUrl, new SourceTextModule(source, { identifier: realUrl }))
    }
    pending.push(...dependencies(tree, realUrl, importedNames))
  }
  // link() validates real ESM bindings, including alias and star re-exports.
  // No module is evaluated, including the synthetic leaves.
  const root = modules.get(entry)
  await root.link((specifier, parent) => {
    const target = import.meta.resolve(specifier, parent.identifier)
    if (!modules.has(target)) modules.set(target, new SyntheticModule([...importedNames.get(target)], () => {}))
    return modules.get(target)
  })
  const available = Reflect.ownKeys(root.namespace)
  for (const name of requiredExports(process.argv[3])) {
    if (!available.includes(name)) throw new Error(`Missing downloader export ${name}`)
  }
} catch {
  process.exitCode = 1
}
