// 巨大变更列表的首帧成本回归：默认不铺开几千行。
// 依赖 Playwright Chromium；与 motion/submenu 测试一起在 CI 里跑。
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, extname, resolve, sep } from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium } from 'playwright'

const dist = resolve(dirname(fileURLToPath(import.meta.url)), '../dist')
const origin = 'http://tree.test'
const types = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.png': 'image/png', '.svg': 'image/svg+xml', '.woff2': 'font/woff2' }
const browser = await chromium.launch({
  ...(process.env.CHROMIUM ? { executablePath: process.env.CHROMIUM } : {}),
  args: ['--no-sandbox'],
})
const context = await browser.newContext({ viewport: { width: 1440, height: 860 } })
await context.route(`${origin}/**`, async (route) => {
  const p = decodeURIComponent(new URL(route.request().url()).pathname)
  const file = resolve(dist, `.${p === '/' ? '/index.html' : p}`)
  assert.ok(file.startsWith(`${dist}${sep}`), 'asset stays inside dist')
  await route.fulfill({ body: readFileSync(file), contentType: types[extname(file)] || 'application/octet-stream' })
})

const N = 5000
const items = Array.from({ length: N }, (_, i) => ({ path: `mods/f${i}.jar`, kind: 'modified' }))
const flow = {
  phase: 'idle', update: { path: '/tmp/u.eapack', name: 'u.eapack' }, strategies: [],
  groups: [{ top: 'mods', items, counts: { added: 0, modified: N, deleted: 0 }, skipped: 0, smartExcluded: 0 }],
  counts: { added: 0, modified: N, deleted: 0 }, changeCounts: { mods: N },
  tasks: 0, done: 0, pending: [], report: null, error: null, changelog: false,
}
const state = { version: 't', role: 'player', pack: { path: '/p', name: 'P', fileCount: 1 }, recent: [], settings: { window_anim: 0 }, busy: false, job: null, flow }
await context.addInitScript(({ state }) => {
  window.pywebview = { platform: 'test', api: { invoke(m) {
    if (m === 'app.bootstrap') return Promise.resolve({ ok: true, data: state })
    if (m === 'window.expand') return Promise.resolve({ ok: true, data: { expanding: false } })
    return Promise.resolve({ ok: true, data: state })
  } } }
}, { state })

const page = await context.newPage()
const errors = []
page.on('pageerror', (e) => errors.push(String(e)))
await page.goto(`${origin}/index.html`)
await page.waitForSelector('aside')

const first = await page.evaluate(async (s) => {
  const t0 = performance.now()
  window.__PE.push([{ type: 'state', data: s }])
  await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)))
  return { ms: performance.now() - t0, nodes: document.querySelectorAll('*').length }
}, state)
console.log('first paint', first)
assert.ok(first.nodes < 1500, `大列表首帧节点数应受控，实际 ${first.nodes}`)
assert.ok(first.ms < 600, `大列表首帧耗时应受控，实际 ${first.ms.toFixed(0)}ms`)

// 默认收起：大分组不直接铺开
assert.equal(await page.locator('[data-change-item]').count() < 100, true, '默认不渲染上千行')

// 展开分组后按上限截断，并提供"展开其余"
await page.locator('[data-change-group="mods"]').click()
await page.waitForTimeout(300)
const shown = await page.locator('[data-change-item]').count()
assert.ok(shown > 0 && shown <= 320, `单组最多渲染 300 行，实际 ${shown}`)
assert.equal(await page.getByRole('button', { name: /展开其余/ }).count(), 1, '有展开其余入口')

assert.deepEqual(errors, [], 'no page errors')
await browser.close()
console.log('PASS big change list stays fast')
