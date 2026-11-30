// 悬浮子菜单：父项悬停展开、安全三角移动、边缘抖动不误关。
// 依赖 Playwright Chromium；由 Windows CI 的 e2e 步骤执行。
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, extname, resolve, sep } from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium } from 'playwright'

const dist = resolve(dirname(fileURLToPath(import.meta.url)), '../dist')
const origin = 'http://submenu.test'
const types = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.png': 'image/png', '.svg': 'image/svg+xml', '.woff2': 'font/woff2' }
const browser = await chromium.launch({
  ...(process.env.CHROMIUM ? { executablePath: process.env.CHROMIUM } : {}),
  args: ['--no-sandbox'],
})
const context = await browser.newContext({ viewport: { width: 1440, height: 860 } })
const errors = []
await context.route(`${origin}/**`, async (route) => {
  const pathname = decodeURIComponent(new URL(route.request().url()).pathname)
  const file = resolve(dist, `.${pathname === '/' ? '/index.html' : pathname}`)
  assert.ok(file.startsWith(`${dist}${sep}`), 'asset stays inside dist')
  await route.fulfill({ body: readFileSync(file), contentType: types[extname(file)] || 'application/octet-stream' })
})

const child = (name) => ({
  path: `saves/${name}`, name, kind: 'dir', files: 2, bytes: 2048,
  checked: true, strategy: '', inherited: '替换重名',
  strategies: ['完全匹配', '替换重名'],
})
const row = {
  name: 'saves', title: '存档', current: '替换重名',
  strategies: ['完全匹配', '替换重名'], excluded: false, isFile: false,
  subs: [child('WorldA'), child('WorldB')],
}
const dev = {
  phase: 'idle', pending: null, mode: 'instance',
  instance: { root: '/demo', name: 'Demo', minecraft: '1.20.1', loader: 'fabric', loaderVersion: '0.15.0', totals: { files: 4, bytes: 4096, candidates: 0 }, rows: [] },
  ruleOptions: [], specials: [], hasCfKey: false, cfKeySource: 'off', source: null,
  name: 'Demo', version: '1', files: 4, strategies: [row], changelog: '',
  options: {}, outPath: '', error: null, progress: {},
}
const state = { version: 'test', role: 'developer', pack: null, recent: [], settings: { window_anim: 0 }, busy: false, job: null, dev }
await context.addInitScript(({ state }) => {
  window.pywebview = { platform: 'test', api: { invoke(method) {
    if (method === 'app.bootstrap') return Promise.resolve({ ok: true, data: state })
    if (method === 'window.expand') return Promise.resolve({ ok: true, data: { expanding: false } })
    return Promise.resolve({ ok: true, data: {} })
  } } }
}, { state })

const page = await context.newPage()
page.on('pageerror', (error) => errors.push(String(error)))
await page.goto(`${origin}/index.html`)
await page.waitForSelector('aside')
const rowLocator = page.locator('[data-scope-row="saves"]')
await rowLocator.waitFor()
const box = await rowLocator.boundingBox()
assert.ok(box)
await page.mouse.move(box.x + 50, box.y + 10)
await page.waitForTimeout(220)
const layer = page.locator('[data-kind="sub"]')
await layer.waitFor()
assert.equal(await layer.isVisible(), true, 'hover opens submenu')

const rects = await page.evaluate(() => {
  const a = document.querySelector('[data-scope-row="saves"] button[aria-label="saves"]')?.getBoundingClientRect()
  const f = document.querySelector('[data-kind="sub"]')?.getBoundingClientRect()
  return {
    a: a && { left: a.left, top: a.top, right: a.right, bottom: a.bottom },
    f: f && { left: f.left, top: f.top, right: f.right, bottom: f.bottom },
  }
})
const a = rects.a, f = rects.f
assert.ok(a && f)
const toRight = (f.left + f.right) / 2 >= (a.left + a.right) / 2
const sx = toRight ? a.right : a.left
const bx = toRight ? f.left : f.right
const sy = (a.top + a.bottom) / 2
const target = { x: (sx + bx) / 2, y: (sy + (f.top + f.bottom) / 2) / 2 }

await page.mouse.move((a.left + a.right) / 2, sy)
await page.mouse.move(target.x, target.y, { steps: 6 })
await page.waitForTimeout(520)
assert.equal(await layer.isVisible(), true, 'safe triangle keeps submenu open')

// 边缘轻微抖动：少于 220ms 的离开不能被当成真正移出。
const jitterX = toRight ? f.left - 18 : f.right + 18
const jitterY = f.top - 8
await page.mouse.move(jitterX, jitterY, { steps: 3 })
await page.waitForTimeout(80)
await page.mouse.move(target.x, target.y, { steps: 3 })
await page.waitForTimeout(300)
assert.equal(await layer.isVisible(), true, 'short jitter does not close submenu')

await page.mouse.move(5, 5, { steps: 6 })
await page.waitForTimeout(900)
assert.equal(await layer.isVisible(), false, 'outside corridor closes submenu')
assert.deepEqual(errors, [], 'no browser errors')
await browser.close()
console.log('PASS submenu hover safe triangle')
