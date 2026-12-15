/**
 * e2e/harness.ts — 页面内端到端驱动（只有 ?e2e=1 才会被动态 import）
 * ------------------------------------------------------------------
 * 为什么驱动搬到页面里：老做法是 Python 后台线程反复 `window.evaluate_js` 点按钮。
 * pywebview 的 evaluate_js 是"跨线程同步 Invoke + 无超时的 semaphore.acquire"，
 * 而 js_api 的返回值又是用 evaluate_js 送回页面的（webview/util.py:264）；驱动线程
 * 和页面自己的桥调用互相等，一旦卡住连看门狗线程都跑不了（CI 里 900 秒零输出）。
 * 现在：页面自己跑完整个场景，后端只通过 `api.invoke` 干活，结果用
 * `api.e2e_report` 回传一次。Python 侧不再从别的线程碰 WebView。
 *
 * 覆盖范围与 `scripts/dev/e2e_ui.mjs` 一一对应（同一批断言，别只改一边）：
 *   渲染 / 定位整合包 / 导入更新包 / 比对与计数 / 策略胶囊（跳过重名↔完全匹配）
 *   重新扫描 / 折叠区（无需更新、已禁用）/ 更新日志抽屉 / 首选项（含「界面」）
 *   白名单读写与清洗 / 数据库位置 / 应用 + 磁盘核对 / 开发者导入-选项-导出
 *   真下载（含 5MiB 分片）/ 进度与槽位 / 关闭守卫 / 中止 / 续传
 *
 * 两个刻意的差异（和原来一样，不是缩水）：
 *   · 文件选择：真机会弹原生对话框，无人值守点不了；这里只把
 *     `api.pick_path` 换成排队返回，点"定位整合包 / STEP 2 / 位置…"依旧是真按钮。
 *   · 磁盘：页面没有文件系统，只读断言走 `e2e.fs` 探针（只读、只允许夹具目录）。
 *     导出的 .eapack 内容由 Python runner 复核（只有它读得懂）。
 */

import { whenReady } from '@/bridge'
import type { InvokeResult } from '@/bridge'
import type { DevSnapshot, FlowSnapshot } from '@/bridge/protocol'

/* ------------------------------------------------------------------ */
/* 类型                                                                */
/* ------------------------------------------------------------------ */

interface FsItem {
  path: string
  exists: boolean
  isDir?: boolean
  size?: number
  text?: string
  sha256?: string
}

interface Step {
  name: string
  ok: boolean
  detail: string
}

interface BasicFixture {
  pack: string
  update: string
  zip?: string
}

interface DownloadFixture {
  pack: string
  update: string
  abortPack: string
  abortUpdate: string
  files: { name: string; path: string; size: number; sha256: string }[]
  abortFile: { name: string; path: string; size?: number; sha256: string }
}

interface E2eConfig {
  work: string
  suite?: 'basic' | 'download' | 'all'
  budget_ms?: number
  basic?: BasicFixture
  download?: DownloadFixture
}

type BridgeApi = NonNullable<Window['pywebview']>['api']

/* ------------------------------------------------------------------ */
/* 报告状态                                                            */
/* ------------------------------------------------------------------ */

const steps: Step[] = []
const artifacts: Record<string, unknown> = {}
const consoleErrors: string[] = []

let currentAction = '（还没开始）'
let reportError = ''
let suiteName = ''
let startedAt = Date.now()
let finishing = false
let finished = false

/** 给外面的调试工具看的一点点状态（本地 Playwright 靠它快速判断"没救了"）。 */
interface E2eStatus {
  fatal: string
  steps: number
  done: boolean
}

function statusBox(): E2eStatus {
  const host = window as unknown as { __pe_e2e?: E2eStatus }
  if (!host.__pe_e2e) host.__pe_e2e = { fatal: '', steps: 0, done: false }
  return host.__pe_e2e
}

function mark(label: string): void {
  currentAction = label
}

function check(ok: boolean, name: string, detail = ''): boolean {
  steps.push({ name, ok: Boolean(ok), detail: ok ? '' : String(detail).slice(0, 800) })
  statusBox().steps = steps.length
  // 每步都往磁盘落一行：真卡死时 CI 里能看出卡在哪（不 await，坏掉也不影响流程）
  try {
    void (window as unknown as {
      pywebview?: { api?: { invoke?: (m: string, p: unknown) => Promise<unknown> } }
    }).pywebview?.api?.invoke?.('e2e.step', { name, ok: Boolean(ok) })
  } catch {
    /* 忽略：只是诊断信息 */
  }
  return Boolean(ok)
}

/** 断言 + 中断：后面的步骤依赖这个前提时用它（等价老驱动的 step）。 */
function need(ok: boolean, name: string, detail = ''): void {
  if (!check(ok, name, detail)) {
    throw new Error(`${name}${detail ? `：${detail}` : ''}`)
  }
}

/* ------------------------------------------------------------------ */
/* 基础工具                                                            */
/* ------------------------------------------------------------------ */

const sleep = (ms: number) => new Promise<void>((r) => window.setTimeout(r, ms))
const squeeze = (s: string) => s.replace(/\s+/g, ' ').trim()
const squash = (s: string) => s.replace(/\s+/g, '').trim()
/** Windows 上 write_text 会把 \n 落成 \r\n，比较前统一 */
const normText = (t?: string) => (t ?? '').replace(/\r\n/g, '\n')
const escapeRe = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
const baseName = (p: string) => p.split(/[\\/]/).pop() ?? p
const pathKey = (p: string) => p.replace(/\\/g, '/').toLowerCase()

/** 页面里没有 node:path：按 base 的分隔符拼，Windows 上必须还是反斜杠 */
function joinPath(base: string, rel: string): string {
  const sep = base.includes('\\') && !base.includes('/') ? '\\' : '/'
  const head = base.replace(/[\\/]+$/, '')
  const tail = rel.replace(/^[\\/]+/, '').replace(/[\\/]/g, sep)
  return `${head}${sep}${tail}`
}

const bodyText = () => document.body.innerText
const allButtons = () => Array.from(document.querySelectorAll<HTMLButtonElement>('button'))
const isShown = (el: Element) => el.getClientRects().length > 0

async function waitFor<T>(
  fn: () => T | Promise<T | null | undefined | false>,
  timeout: number,
  interval = 100,
): Promise<T | null> {
  const end = Date.now() + timeout
  while (Date.now() < end) {
    let value: T | null | undefined | false = null
    try {
      value = await fn()
    } catch {
      value = null
    }
    if (value) return value
    await sleep(interval)
  }
  return null
}

async function waitText(re: RegExp, timeout = 20000): Promise<boolean> {
  return (await waitFor(() => re.test(bodyText()), timeout)) !== null
}

async function waitNoText(re: RegExp, timeout = 10000): Promise<boolean> {
  const end = Date.now() + timeout
  while (Date.now() < end) {
    if (!re.test(bodyText())) return true
    await sleep(100)
  }
  return false
}

/* ---------------- 点击 ---------------- */

function findButton(label: string, exact = false): HTMLButtonElement | null {
  const want = squeeze(label)
  for (const btn of allButtons()) {
    if (!isShown(btn)) continue
    const text = squeeze(btn.innerText || '')
    const aria = squeeze(btn.getAttribute('aria-label') || '')
    if (exact ? (text === want || aria === want)
      : (text.includes(want) || aria.includes(want))) return btn
  }
  return null
}

