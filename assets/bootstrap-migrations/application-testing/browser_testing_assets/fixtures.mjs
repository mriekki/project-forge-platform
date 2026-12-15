// Test-owned host only. No existing development or Production endpoint.
import { test as base, expect } from '@playwright/test'
import { spawn, execFileSync } from 'node:child_process'
import { createServer } from 'node:http'
import { once } from 'node:events'
import { readFile, mkdtemp, rm, stat } from 'node:fs/promises'
import { readFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { resolve, join, extname, sep } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = fileURLToPath(new URL('../../', import.meta.url))
export const stack = JSON.parse(readFileSync(new URL('./stack.json', import.meta.url))).stack
const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css',
  '.svg': 'image/svg+xml', '.png': 'image/png', '.ico': 'image/x-icon', '.json': 'application/json' }

function cleanEnvironment(temp) {
  // Do not inherit application settings, credentials, connection strings,
  // proxy settings or a developer's application environment.
  const env = { PATH: process.env.PATH ?? '', HOME: temp, DOTNET_CLI_HOME: temp,
    TMPDIR: temp, CI: 'true', DOTNET_NOLOGO: '1' }
  if (process.env.DOTNET_ROOT) env.DOTNET_ROOT = process.env.DOTNET_ROOT
  return env
}

async function reactHost(temp) {
  const dist = join(temp, 'dist')
  // Actual application build, not a mock page or Vite dev-server attachment.
  execFileSync('npm', ['run', 'build', '--', '--outDir', dist], {
    cwd: join(root, 'web/app'), env: cleanEnvironment(temp), stdio: 'inherit', timeout: 120_000,
  })
  const server = createServer(async (req, res) => {
    try {
      if (req.method !== 'GET' && req.method !== 'HEAD') {
        res.writeHead(405).end()
        return
      }
      const url = new URL(req.url, 'http://127.0.0.1')
      if (url.pathname === '/__forge_test__/ping') {
        res.writeHead(200, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' })
        res.end(JSON.stringify({ value: 'synthetic fixture' }))
        return
      }
      const path = resolve(dist, '.' + decodeURIComponent(url.pathname === '/' ? '/index.html' : url.pathname))
      if (!path.startsWith(dist + sep) || !(await stat(path)).isFile()) {
        res.writeHead(404).end()
        return
      }
      res.writeHead(200, { 'Content-Type': mime[extname(path)] ?? 'application/octet-stream' })
      res.end(req.method === 'HEAD' ? undefined : await readFile(path))
    } catch {
      if (!res.headersSent) res.writeHead(404)
      res.end()
    }
  })
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  return { origin: 'http://127.0.0.1:' + server.address().port,
    stop: async () => {
      const closed = once(server, 'close')
      server.close()
      server.closeAllConnections()
      await closed
    } }
}

async function blazorHost(temp) {
  const publish = join(temp, 'publish')
  const env = cleanEnvironment(temp)
  // The ordinary SDK starter has no database. Never invoke local-serve,
  // Docker, existing app instances, or managed Auth startup.
  execFileSync('dotnet', ['publish', join(root, 'src/App.Web/App.Web.csproj'),
    '--no-restore', '-c', 'Release', '-o', publish], {
    cwd: root, env, stdio: 'inherit', timeout: 120_000,
  })
  // Only the disposable publish copy is changed; do not load app settings
  // or developer secrets from the source workspace.
  const { readdir } = await import('node:fs/promises')
  for (const name of await readdir(publish)) {
    if (/^appsettings(?:\..+)?\.json$/i.test(name)) await rm(join(publish, name))
  }
  const child = spawn('dotnet', [join(publish, 'App.Web.dll')], {
    cwd: publish, env: { ...env, ASPNETCORE_URLS: 'http://127.0.0.1:0',
      ASPNETCORE_ENVIRONMENT: 'Testing', DOTNET_ENVIRONMENT: 'Testing',
      ASPNETCORE_CONTENTROOT: publish, DOTNET_CONTENTROOT: publish,
      'Logging__LogLevel__Microsoft.Hosting.Lifetime': 'Information' },
    stdio: ['ignore', 'pipe', 'pipe'],
  })
  let output = ''
  const stop = async () => {
    if (child.exitCode !== null || child.signalCode !== null || !child.pid) return
    const exited = once(child, 'exit')
    child.kill('SIGTERM')
    const timer = setTimeout(() => child.kill('SIGKILL'), 5000)
    try { await exited } finally { clearTimeout(timer) }
  }
  try {
    const origin = await new Promise((resolveOrigin, reject) => {
      const timer = setTimeout(() => reject(new Error('Disposable Blazor host did not listen')), 30_000)
      const done = (fn, value) => { clearTimeout(timer); fn(value) }
      child.once('error', error => done(reject, error))
      child.once('exit', code => done(reject, new Error('Disposable Blazor host exited: ' + code)))
      const onData = data => {
        output = (output + data.toString()).slice(-16000)
        const match = output.match(/Now listening on:\s*(http:\/\/127\.0\.0\.1:\d+)/)
        if (match) done(resolveOrigin, match[1])
      }
      child.stdout.on('data', onData)
      child.stderr.on('data', onData)
    })
    return { origin, stop }
  } catch (error) {
    await stop()
    throw error
  }
}

export const test = base.extend({
  origin: [async ({}, use) => {
    const temp = await mkdtemp(join(tmpdir(), 'forge-browser-'))
    let host
    try {
      if (stack !== 'react' && stack !== 'blazor') throw new Error('Unknown browser test stack')
      host = await (stack === 'react' ? reactHost(temp) : blazorHost(temp))
      await use(host.origin)
    } finally {
      try { if (host) await host.stop() } finally { await rm(temp, { recursive: true, force: true }) }
    }
  }, { scope: 'worker', timeout: 180_000 }],
  context: async ({ context, origin }, use) => {
    // The starter never needs any external service or existing local endpoint.
    await context.route('**/*', route => new URL(route.request().url()).origin === origin
      ? route.continue() : route.abort('blockedbyclient'))
    await context.routeWebSocket('**/*', ws => {
      if (new URL(ws.url()).host === new URL(origin).host) ws.connectToServer()
      else ws.close()
    })
    await use(context)
  },
})

export { expect }