async function clickText(
  label: string,
  opts: { exact?: boolean; timeout?: number } = {},
): Promise<void> {
  mark(`点击「${label}」`)
  const btn = await waitFor(() => findButton(label, opts.exact ?? false),
    opts.timeout ?? 15000, 80)
  if (!btn) throw new Error(`点不到按钮：${label}`)
  btn.click()
  await sleep(90)
}

/** 工作区拖入区（STEP 1 = 整合包，STEP 2 = 更新包） */
const clickStep = (step: string) => clickText(step, { timeout: 15000 })

function buttonLabels(): string[] {
  return allButtons().filter(isShown).map((b) => squeeze(b.innerText || ''))
}

const countRows = (name: string) => buttonLabels().filter((t) => t === name).length

async function waitRow(name: string, timeout = 20000): Promise<void> {
  mark(`等行「${name}」`)
  const hit = await waitFor(() => countRows(name) > 0, timeout, 80)
  if (!hit) throw new Error(`等不到行：${name}`)
}

async function clickRowName(name: string): Promise<void> {
  mark(`点行「${name}」`)
  const btn = allButtons().find((b) => squash(b.innerText || '') === name)
  if (!btn) throw new Error(`点不到行：${name}`)
  btn.click()
  await sleep(90)
}

async function clickRowChip(name: string, chip: string): Promise<void> {
  mark(`点胶囊「${name} / ${chip}」`)
  const rows = allButtons().filter((b) => squash(b.innerText || '') === name)
  for (const nameBtn of rows) {
    const row = nameBtn.parentElement
    if (!row) continue
    const target = Array.from(row.querySelectorAll<HTMLButtonElement>('button'))
      .find((b) => squeeze(b.innerText || '') === chip)
    if (target) {
      target.click()
      await sleep(90)
      return
    }
  }
  throw new Error(`点不到胶囊：${name} / ${chip}`)
}

/* ---------------- 抽屉 / 输入 ---------------- */

const dialogs = () => Array.from(document.querySelectorAll<HTMLElement>('[role="dialog"]'))
const dialogCount = () => dialogs().length
const lastDialogText = () => dialogs().at(-1)?.innerText ?? ''

function namedDialog(name: string): HTMLElement | null {
  return dialogs().find((dialog) => {
    if (!isShown(dialog)) return false
    const labelledBy = (dialog.getAttribute('aria-labelledby') ?? '').split(/\s+/)
    const title = labelledBy.map((id) => document.getElementById(id)?.textContent ?? '').join(' ')
    return squeeze(dialog.getAttribute('aria-label') || title) === name
  }) ?? null
}

/** 确认/续传成功会自动打开更新日志；先验证正文并关闭，才能操作下载控件。 */
async function closeStartedChangelog(version: string, label: string): Promise<void> {
  mark(`${label}：等自动更新日志`)
  const dialog = await waitFor(() => namedDialog('更新日志'), 15000)
  need(!!dialog, `${label}自动打开更新日志`)
  const text = await waitFor(() => {
    const current = namedDialog('更新日志')?.innerText ?? ''
    return current.includes(version) ? current : null
  }, 15000)
  need(!!text, `${label}更新日志显示版本 ${version}`, dialog?.innerText ?? '')
  check((text ?? '').includes('关闭此窗口后，更新会继续进行'),
    `${label}更新日志说明后台继续更新`, text ?? '')
  const close = dialog?.querySelector<HTMLButtonElement>('footer button')
  need(!!close && squeeze(close.innerText) === '关闭', `${label}更新日志有关闭按钮`)
  close?.click()
  need(!!(await waitFor(() => !namedDialog('更新日志'), 10000)), `${label}更新日志已关闭`)
}

const scopeRow = (name: string) =>
  Array.from(document.querySelectorAll<HTMLElement>('[data-scope-row]'))
    .find((row) => row.getAttribute('data-scope-row') === name) ?? null
const scopeChild = (path: string) =>
  Array.from(document.querySelectorAll<HTMLElement>('[data-scope-child]'))
    .find((row) => row.getAttribute('data-scope-child') === path) ?? null

async function pressEsc(): Promise<void> {
  window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
  await sleep(250)
}

/** React 受控输入：必须走原型上的 setter，直接赋值它不认 */
function setInput(selector: string, value: string): void {
  const el = document.querySelector<HTMLTextAreaElement | HTMLInputElement>(selector)
  if (!el) throw new Error(`找不到输入框：${selector}`)
  const proto = el.tagName === 'TEXTAREA'
    ? window.HTMLTextAreaElement.prototype
    : window.HTMLInputElement.prototype
  const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set
  if (!setter) throw new Error(`无法写输入框：${selector}`)
  setter.call(el, value)
  el.dispatchEvent(new Event('input', { bubbles: true }))
}

/* ---------------- 进度条 / 槽位 ---------------- */

function barPct(): number | null {
  const btn = document.querySelector<HTMLButtonElement>('button[title="点击查看并行槽位"]')
  if (!btn) return null
  const widths = Array.from(btn.querySelectorAll<HTMLElement>('span'))
    .map((s) => parseFloat(s.style.width || ''))
    .filter((n) => Number.isFinite(n))
  return widths.length ? Math.max(...widths) : null
}

function slotBusy(): string[] {
  return Array.from(document.querySelectorAll<HTMLElement>('[data-idle]'))
    .filter((row) => row.getAttribute('data-idle') === 'false')
    .map((row) => squeeze(row.innerText || ''))
}

function openSlots(): void {
  const bar = document.querySelector<HTMLButtonElement>('button[title="点击查看并行槽位"]')
  bar?.click()
}

async function dismissDialog(): Promise<void> {
  const btn = await waitFor(() => findButton('好', true), 3000, 100)
  if (btn) btn.click()
  await sleep(120)
}

/* ------------------------------------------------------------------ */
/* 桥                                                                  */
/* ------------------------------------------------------------------ */

const bridge = (): BridgeApi | undefined => window.pywebview?.api

function withTimeout<T>(p: Promise<T>, ms: number, message: string): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const timer = window.setTimeout(() => reject(new Error(message)), ms)
    p.then(
      (v) => { window.clearTimeout(timer); resolve(v) },
      (e) => { window.clearTimeout(timer); reject(e) },
    )
  })
}

/** 桥调用一律带超时：桥那头就算卡住，这里也要能报出来 */
function bridgeInvoke(
  method: string,
  params: Record<string, unknown> = {},
  timeout = 120000,
): Promise<InvokeResult> {
  const api = bridge()
  if (!api) return Promise.reject(new Error('桌面桥接尚未就绪'))
  return withTimeout(api.invoke(method, params), timeout, `桥调用超时：${method}`)
}

async function call<T>(
  method: string,
  params: Record<string, unknown>,
  label: string,
): Promise<T | null> {
  mark(label)
  const res = await bridgeInvoke(method, params, 180000)
  if (res && res.ok === true) {
    check(true, label)
    return res.data as T
  }
  check(false, label, JSON.stringify((res as { error?: unknown } | null)?.error ?? ''))
  return null
}

async function waitScanDone(timeout = 180000): Promise<FlowSnapshot | null> {
  // 扫描完成的判据：phase 回到 idle 且策略表已经有行（策略来自 diff）。
  // 只看界面出现「变更内容」是不行的——那张卡片在扫描开始前就存在。
  const end = Date.now() + timeout
  let last: FlowSnapshot | null = null
  while (Date.now() < end) {
    const snap = await flowSnap()
    if (snap) {
      last = snap
      const phase = String((snap as { phase?: string }).phase ?? '')
      const rows = (snap as { strategies?: unknown[] }).strategies
      const hasRows = Array.isArray(rows) ? rows.length > 0 : false
      if (phase === 'idle' && hasRows) return snap
      if (phase === 'done') return snap
    }
    await sleep(250)
  }
  return last
}

async function flowSnap(): Promise<FlowSnapshot | null> {
  const res = await bridgeInvoke('flow.state', {}, 30000)
  return res && res.ok === true ? (res.data as FlowSnapshot) : null
}

interface AppSnapshot {
  pack?: { name?: string; path?: string }
  dev?: DevSnapshot
}

async function appSnap(): Promise<AppSnapshot | null> {
  const res = await bridgeInvoke('app.state', {}, 30000)
  return res && res.ok === true ? (res.data as AppSnapshot) : null
}

async function devSnap(): Promise<DevSnapshot | null> {
  return (await appSnap())?.dev ?? null
}

async function probe(
  paths: string[],
  opts: { text?: boolean; sha256?: boolean } = {},
): Promise<Record<string, FsItem>> {
  const res = await bridgeInvoke('e2e.fs', { paths, ...opts }, 60000)
  if (!res || res.ok !== true) {
    throw new Error(`e2e.fs 失败：${JSON.stringify((res as { error?: unknown } | null)?.error)}`)
  }
  return (res.data as { files: Record<string, FsItem> }).files
}

/* ---------------- 文件选择替身 ---------------- */

let picks: string[] = []

function setPicks(paths: string[]): void {
  picks = paths.slice()
}

function installPickStub(): void {
  const api = bridge()
  if (!api) return
  api.pick_path = async () => {
    const path = picks.length ? picks.shift() ?? '' : ''
    return { ok: true, data: { path } }
  }
}

/* ------------------------------------------------------------------ */
/* 报告                                                                */
/* ------------------------------------------------------------------ */

function trapErrors(): void {
  window.addEventListener('error', (e) => {
    consoleErrors.push(String(e.message || e.error || e))
  })
  window.addEventListener('unhandledrejection', (e) => {
    consoleErrors.push(`unhandledrejection: ${String((e as PromiseRejectionEvent).reason)}`)
  })
  const original = console.error.bind(console)
  console.error = (...args: unknown[]) => {
    consoleErrors.push(args.map(String).join(' '))
    original(...args)
  }
}

async function finish(): Promise<void> {
  if (finishing) return
  finishing = true
  try {
    const errors = consoleErrors.filter((e) => !/ERR_ABORTED|net::ERR/.test(e))
    const crash = window.__pe_crash
    if (crash) errors.push(`UI 崩溃：${crash.stack}`)
    check(errors.length === 0, '无控制台错误', errors.join(' | ').slice(0, 1200))
    const payload = {
      ok: steps.length > 0 && !reportError && steps.every((s) => s.ok),
      steps,
      artifacts,
      error: reportError,
      suite: suiteName,
      ms: Date.now() - startedAt,
    }
    let res: unknown = null
    try {
      // 走 invoke（和前面上百次桥调用同一条路），比直接调 js_api 方法可靠
      res = await bridgeInvoke('e2e.report', payload as unknown as Record<string, unknown>, 15000)
    } catch (err) {
      statusBox().fatal = `回传报告失败：${String(err)}`
      console.log(`[e2e] ${statusBox().fatal}`)
    }
    const accepted = res as { ok?: boolean; error?: { message?: string } } | null
    if (accepted && accepted.ok === false) {
      statusBox().fatal = `报告被拒绝：${accepted.error?.message ?? ''}`
      console.log(`[e2e] ${statusBox().fatal}`)
    }
  } finally {
    finished = true
    statusBox().done = true
  }
}

/** 整体保险丝：任何一步卡住都要有报告，绝不允许"等到外面杀进程" */
function armHardStop(ms: number): void {
  window.setTimeout(() => {
    if (finished) return
    reportError = `harness 整体超时（${Math.round(ms / 1000)}s），最后一步：${currentAction}`
    void finish()
  }, ms)
}

/* ------------------------------------------------------------------ */
/* 场景一：基本流程（对应 e2e_ui.mjs basicSuite）                        */
/* ------------------------------------------------------------------ */

async function basicSuite(fx: BasicFixture, work: string): Promise<void> {
  const pack = fx.pack
  const update = fx.update

  // ---- 0. 渲染 ----
  mark('等界面渲染')
  const shell = await waitFor(() => document.querySelector('aside'), 30000)
  need(!!shell, '界面渲染')

  // ---- 1. 定位整合包（侧栏"选择"→ 桥的 pick_path）----
  setPicks([pack])
  await clickText('定位整合包')
  need(await waitText(new RegExp(escapeRe(baseName(pack)))), '定位整合包', pack)
  const appState = await appSnap()
  const packAfter = appState?.pack
  // 后端会把路径落成真正的实例根：只要求"认到了这个包"（名字对、路径含目录名）
  check(packAfter?.name === 'E2EPack' && pathKey(packAfter?.path ?? '').includes('e2epack'),
    '整合包信息显示', `${JSON.stringify(packAfter)} expected=${pack}`)

  // ---- 2. 导入更新包 ----
  setPicks([update])
  await clickStep('STEP 2')
  need(await waitText(/更新包：E2EPack-3\.0\.0\.eapack/), '导入更新包')
  let snap = await flowSnap()
  check(snap?.update?.name === 'E2EPack-3.0.0.eapack' && snap?.update?.changelog === true,
    '更新包信息（含更新日志）', JSON.stringify(snap?.update))

  // ---- 3. 开始更新（比对）----
  // 「变更内容」这张卡片是一直在的，不能拿它当"扫描完成"的信号；
  // 真正的判据是 phase 回 idle 且策略表已有行（见 waitScanDone）。
  snap = await waitScanDone()
  need(!!snap && ((snap.strategies?.length ?? 0) > 0),
    '比对完成', JSON.stringify({ phase: snap?.phase, rows: snap?.strategies?.length }))
  const wantCounts = (s: { counts?: Record<string, number> } | null): boolean =>
    s?.counts?.added === 1 && s?.counts?.modified === 2 && s?.counts?.deleted === 1
  if (!wantCounts(snap)) {
    // 偶尔第一次扫描会拿到空差异（真机上见过：更新包刚挂上就点了扫描）。
    // 记下现场并重扫一次——玩家遇到这种情况也是点「重新扫描」。
    artifacts['scan0'] = snap
    await clickText('重新扫描', { exact: true }).catch(() => {})
    snap = (await waitScanDone()) ?? (await flowSnap())
    artifacts['scan1'] = snap
  }
  check(wantCounts(snap), '比对计数（+1 ~2 -1）', JSON.stringify(snap?.counts))
  check(snap?.changeCounts?.mods === 3, 'mods 待更新 3 项',
    JSON.stringify(snap?.changeCounts))
  // 比对阶段不许动磁盘
  const oldJar = joinPath(pack, 'mods/old.jar')
  const beforeScan = await probe([oldJar], { text: true })
  check(normText(beforeScan[oldJar]?.text) === 'OLD', '比对阶段磁盘未变', oldJar)

  // ---- A. 策略交互：完全匹配 → 跳过重名 → 重新扫描 → 改回 ----
  await waitRow('mods')
  await clickRowChip('mods', '跳过重名')
  await call('update.strategies.set', { values: { mods: '跳过重名' } }, '提交策略草稿')
  snap = await flowSnap()
  const modsRow = (s: FlowSnapshot | null) => (s?.strategies ?? []).find((r) => r.name === 'mods')
  const modsGroup = (s: FlowSnapshot | null) => (s?.groups ?? []).find((g) => g.top === 'mods')
  check(modsRow(snap)?.current === '跳过重名', '策略已切到「跳过重名」',
    JSON.stringify(modsRow(snap)))
  need(await waitText(/跳过\s*2/), '跳过计数出现在变更列表')
  check(modsGroup(snap)?.skipped === 2, 'mods 跳过 2 项（快照）',
    JSON.stringify(modsGroup(snap)?.skipped))
  check((modsGroup(snap)?.items ?? []).filter((i) => i.skipped).length === 2,
    '被跳过的条目逐条标记（old.jar / gone.jar）')

  // 重新扫描：策略要保留，跳过数不能丢
  const before = (bodyText().match(/比对完成/g) ?? []).length
  await call('pack.scan', {}, '重新扫描（改策略后）')
  need(!!(await waitFor(() => (bodyText().match(/比对完成/g) ?? []).length > before, 60000)),
    '重新扫描完成（提示刷新）')
  snap = await flowSnap()
  check(modsRow(snap)?.current === '跳过重名', '重新扫描后策略保留',
    JSON.stringify(modsRow(snap)))
  check(modsGroup(snap)?.skipped === 2, '重新扫描后跳过数保留',
    JSON.stringify(modsGroup(snap)?.skipped))
  check(snap?.counts?.added === 1 && snap?.counts?.deleted === 1, '重新扫描后差异计数不变',
    JSON.stringify(snap?.counts))

  // 改回「完全匹配」：跳过应归零
  await clickRowChip('mods', '完全匹配')
  await call('update.strategies.set', { values: { mods: '完全匹配' } }, '提交策略草稿')
  snap = await flowSnap()
  check(modsRow(snap)?.current === '完全匹配', '策略已改回「完全匹配」',
    JSON.stringify(modsRow(snap)))
  check(modsGroup(snap)?.skipped === 0, '跳过计数归零',
    JSON.stringify(modsGroup(snap)?.skipped))
  need(await waitNoText(/跳过\s*2/), '「跳过 2」标记消失')

  // ---- B. 折叠区：无需更新 / 已禁用 ----
  need(await waitText(/无需更新（1）/), '出现「无需更新」分组')
  check(countRows('resourcepacks') === 0, '折叠时看不到内容')
  await clickText('无需更新')
  need(!!(await waitFor(() => countRows('resourcepacks') === 1, 10000)),
    '展开「无需更新」后内容可见')
  await clickText('无需更新')
  need(!!(await waitFor(() => countRows('resourcepacks') === 0, 10000)),
    '收起后内容再次隐藏')

  // 取消勾选 → 行落进「已禁用」
  await clickText('无需更新')
  await waitFor(() => countRows('resourcepacks') === 1, 10000)
  await clickRowName('resourcepacks')
  need(await waitText(/已禁用（1）/), '取消勾选后出现「已禁用」分组')
  check(countRows('resourcepacks') === 0, '「已禁用」默认折叠')
  await clickText('已禁用')
  need(!!(await waitFor(() => countRows('resourcepacks') === 1, 10000)),
    '展开「已禁用」后内容可见')
  await clickRowName('resourcepacks')
  need(await waitNoText(/已禁用（1）/), '重新勾选后「已禁用」分组消失')
  need(!!(await waitFor(() => countRows('resourcepacks') === 1, 10000)),
    '行回到「无需更新」且仍可见')
  await clickText('无需更新')
  await waitFor(() => countRows('resourcepacks') === 0, 10000)

  // ---- C. 统一策略浮层：能开、能关、不压住自己的按钮 ----
  // 以前浮层被 `.card{position:relative}` 拉回文档流、`bottom:40px` 又把它
  // 顶到触发按钮上：玩家想关掉就只能点到第一个选项，等于被迫改掉全部策略。
  {
    const trigger = findButton('统一策略', true)
    check(!!trigger, '出现「统一策略」按钮')
    if (trigger) {
      const pendingOf = () => /(\d+) 项待应用/.exec(bodyText())?.[1] ?? '0'
      const before = pendingOf()
      trigger.click()
      await sleep(260)
      const geo = await waitFor(() => {
        const menu = document.querySelector<HTMLElement>('[class*="unifyMenu"]')
        if (!menu) return null
        const bc = trigger.getBoundingClientRect()
        const mx = menu.getBoundingClientRect()
        const hit = document.elementFromPoint(
          bc.left + bc.width / 2, bc.top + bc.height / 2)
        return {
          position: getComputedStyle(menu).position,
          covers: mx.top <= bc.top && mx.bottom >= bc.bottom
            && mx.left <= bc.left && mx.right >= bc.right,
          hitInside: Boolean(hit?.closest('[class*="unifyMenu"]')),
          expanded: trigger.getAttribute('aria-expanded'),
          role: menu.getAttribute('role'),
        }
      }, 5000)
      check(!!geo, '点「统一策略」后浮层出现')
      check(geo?.position === 'absolute', '浮层绝对定位（不被 .card 的 relative 覆盖）',
        `position=${geo?.position}`)
      check(geo?.covers === false, '浮层不盖住触发按钮')
      check(geo?.hitInside === false, '触发按钮位置点不到浮层项')
      check(geo?.expanded === 'true', '触发按钮 aria-expanded=true')
      check(geo?.role === 'menu', '浮层 role=menu')
      await pressEsc()
      need(!!(await waitFor(
        () => !document.querySelector('[class*="unifyMenu"]'), 5000)),
        'Esc 关闭统一策略浮层')
      check(trigger.getAttribute('aria-expanded') === 'false',
        '关闭后 aria-expanded=false')
      const after = pendingOf()
      check(after === before, '开关浮层没有顺带改动任何策略',
        `待应用 ${before} → ${after}`)
    }
  }

  // ---- D. 更新日志抽屉 ----
  await clickText('查看更新日志', { exact: true })
  need(!!(await waitFor(() => dialogCount() > 0, 15000)), '更新日志抽屉已打开')
  const logText = await waitFor(() => {
    const text = lastDialogText()
    return /3\.0\.0/.test(text) ? text : null
  }, 15000)
  check(!!logText, '更新日志含版本号 3.0.0', (logText ?? lastDialogText()).slice(0, 80))
  check(/e2e/.test(logText ?? ''), '更新日志正文已渲染')
  // 长 URL 曾经把正文推出抽屉右边缘（除了那一行，后面的内容都会读不到）
  {
    const body = document.querySelector<HTMLElement>('.md-preview')
    check(!!body, '更新日志用 Markdown 正文渲染')
    if (body) {
      const scroller = body.closest<HTMLElement>('[class*="scroll"]')
        ?? body.parentElement
      check(getComputedStyle(body).overflowWrap === 'anywhere',
        'Markdown 正文允许长串换行', getComputedStyle(body).overflowWrap)
      const spill = scroller ? scroller.scrollWidth - scroller.clientWidth : 0
      check(spill <= 1, '长 URL 不撑破更新日志抽屉', `横向溢出 ${spill}px`)
    }
  }
  await pressEsc()
  need(!!(await waitFor(() => dialogCount() === 0, 10000)), 'Esc 关闭更新日志')

  // ---- D. 首选项（含「界面」一栏）----
  await clickText('更多')
  await clickText('首选项', { exact: true })
  need(!!(await waitFor(() => dialogCount() > 0, 15000)), '首选项抽屉已打开')
  const prefText = lastDialogText()
  check(/界面/.test(prefText), '首选项有「界面」一栏',
    prefText.replace(/\n/g, ' | ').slice(0, 120))
  for (const label of ['自动', '旧界面', '新界面']) {
    check(prefText.includes(label), `「界面」有「${label}」选项`)
  }
  // 真点一下：要落到配置里（不是只改了个本地 state）
  await clickText('新界面', { exact: true })
  let settings = await call<{ ui_mode?: string }>('app.settings.get', {}, '读取设置')
  check(settings?.ui_mode === 'web', '选「新界面」已保存', JSON.stringify(settings?.ui_mode))
  await clickText('自动', { exact: true })
  settings = await call<{ ui_mode?: string }>('app.settings.get', {}, '读取设置')
  check(settings?.ui_mode === 'auto', '改回「自动」已保存', JSON.stringify(settings?.ui_mode))
  await pressEsc()
  need(!!(await waitFor(() => dialogCount() === 0, 10000)), 'Esc 关闭首选项')

  // ---- E. 白名单：写入 / 回读 / 清洗 / 还原 ----
  const wlBefore = (await call<{ whitelist?: string[] }>(
    'app.whitelist.get', {}, '读取白名单'))?.whitelist ?? []
  const wlSet = await call<{ whitelist?: string[] }>(
    'app.whitelist.set', { items: ['mods', 'config'] }, '写白名单 ["mods","config"]')
  check(JSON.stringify(wlSet?.whitelist) === JSON.stringify(['mods', 'config']),
    '白名单写入结果正确', JSON.stringify(wlSet))
  const wlRead = (await call<{ whitelist?: string[] }>(
    'app.whitelist.get', {}, '回读白名单'))?.whitelist
  check(JSON.stringify(wlRead) === JSON.stringify(['mods', 'config']), '白名单回读一致',
    JSON.stringify(wlRead))
  const wlDirty = await call<{ whitelist?: string[] }>(
    'app.whitelist.set', { items: ['../x', '', 'mods'] }, '写非法白名单')
  check(JSON.stringify(wlDirty?.whitelist) === JSON.stringify(['mods']),
    '非法项被清洗（../x、空串）', JSON.stringify(wlDirty))
  const wlAfterDirty = (await call<{ whitelist?: string[] }>(
    'app.whitelist.get', {}, '回读白名单'))?.whitelist
  check(JSON.stringify(wlAfterDirty) === JSON.stringify(['mods']), '清洗后的值真的落盘',
    JSON.stringify(wlAfterDirty))
  await call('app.whitelist.set', { items: wlBefore }, '还原白名单')
  const wlRestored = (await call<{ whitelist?: string[] }>(
    'app.whitelist.get', {}, '回读白名单'))?.whitelist
  check(JSON.stringify(wlRestored) === JSON.stringify(wlBefore), '白名单已还原',
    JSON.stringify(wlBefore))

  // ---- F. 数据库位置：读 / 改到临时目录 / 还原 ----
  const dbBefore = (await call<{ path?: string }>('app.db.get', {}, '读取数据库位置'))?.path ?? ''
  const dbProbe = await probe([dbBefore])
  check(!!dbBefore && dbProbe[dbBefore]?.isDir === true, '数据库路径存在', dbBefore)
  const dbAlt = joinPath(work, 'db-alt')
  const dbSet = await call<{ path?: string }>('app.db.set', { path: dbAlt }, '切到临时数据库')
  check(dbSet?.path === dbAlt, '切库返回新路径', JSON.stringify(dbSet))
  check((await call<{ path?: string }>('app.db.get', {}, '回读数据库位置'))?.path === dbAlt,
    '数据库位置回读一致')
  // 库的形态是 config.json + projects/（不是单个 .db 文件）
  const dbCfg = joinPath(dbAlt, 'config.json')
  const dbProjects = joinPath(dbAlt, 'projects')
  const built = await probe([dbCfg, dbProjects])
  check(built[dbCfg]?.exists === true && built[dbProjects]?.isDir === true,
    '临时数据库已建库', dbAlt)
  await call('app.db.set', { path: dbBefore }, '还原数据库位置')
  check((await call<{ path?: string }>('app.db.get', {}, '回读数据库位置'))?.path === dbBefore,
    '数据库位置已还原', dbBefore)

  // ---- 应用 + 磁盘为准（界面说完成不算）----
  await clickText('写入更新', { exact: false })
  await closeStartedChangelog('3.0.0', '基本流程确认更新后')
  need(await waitText(/更新完成|已应用/, 240000), '更新应用完成')
  await sleep(400)
  const report = (await flowSnap())?.report
  check(report?.failed === 0, '复核 0 失败', JSON.stringify(report))

  const added = joinPath(pack, 'mods/added.jar')
  const gone = joinPath(pack, 'mods/gone.jar')
  const mine = joinPath(pack, 'config/mine.toml')
  const sodium = joinPath(pack, 'config/sodium-options.json')
  const keep = joinPath(pack, 'resourcepacks/keep.zip')
  const after = await probe([oldJar, added, gone, mine, sodium, keep], { text: true })
  check(normText(after[oldJar]?.text) === 'NEW', 'mods 已替换')
  check(normText(after[added]?.text) === 'ADDED', '新增文件已落地')
  check(after[gone]?.exists === false, '本地多余文件已删除')
  check(normText(after[mine]?.text) === 'mine = 1\n', '玩家自己的配置没被动')
  check(normText(after[sodium]?.text) === '{"render_distance": 8}\n', '智能剔除保护生效')
  check(normText(after[keep]?.text) === 'PK-KEEP', '无需更新的文件没被重写')

  // ---- G. 开发者端：导入 → 选项 → 导出 ----
  if (!fx.zip) {
    check(false, '开发者夹具齐全（zip）', JSON.stringify(fx))
    return
  }
  await clickText('开发者', { exact: true })
  need(await waitText(/第一步 · 选择导出内容/), '切到开发者视图')
  const waitDevIdle = () => waitFor(async () => {
    const d = await devSnap()
    return d && d.phase !== 'loading' ? d : null
  }, 60000)
  // STEP 1 = 整合包定位：先走实例目录（不用启动器导出），再验导出包也认
  setPicks([fx.pack])
  await clickText('开发者端整合包定位', { exact: true })
  let dev = await waitDevIdle()
  check(dev?.mode === 'instance' && Boolean(dev?.instance?.root),
    '开发者定位本地实例', JSON.stringify(dev?.mode))
  check((dev?.strategies ?? []).length >= 2, '开发者列出更新范围',
    JSON.stringify((dev?.strategies ?? []).map((r) => r.name)))
  // 子项默认收起；父行悬停/点击后打开浮层，不能顺手改变父/子项的选择。
  const dynamicRows = (dev?.strategies ?? []).filter((row) => row.subs !== undefined)
  need(dynamicRows.some((row) => row.name === 'resourcepacks'
    && row.subs?.some((sub) => sub.name === 'keep.zip')), '实例资源包子项夹具存在')
  for (const row of dynamicRows) {
    // 等行真的在 DOM 里再判：真机上快照刷新与渲染之间会有一瞬行不在
    // （以前这里直接查，偶发"默认收起"失败、紧接着"点击后展开"也失败）。
    const rowEl = await waitFor(() => scopeRow(row.name), 5000)
    // 真机/小窗口里这行可能在可滚动列表的可视区之外：程序点击看得见的按钮没问题，
    // 但点到看不见的行时产品会立刻把浮层收回去（锚点不在视野里），必须先滚进来。
    rowEl?.scrollIntoView({ block: 'center' })
    await sleep(120)
    const nameBtn = scopeRow(row.name)?.querySelector<HTMLButtonElement>(`button[aria-label="${row.name}"]`)
    check(Boolean(await waitFor(() =>
      scopeRow(row.name)?.querySelector<HTMLButtonElement>(`button[aria-label="${row.name}"]`)
        ?.getAttribute('aria-expanded') === 'false', 3000)),
      `${row.name} 子项默认收起`, JSON.stringify({
        row: !!rowEl, btn: !!nameBtn,
        expanded: nameBtn?.getAttribute('aria-expanded') ?? null,
        scopeRows: Array.from(document.querySelectorAll('[data-scope-row]'))
          .map((el) => el.getAttribute('data-scope-row')).slice(0, 12),
      }))
    nameBtn?.click()
    const expandedOk = await waitFor(() => {
      const n = scopeRow(row.name)?.querySelector<HTMLButtonElement>(`button[aria-label="${row.name}"]`)
      return n?.getAttribute('aria-expanded') === 'true' && row.subs?.every((sub) => scopeChild(sub.path))
    }, 10000)
    need(!!expandedOk, `${row.name} 点击后展开子项`, JSON.stringify({
      expanded: scopeRow(row.name)?.querySelector<HTMLButtonElement>(`button[aria-label="${row.name}"]`)
        ?.getAttribute('aria-expanded') ?? null,
      layer: !!document.querySelector('[data-kind="sub"]'),
      children: Array.from(document.querySelectorAll('[data-scope-child]'))
        .map((el) => el.getAttribute('data-scope-child')),
      want: (row.subs ?? []).map((sub) => sub.path),
    }))
    check(!row.excluded && (row.subs ?? []).every((sub) => sub.checked),
      `${row.name} 及子项默认勾选`, JSON.stringify(row))
    check(scopeRow(row.name)?.querySelector('[role="checkbox"]')?.getAttribute('aria-checked') === 'true',
      `${row.name} 父级导出复选框默认勾选`)
    for (const sub of row.subs ?? []) {
      const child = scopeChild(sub.path)
      check(!!child && isShown(child), `${sub.path} 子项可见`)
      check(child?.querySelector('[role="switch"]')?.getAttribute('aria-checked') === 'true',
        `${sub.path} 子项导出开关默认勾选`)
    }
    await pressEsc()
    need(!!(await waitFor(() =>
      (row.subs ?? []).every((sub) => !scopeChild(sub.path)), 5000)), `${row.name} Esc 关闭子项`)
  }
  const childPath = 'resourcepacks/keep.zip'
  const resourceName = scopeRow('resourcepacks')?.querySelector<HTMLButtonElement>('button[aria-label="resourcepacks"]')
  resourceName?.click()
  need(!!(await waitFor(() => scopeChild(childPath), 10000)), '重新打开资源包子项')
  const childToggle = await waitFor(() =>
    scopeChild(childPath)?.querySelector<HTMLButtonElement>('button[role="switch"]'), 10000)
  need(!!childToggle && !childToggle.disabled, '资源包子项可独立选择')
  childToggle?.click()
  const deselected = await waitFor(async () => {
    const row = (await devSnap())?.strategies.find((item) => item.name === 'resourcepacks')
    return row?.subs?.find((sub) => sub.path === childPath)?.checked === false ? row : null
  }, 10000)
  need(!!deselected, '资源包子项取消选择已保存')
  const selectionBeforeCollapse = JSON.stringify({
    excluded: deselected?.excluded,
    subs: deselected?.subs?.map((sub) => ({ path: sub.path, checked: sub.checked })),
  })
  await pressEsc()
  need(!!(await waitFor(() => !scopeChild(childPath), 10000)), 'Esc 收起悬浮子项')
  check(scopeRow('resourcepacks')?.querySelector('button[aria-label="resourcepacks"]')
    ?.getAttribute('aria-expanded') === 'false', '收起时 aria-expanded 为 false')
  scopeRow('resourcepacks')?.querySelector<HTMLButtonElement>('button[aria-label="resourcepacks"]')?.click()
  need(!!(await waitFor(() => scopeChild(childPath), 10000)), '名称按钮重新展开悬浮子项')
  const afterExpand = (await devSnap())?.strategies.find((row) => row.name === 'resourcepacks')
  check(JSON.stringify({
    excluded: afterExpand?.excluded,
    subs: afterExpand?.subs?.map((sub) => ({ path: sub.path, checked: sub.checked })),
  }) === selectionBeforeCollapse, '折叠/展开保留父级和子项勾选')
  check(scopeChild(childPath)?.querySelector('[role="switch"]')
    ?.getAttribute('aria-checked') === 'false', '重新展开后取消选择仍可见')
  check(scopeRow('resourcepacks')?.querySelector('[role="checkbox"]')
    ?.getAttribute('aria-checked') === 'true', '折叠/展开后父级导出仍被勾选')
  const reselect = await waitFor(() => {
    const button = scopeChild(childPath)?.querySelector<HTMLButtonElement>('button[role="switch"]')
    return button && !button.disabled ? button : null
  }, 10000)
  need(!!reselect, '资源包子项开关恢复可用')
  reselect?.click()
  need(!!(await waitFor(async () =>
    (await devSnap())?.strategies.find((row) => row.name === 'resourcepacks')
      ?.subs?.find((sub) => sub.path === childPath)?.checked === true, 10000)),
    '资源包子项重新勾选已保存')

  setPicks([fx.zip])
  await clickText('开发者端整合包定位', { exact: true })
  dev = await waitDevIdle()
  check(dev?.mode === 'zip' && Boolean(dev?.source), '导出包也认（zip）',
    JSON.stringify(dev?.source))
  const rejected = await bridgeInvoke('dev.open', { path: fx.update })
  const rejectedCode = rejected && rejected.ok === false ? rejected.error.code : ''
  check(rejectedCode === 'IS_UPDATE_PACK', '更新包被明确拒绝', rejectedCode)
  // 第一步只选范围；策略、输出位置必须在提交范围后的第二步出现。
  need(await waitText(new RegExp(`导出包：${escapeRe(baseName(fx.zip))}`)), '导出包来源已显示')
  const configToggle = await waitFor(() => {
    const button = scopeRow('config')?.querySelector<HTMLButtonElement>('button[role="checkbox"]')
    return button && !button.disabled ? button : null
  }, 10000)
  need(configToggle?.getAttribute('aria-checked') === 'true', 'config 初始在导出范围')
  configToggle?.click()
  need(!!(await waitFor(() => scopeRow('config')?.querySelector('[role="checkbox"]')
    ?.getAttribute('aria-checked') === 'false', 10000)), '第一步取消 config 导出')
  check(!findButton('位置…', true), '第一步尚不显示输出位置')
  check(!scopeRow('mods')?.querySelector('button.chip'), '第一步尚不显示顶层策略胶囊')
  await clickText('下一步：设置策略', { exact: false })
  need(await waitText(/第二步 · 更新策略与确认/), '提交范围后进入策略确认')
  dev = await devSnap()
  check((dev?.strategies ?? []).find((r) => r.name === 'config')?.excluded === true,
    '目录排除已提交到后端（config）')
  check(!scopeRow('config'), '策略步骤只显示纳入导出的条目')
  // 改策略
  await waitRow('mods')
  await clickRowChip('mods', '替换重名')
  dev = await devSnap()
  check((dev?.strategies ?? []).find((r) => r.name === 'mods')?.current === '替换重名',
    '开发者策略可改（mods → 替换重名）')
  // 导出选项：旧「最小体积」已隐藏，只保留明确的 EAPK2 格式开关
  check(!bodyText().includes('压缩到最小体积') && !bodyText().includes('Osmium 超级压缩'),
    '不再显示误导性的旧压缩名称')
  await clickText('EAPK2 高压缩', { exact: false })
  dev = await waitFor(async () => {
    const d = await devSnap()
    return d?.options?.super_compress === true ? d : null
  }, 10000)
  check(!!dev, 'EAPK2 高压缩可切换')
  await clickText('EAPK2 高压缩', { exact: false })
  await waitFor(async () => {
    const d = await devSnap()
    return d?.options?.super_compress === false ? d : null
  }, 10000)
  const panelTitles = Array.from(document.querySelectorAll<HTMLElement>('.t-title'))
    .filter(isShown).map((title) => squeeze(title.innerText))
  check(!panelTitles.includes('导出内容'), '旧的独立「导出内容」面板已移除',
    JSON.stringify(panelTitles))
  // 先验证防抖自动保存，再在防抖前立即关闭，最后验证摘要与重新打开的内容。
  const autosavedChangelog = '导出夹具自动保存\n\n- 开发者端\n'
  const changelog = '导出夹具\n\n- 开发者端立即保存关闭\n'
  await clickText('编写更新日志', { exact: true })
  need(!!(await waitFor(() => namedDialog('更新日志')
    ?.querySelector('[contenteditable="true"]'), 15000)), '更新日志富文本编辑器已就绪')
  await clickText('Markdown', { exact: true })
  need(!!(await waitFor(() => namedDialog('更新日志')?.querySelector('textarea'), 10000)),
    'Markdown 源码输入可用')
  setInput('[role="dialog"] textarea', autosavedChangelog)
  const autosaved = await waitFor(async () => {
    const d = await devSnap()
    return d?.changelog === autosavedChangelog ? d : null
  }, 20000)
  need(!!autosaved, '防抖自动保存完整 Markdown', JSON.stringify(autosaved?.changelog))
  check(!!(await waitFor(() => namedDialog('更新日志')?.querySelector('[role="status"]')
    ?.textContent?.trim() === '已保存', 10000)), '自动保存后显示已保存')
  setInput('[role="dialog"] textarea', changelog)
  // 不等 400ms 自动保存；保存并关闭必须自己刷新最新草稿并等候后端成功。
  await clickText('保存并关闭', { exact: true })
  need(!!(await waitFor(() => !namedDialog('更新日志'), 20000)), '立即保存成功后关闭编辑器')
  const changelogBack = await devSnap()
  check(changelogBack?.changelog === changelog, '立即关闭前最新内容已写回后端',
    JSON.stringify(changelogBack?.changelog))
  const summary = await waitFor(() => {
    const text = findButton('编写更新日志', true)?.innerText ?? ''
    return text.includes('导出夹具') && /\d+\s*字/.test(text) ? text : null
  }, 10000)
  check(!!summary && !summary.includes('还没写'), '关闭后更新日志摘要显示最新内容与字数',
    summary ?? findButton('编写更新日志', true)?.innerText ?? '')
  await clickText('编写更新日志', { exact: true })
  need(!!(await waitFor(() => {
    const editor = namedDialog('更新日志')?.querySelector('[contenteditable="true"]')
    return editor?.textContent?.includes('开发者端立即保存关闭') ? editor : null
  }, 15000)), '重新打开富文本保留最新日志')
  await clickText('Markdown', { exact: true })
  check(!!(await waitFor(() => namedDialog('更新日志')?.querySelector<HTMLTextAreaElement>('textarea')
    ?.value === changelog, 10000)), '重新打开 Markdown 完整内容一致')
  await clickText('保存并关闭', { exact: true })
  need(!!(await waitFor(() => !namedDialog('更新日志'), 20000)), '重新打开后可正常保存关闭')
  // 输出位置（走 pick_path 的 save 分支）+ 开始制作
  const outFile = joinPath(work, 'dev-out/E2EExport.eapack')
  setPicks([outFile])
  await clickText('位置…', { exact: true })
  const filled = await waitFor(() => {
    const el = document.querySelector<HTMLInputElement>('input[placeholder="输出文件名"]')
    return el && el.value === 'E2EExport.eapack' ? el.value : null
  }, 10000)
  check(!!filled, '输出文件名已回填', outFile)
  await clickText('开始制作更新包', { exact: true })
  need(await waitText(/已生成：/, 180000), '开发者导出完成（完成态可见）')
  const exportedProbe = await probe([outFile])
  check(exportedProbe[outFile]?.exists === true && (exportedProbe[outFile]?.size ?? 0) > 500,
    '导出的 .eapack 存在', outFile)
  artifacts.exported = outFile
  artifacts.exportChangelog = changelog
  dev = await devSnap()
  check(dev?.phase === 'done' && pathKey(dev?.outPath ?? '') === pathKey(outFile),
    '开发者完成态（快照）',
    JSON.stringify({ phase: dev?.phase, out: dev?.outPath }))
}

/* ------------------------------------------------------------------ */
/* 场景二：真下载（对应 e2e_ui.mjs downloadSuite）                       */
/* ------------------------------------------------------------------ */

async function downloadSuite(dl: DownloadFixture): Promise<void> {
  // 上一段把身份切成了开发者，先切回玩家（同一条流水线里跑两套）
  await clickText('玩家', { exact: true })
  // 等真正的玩家视图挂上；/更新策略/ 在开发者「第二步 · 更新策略与确认」里也有
  need(!!(await waitFor(() =>
    document.querySelector('[aria-label="玩家端定位整合包"]'), 15000)), '切回玩家视图')
  await call('update.clear', {}, '清空上一轮比对')
  setPicks([dl.pack])
  await clickText('定位整合包')
  need(await waitText(new RegExp(escapeRe(baseName(dl.pack)))), '定位整合包（真下载）')
  setPicks([dl.update])
  await clickStep('STEP 2')
  need(await waitText(/E2EPackDL-a\.eapack/), '导入更新包（带 URL 文件）')
  need(!!(await waitScanDone()), '比对完成（真下载）')
  await waitText(/e2e-big\.jar/, 30000)
  const snap = await flowSnap()
  check(snap?.counts?.added === 4, '比对出 4 个新增文件', JSON.stringify(snap?.counts))
  check((snap?.groups ?? []).some((g) => g.items.some((i) => i.path.endsWith('e2e-big.jar'))),
    '要下载的大文件出现在变更列表')

  // ---- H：确认更新 → 边下边采样 ----
  // 同一页里跑过基本流程，"更新完成"可能还挂在提示条上：只认**新增的**完成提示。
  const doneBefore = (bodyText().match(/更新完成/g) ?? []).length
  await clickText('写入更新', { exact: false })
  await closeStartedChangelog('3.1.0', '真下载确认更新后')
  const seen = {
    barMid: 0,
    slots: new Set<string>(),
    hints: new Set<string>(),
    guard: null as { canClose?: boolean; blocked?: boolean } | null,
    done: false,
  }
  const t0 = Date.now()
  let opened = false
  let guardChecked = false
  while (Date.now() - t0 < 180000) {
    const pct = barPct()
    if (pct !== null && pct > 0 && pct < 100) seen.barMid++
    if (!opened && pct !== null) {
      opened = true
      openSlots()
    }
    if (opened) {
      for (const item of slotBusy()) seen.slots.add(item)
      // 确认真的在下载之后，再问"能不能关窗"：下载点关闭必须被拦住
      if (!guardChecked && (seen.barMid > 0 || seen.slots.size > 0)) {
        guardChecked = true
        seen.guard = await call('e2e.can_close', {}, '下载中询问关闭守卫')
        if (seen.guard?.blocked) await dismissDialog()
      }
    }
    const body = bodyText()
    const hit = body.match(/下载 \d+\/\d+|正在下载/)
    if (hit) seen.hints.add(hit[0])
    if ((body.match(/更新完成/g) ?? []).length > doneBefore) {
      seen.done = true
      break
    }
    await sleep(60)
  }
  check(seen.done, '下载 + 应用完成')
  check(seen.barMid > 0, '进度条出现过下载中的进度', `采样 ${seen.barMid} 次`)
  check(seen.slots.size > 0, '槽位面板出现过活动槽位',
    JSON.stringify([...seen.slots].slice(0, 3)))
  check(seen.hints.size > 0, '提示文案有下载进度', JSON.stringify([...seen.hints]))
  check(seen.guard?.blocked === true, '下载中关闭守卫拦截（can_close=False）',
    JSON.stringify(seen.guard))

  const report = (await flowSnap())?.report
  check(report?.failed === 0, '复核 0 失败', JSON.stringify(report))
  for (const f of dl.files) {
    const target = joinPath(dl.pack, f.path)
    const got = await probe([target], { sha256: true })
    check(got[target]?.exists === true && got[target]?.sha256 === f.sha256,
      `下载并落地：${f.name}（${f.size} B）`, target)
  }
  const inpack = joinPath(dl.pack, 'mods/e2e-inpack.jar')
  const inpackProbe = await probe([inpack], { text: true })
  check(normText(inpackProbe[inpack]?.text) === 'INPACK', '包内文件照常落地', inpack)
  const dlCfg = joinPath(dl.pack, 'config/e2e-dl.toml')
  check((await probe([dlCfg]))[dlCfg]?.exists === true, '配置随包落地', dlCfg)
  const guardAfter = await call<{ blocked?: boolean }>('e2e.can_close', {},
    '空闲时询问关闭守卫')
  check(guardAfter?.blocked === false, '空闲时关闭守卫放行', JSON.stringify(guardAfter))

  // ---- H2：下载中中止 → 状态不卡死 → 续传完成 ----
  await call('update.clear', {}, '清空上一轮比对')
  setPicks([dl.abortPack])
  await clickText('定位整合包')
  need(await waitText(new RegExp(escapeRe(baseName(dl.abortPack)))), '定位第二个整合包')
  setPicks([dl.abortUpdate])
  await clickStep('STEP 2')
  need(await waitText(/E2EPackDL-b\.eapack/), '导入续传用更新包')
  need(!!(await waitScanDone()), '比对完成（续传包）')
  // 上一轮的变更树可能还没被替换掉：等这一轮独有的条目出现
  need(await waitText(/e2e-abort-big\.jar/, 30000), '变更列表已换成续传包内容')
  await clickText('写入更新', { exact: false })
  await closeStartedChangelog('3.1.1', '中止夹具确认更新后')
  // 下载态的唯一可靠信号：主按钮变成「取消下载」（界面必须能取消）
  need(!!(await waitFor(() => buttonLabels().includes('停止下载'), 20000)),
    '进入下载态（主按钮变成「停止下载」）')
  await clickText('停止下载', { exact: true })
  need(await waitText(/已请求中止/, 10000), '中止请求已送到后端')
  const stopped = await waitFor(async () => {
    const phase = (await flowSnap())?.phase
    return phase === 'idle' || phase === 'done' ? phase : null
  }, 40000)
  check(stopped === 'idle', '中止后状态回到空闲（不卡死）', JSON.stringify(stopped))
  const afterAbort = await flowSnap()
  // 主动停止不是"下载失败"：不能进待补入列表（否则"放弃"会永久剔除这些文件）
  check((afterAbort?.pending ?? []).length === 0, '主动停止不产生待补入',
    JSON.stringify(afterAbort?.pending))
  need(await waitText(/已停止下载/, 20000), '界面提示已停止下载')
  need(await waitNoText(/还差 \d+ 个文件/, 5000), '停止后不显示"还差文件"')
  check((afterAbort?.resume?.total ?? 0) > 0, '停止后仍保留续传记录',
    JSON.stringify(afterAbort?.resume))
  const guardAborted = await call<{ blocked?: boolean }>('e2e.can_close', {},
    '中止后询问关闭守卫')
  check(guardAborted?.blocked === false, '中止后可以正常关窗（守卫放行）',
    JSON.stringify(guardAborted))

  // 模拟重新定位后的续传入口：清除内存中的实例仍保留中断记录，
  // 用真正的「继续更新」按钮验证成功响应后自动展示日志。
  await call('app.pack.clear', {}, '重新定位前清除实例（保留续传记录）')
  setPicks([dl.abortPack])
  await clickText('定位整合包')
  need(await waitText(new RegExp(escapeRe(baseName(dl.abortPack)))), '重新定位续传实例')
  need(!!(await waitFor(() => {
    const button = findButton('继续更新', true)
    return button && !button.disabled ? button : null
  }, 20000)), '重新定位后显示继续更新入口')
  const resumeBefore = (bodyText().match(/更新完成/g) ?? []).length
  await clickText('继续更新', { exact: true })
  await closeStartedChangelog('3.1.1', '继续更新后')
  need(!!(await waitFor(
    () => (bodyText().match(/更新完成/g) ?? []).length > resumeBefore, 240000, 200)),
    '续传后更新完成')
  const abortTarget = joinPath(dl.abortPack, dl.abortFile.path)
  const aborted = await probe([abortTarget], { sha256: true })
  check(aborted[abortTarget]?.exists === true
    && aborted[abortTarget]?.sha256 === dl.abortFile.sha256,
    '续传后文件字节与源一致', abortTarget)
  const report2 = (await flowSnap())?.report
  check(report2?.failed === 0, '续传后复核 0 失败', JSON.stringify(report2))
  artifacts.downloaded = dl.files.map((f) => joinPath(dl.pack, f.path))
  artifacts.aborted = abortTarget
}

/* ------------------------------------------------------------------ */
/* 入口                                                                */
/* ------------------------------------------------------------------ */

export async function start(): Promise<void> {
  // 端到端里所有确认框都按“确认”处理（浏览器脚本无法弹原生框）
  window.confirm = () => true
  trapErrors()
  statusBox()
  startedAt = Date.now()
  // 第一件事就往磁盘报一行：哪怕后面卡死，也能确认"驱动确实起来了"
  try {
    void bridgeInvoke('e2e.step', { name: 'harness 启动' }, 5000).catch(() => {})
  } catch {
    /* 桥还没好就算了，后面 whenReady 会处理 */
  }
  try {
    mark('等桌面桥就绪')
    const ready = await whenReady(20000)
    if (!ready || !bridge()) {
      throw new Error('没有桌面桥接：?e2e=1 只能在 pywebview 或 bridge_server 里跑')
    }
    installPickStub()
    mark('读取 e2e 夹具配置')
    const res = await bridgeInvoke('e2e.config', {}, 30000)
    if (!res || res.ok !== true) {
      throw new Error(
        `e2e.config 失败：${JSON.stringify((res as { error?: unknown } | null)?.error)}`)
    }
    const cfg = res.data as E2eConfig
    suiteName = cfg.suite ?? 'all'
    armHardStop(cfg.budget_ms ?? 720000)

    const wantBasic = suiteName !== 'download' && !!cfg.basic?.pack && !!cfg.basic?.update
    const wantDownload = suiteName !== 'basic' && !!cfg.download?.pack
      && !!cfg.download?.update
    if (!wantBasic && !wantDownload) {
      throw new Error(`夹具不完整（suite=${suiteName}）：${JSON.stringify(cfg)}`)
    }
    if (wantBasic) await basicSuite(cfg.basic as BasicFixture, cfg.work)
    if (wantDownload) await downloadSuite(cfg.download as DownloadFixture)
  } catch (err) {
    reportError = err instanceof Error ? err.message : String(err)
  } finally {
    await finish()
  }
}
