// 真前端 + 真 Api + 真流程的端到端（浏览器里点，Python 干活）。
//
// 两个套件（同一个文件，避免两份逻辑漂移）：
//   basic    渲染 → 定位 → 导入 → 策略 → 折叠区 → 更新日志 → 首选项
//            → 白名单 → 数据库 → 确认更新 → 磁盘核对 → 开发者（导入/选项/导出）
//   download 真 HTTP 下载（含文件内分片）→ 进度条/槽位 → 关闭守卫
//            → 中止 → 续传 → 磁盘逐字节核对
//
// 用法：node scripts/dev/e2e_ui.mjs <bridgeUrl> <workdir> [basic|download]
// 依赖从 web/node_modules 解析（本脚本不在 web/ 下，直接 import 'playwright' 找不到）。
import { createRequire } from 'node:module'
import { existsSync, mkdirSync, readFileSync, statSync, writeFileSync } from 'node:fs'
import { createHash } from 'node:crypto'
import { join } from 'node:path'

const require = createRequire(new URL('../../web/package.json', import.meta.url))
const { chromium } = require('playwright')

const url = process.argv[2] || 'http://127.0.0.1:8123/index.html'
const work = process.argv[3] || '.'
const suite = process.argv[4] || 'basic'
const fixture = JSON.parse(readFileSync(join(work, 'fixture.json'), 'utf8'))
// CI 用 playwright 自己装的内核；本机可以指定 CHROMIUM 覆盖
const exe = process.env.CHROMIUM || ''

const artifacts = {}
let failed = 0
const check = (ok, label, extra = '') => {
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${label}${ok || !extra ? '' : '  →  ' + extra}`)
  if (!ok) failed++
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

const browser = await chromium.launch({
  ...(exe ? { executablePath: exe } : {}),
  args: ['--no-sandbox'],
})
const page = await browser.newPage({ viewport: { width: 1440, height: 900 } })
const errors = []
page.on('console', (m) => { if (m.type() === 'error') errors.push(m.text()) })
page.on('pageerror', (e) => errors.push(String(e)))

// ----------------------------------------------------------------------
// 小工具
// ----------------------------------------------------------------------
const bodyText = () => page.evaluate(() => document.body.innerText)

async function waitBody(re, timeout = 20000) {
  const end = Date.now() + timeout
  while (Date.now() < end) {
    if (re.test(await bodyText())) return true
    await sleep(100)
  }
  return false
}

async function waitNoBody(re, timeout = 10000) {
  const end = Date.now() + timeout
  while (Date.now() < end) {
    if (!re.test(await bodyText())) return true
    await sleep(100)
  }
  return false
}

async function waitFor(fn, timeout = 20000, interval = 100) {
  const end = Date.now() + timeout
  while (Date.now() < end) {
    let v = null
    try { v = await fn() } catch { v = null }
    if (v) return v
    await sleep(interval)
  }
  return null
}

/** 点工作区的拖入区（STEP 1 = 整合包，STEP 2 = 更新包） */
async function clickStep(step) {
  const ok = await page.evaluate((s) => {
    const btn = Array.from(document.querySelectorAll('button'))
      .find((b) => (b.innerText || '').replace(/\s+/g, ' ').includes(s) &&
        b.getClientRects().length)
    if (!btn) return false
    btn.click()
    return true
  }, step)
  if (!ok) throw new Error(`点不到 ${step} 拖入区`)
  await sleep(150)
}

async function clickText(label, { exact = false, timeout = 15000 } = {}) {
  const loc = exact
    ? page.getByRole('button', { name: label, exact: true })
    : page.getByRole('button', { name: label })
  await loc.first().waitFor({ state: 'visible', timeout })
  await loc.first().click({ timeout })
  await sleep(60)
}

const invoke = (method, params = {}) =>
  page.evaluate(([m, p]) => window.pywebview.api.invoke(m, p), [method, params])

async function call(method, params, label) {
  const res = await invoke(method, params)
  check(res?.ok === true, label, JSON.stringify(res?.error ?? ''))
  return res?.data
}

const setPicks = (paths) =>
  page.evaluate((p) => fetch('/api/pick_queue', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ paths: p }),
  }).then((r) => r.json()), paths)

const closeGuard = () =>
  page.evaluate(() => fetch('/api/close_guard', { method: 'POST' })
    .then((r) => r.json()))

/** 当前所有可见按钮的可读文案（行名按钮就是精确的行名） */
const buttonLabels = () => page.evaluate(() => Array.from(document.querySelectorAll('button'))
  .filter((b) => b.offsetParent !== null || b.getClientRects().length > 0)
  .map((b) => (b.innerText || '').replace(/\s+/g, ' ').trim()))

const countRows = async (name) => (await buttonLabels()).filter((t) => t === name).length

/** 等某一行真的画出来（快照到了不等于 DOM 已经渲染） */
async function waitRow(name, timeout = 20000) {
  if (!await waitFor(async () => (await countRows(name)) > 0, timeout)) {
    throw new Error(`等不到行：${name}`)
  }
}

/** 点某一行（策略表/开发者表）的名称按钮 */
async function clickRowName(name) {
  const ok = await page.evaluate((n) => {
    const btn = Array.from(document.querySelectorAll('button'))
      .find((b) => (b.innerText || '').replace(/\s+/g, '').trim() === n)
    if (!btn) return false
    btn.click()
    return true
  }, name)
  if (!ok) throw new Error(`点不到行：${name}`)
  await sleep(150)
}

/** 点某一行里的策略胶囊（文案完全匹配，避免点到别行/别处） */
async function clickRowChip(name, chip) {
  const ok = await page.evaluate(([n, c]) => {
    const rows = Array.from(document.querySelectorAll('button'))
      .filter((b) => (b.innerText || '').replace(/\s+/g, '').trim() === n)
    for (const nameBtn of rows) {
      const row = nameBtn.parentElement
      if (!row) continue
      const target = Array.from(row.querySelectorAll('button'))
        .find((b) => (b.innerText || '').trim() === c)
      if (target) { target.click(); return true }
    }
    return false
  }, [name, chip])
  if (!ok) throw new Error(`点不到胶囊：${name} / ${chip}`)
  await sleep(150)
}

const flowState = async () => (await invoke('flow.state'))?.data
const devState = async () => {
  const res = await invoke('app.state')
  return res?.data?.dev
}

const sha256 = (path) => {
  const h = createHash('sha256')
  h.update(readFileSync(path))
  return h.digest('hex')
}

// ----------------------------------------------------------------------
// 基本流程套件
// ----------------------------------------------------------------------

/** 等扫描真的结束：phase 回 idle 且策略表已有行（只看"变更内容"四个字会早读）。 */
async function waitScanDone(timeout = 180000) {
  const end = Date.now() + timeout
  let last = null
  while (Date.now() < end) {
    const snap = await flowState()
    if (snap) {
      last = snap
      const rows = Array.isArray(snap.strategies) ? snap.strategies.length : 0
      if ((snap.phase === 'idle' && rows > 0) || snap.phase === 'done') return snap
    }
    await page.waitForTimeout(250)
  }
  return last
}

async function closeAutoChangelog(version) {
  const dialog = page.getByRole('dialog', { name: '更新日志', exact: true })
  await dialog.waitFor({ state: 'visible', timeout: 10000 })
  check(await waitFor(async () => (await dialog.innerText()).includes(version), 10000),
    '开始更新时自动弹出对应日志', version)
  await dialog.getByRole('button', { name: '关闭', exact: true }).first().click()
  await dialog.waitFor({ state: 'hidden' })
}

async function basicSuite() {
  // ---- 0. 渲染 ----
  await page.waitForSelector('aside', { timeout: 30000 })
  check(true, '界面渲染')

  // ---- 1. 定位整合包（侧栏"选择"→ 桥的 pick_path）----
  await setPicks([fixture.pack])
  await clickText('定位整合包')
  check(await waitBody(new RegExp(fixture.pack.split(/[\\/]/).pop())),
        '定位整合包', fixture.pack)
  const packAfter = (await invoke('app.state'))?.data?.pack
  // Windows 上前后端拿到的路径分隔符可能一个是 /、一个是 \，比之前先归一
  const norm = (v) => String(v ?? '').replace(/\\/g, '/').toLowerCase()
  // 后端会用 locate_modpack 把路径落成真正的实例根（可能比传进去的多/少一层），
  // 这里只要求"认到了这个包"：名字对、路径里含目录名
  check(packAfter?.name === 'E2EPack' && norm(packAfter?.path).includes('e2epack'),
        '整合包信息显示',
        `${JSON.stringify(packAfter)} expected=${fixture.pack}`)

  // ---- 2. 导入更新包（工作区拖入区 → pick_path）----
  await setPicks([fixture.update])
  await clickStep('STEP 2')
  check(await waitBody(/更新包：E2EPack-3\.0\.0\.eapack/), '导入更新包')
  const imported = await flowState()
  check(imported?.update?.name === 'E2EPack-3.0.0.eapack' &&
        imported?.update?.changelog === true, '更新包信息（含更新日志）',
        JSON.stringify(imported?.update))

  // ---- 3. 开始更新（比对）----
  
  // 卡片是一直在的，判据是 phase 回 idle + 策略表已有行
  let snap = await waitScanDone()
  check(!!snap && (snap.strategies?.length ?? 0) > 0, '比对完成', JSON.stringify(snap?.phase))
  check(snap?.counts?.added === 1 && snap?.counts?.modified === 2 &&
        snap?.counts?.deleted === 1, '比对计数（+1 ~2 -1）',
        JSON.stringify(snap?.counts))
  check(snap?.changeCounts?.mods === 3, 'mods 待更新 3 项',
        JSON.stringify(snap?.changeCounts))
  // 比对阶段不许动磁盘
  check(readFileSync(join(fixture.pack, 'mods/old.jar'), 'utf8') === 'OLD',
        '比对阶段磁盘未变')

  // ---- A. 策略交互：完全匹配 → 跳过重名 → 重新扫描 → 改回 ----
  await waitRow('mods')
  await clickRowChip('mods', '跳过重名')
  await call('update.strategies.set', { values: { mods: '跳过重名' } }, '提交策略草稿')
  snap = await flowState()
  const modsRow = () => (snap?.strategies ?? []).find((r) => r.name === 'mods')
  check(modsRow()?.current === '跳过重名', '策略已切到「跳过重名」',
        JSON.stringify(modsRow()))
  check(await waitBody(new RegExp('跳过\\s*2')), '跳过计数出现在变更列表')
  const modsGroup = (s) => (s?.groups ?? []).find((g) => g.top === 'mods')
  check(modsGroup(snap)?.skipped === 2, 'mods 跳过 2 项（快照）',
        JSON.stringify(modsGroup(snap)?.skipped))
  check((modsGroup(snap)?.items ?? []).filter((i) => i.skipped).length === 2,
        '被跳过的条目逐条标记（old.jar / gone.jar）')

  // 重新扫描：策略要保留，跳过数不能丢
  const before = (await bodyText()).match(/比对完成/g)?.length ?? 0
  await call('pack.scan', {}, '重新扫描（改策略后）')
  const rescanDone = await waitFor(async () => {
    const body = await bodyText()
    return (body.match(/比对完成/g)?.length ?? 0) > before
  }, 60000)
  check(!!rescanDone, '重新扫描完成（提示刷新）')
  snap = await flowState()
  check(modsRow()?.current === '跳过重名', '重新扫描后策略保留',
        JSON.stringify(modsRow()))
  check(modsGroup(snap)?.skipped === 2, '重新扫描后跳过数保留',
        JSON.stringify(modsGroup(snap)?.skipped))
  check(snap?.counts?.added === 1 && snap?.counts?.deleted === 1,
        '重新扫描后差异计数不变', JSON.stringify(snap?.counts))

  // 改回「完全匹配」：跳过应归零（deleted/ modified 重新参与更新）
  await clickRowChip('mods', '完全匹配')
  await call('update.strategies.set', { values: { mods: '完全匹配' } }, '提交策略草稿')
  snap = await flowState()
  check(modsRow()?.current === '完全匹配', '策略已改回「完全匹配」',
        JSON.stringify(modsRow()))
  check(modsGroup(snap)?.skipped === 0, '跳过计数归零',
        JSON.stringify(modsGroup(snap)?.skipped))
  check(await waitNoBody(new RegExp('跳过\\s*2')), '「跳过 2」标记消失')

  // ---- B. 折叠区：无需更新 / 已禁用 ----
  check(await waitBody(/无需更新（1）/), '出现「无需更新」分组')
  check(await countRows('resourcepacks') === 0, '折叠时看不到内容')
  await clickText('无需更新')
  check(await waitFor(async () => (await countRows('resourcepacks')) === 1),
        '展开「无需更新」后内容可见')
  await clickText('无需更新')
  check(await waitFor(async () => (await countRows('resourcepacks')) === 0),
        '收起后内容再次隐藏')

  // 取消勾选 → 行落进「已禁用」
  await clickText('无需更新')
  await waitFor(async () => (await countRows('resourcepacks')) === 1)
  await clickRowName('resourcepacks')
  check(await waitBody(/已禁用（1）/), '取消勾选后出现「已禁用」分组')
  check(await countRows('resourcepacks') === 0, '「已禁用」默认折叠')
  await clickText('已禁用')
  check(await waitFor(async () => (await countRows('resourcepacks')) === 1),
        '展开「已禁用」后内容可见')
  await clickRowName('resourcepacks')
  check(await waitNoBody(/已禁用（1）/), '重新勾选后「已禁用」分组消失')
  check(await waitFor(async () => (await countRows('resourcepacks')) === 1),
        '行回到「无需更新」且仍可见')
  await clickText('无需更新')
  await waitFor(async () => (await countRows('resourcepacks')) === 0)

  // ---- C. 统一策略浮层：能开、能关、不压住自己的按钮 ----
  // `.card{position:relative}` 与 `.unifyMenu{position:absolute}` 同权重，
  // 打包后谁在后谁赢：浮层被拉回文档流、`bottom:40px` 又把它顶到触发按钮上，
  // 玩家想关掉就只能点中第一个选项（= 被迫改掉全部策略）。
  {
    const trigger = page.getByRole('button', { name: '统一策略', exact: true })
    check(await trigger.count() > 0, '出现「统一策略」按钮')
    if (await trigger.count() > 0) {
      const pendingOf = async () => (await page.evaluate(() => document.body.innerText))
        .match(/(\d+) 项待应用/)?.[1] ?? '0'
      const before = await pendingOf()
      await trigger.click()
      const geo = await waitFor(async () => page.evaluate(() => {
        const btn = Array.from(document.querySelectorAll('button'))
          .find((b) => b.textContent.trim() === '统一策略')
        const menu = document.querySelector('[class*="unifyMenu"]')
        if (!btn || !menu) return null
        const bc = btn.getBoundingClientRect()
        const mx = menu.getBoundingClientRect()
        const hit = document.elementFromPoint(
          bc.left + bc.width / 2, bc.top + bc.height / 2)
        return {
          position: getComputedStyle(menu).position,
          covers: mx.top <= bc.top && mx.bottom >= bc.bottom
            && mx.left <= bc.left && mx.right >= bc.right,
          hitInside: Boolean(hit?.closest('[class*="unifyMenu"]')),
          expanded: btn.getAttribute('aria-expanded'),
          role: menu.getAttribute('role'),
        }
      }), 5000)
      check(!!geo, '点「统一策略」后浮层出现')
      check(geo?.position === 'absolute', '浮层绝对定位（不被 .card 的 relative 覆盖）',
        `position=${geo?.position}`)
      check(geo?.covers === false, '浮层不盖住触发按钮')
      check(geo?.hitInside === false, '触发按钮位置点不到浮层项')
      check(geo?.expanded === 'true', '触发按钮 aria-expanded=true')
      check(geo?.role === 'menu', '浮层 role=menu')
      await page.keyboard.press('Escape')
      check(await waitFor(async () => (await page.locator('[class*="unifyMenu"]').count()) === 0),
        'Esc 关闭统一策略浮层')
      check(await trigger.getAttribute('aria-expanded') === 'false',
        '关闭后 aria-expanded=false')
      check((await pendingOf()) === before, '开关浮层没有顺带改动任何策略',
        `待应用 ${before} → ${await pendingOf()}`)
    }
  }

  // ---- D. 更新日志抽屉 ----
  await clickText('查看更新日志', { exact: true })
  const sheet = page.locator('[role="dialog"]').last()
  await sheet.waitFor({ state: 'visible', timeout: 15000 })
  const sheetText = await sheet.innerText()
  check(/3\.0\.0/.test(sheetText), '更新日志含版本号 3.0.0', sheetText.slice(0, 80))
  check(/e2e/.test(sheetText), '更新日志正文已渲染')
  // 长 URL 曾经把正文推出抽屉右边缘（那行之后的内容都读不到）
  {
    const md = page.locator('.md-preview').last()
    check(await md.count() > 0, '更新日志用 Markdown 正文渲染')
    if (await md.count() > 0) {
      const wrap = await md.evaluate((el) => getComputedStyle(el).overflowWrap)
      check(wrap === 'anywhere', 'Markdown 正文允许长串换行', wrap)
      const spill = await md.evaluate((el) => {
        const sc = el.closest('[class*="scroll"]') ?? el.parentElement
        return sc ? sc.scrollWidth - sc.clientWidth : 0
      })
      check(spill <= 1, '长 URL 不撑破更新日志抽屉', `横向溢出 ${spill}px`)
    }
  }
  await page.keyboard.press('Escape')
  check(await waitFor(async () => !(await sheet.isVisible().catch(() => false))),
        'Esc 关闭更新日志', '')

  // ---- D. 首选项（含「界面」一栏）----
  await clickText('更多')
  await clickText('首选项', { exact: true })
  const pref = page.locator('[role="dialog"]').last()
  await pref.waitFor({ state: 'visible', timeout: 15000 })
  const prefText = await pref.innerText()
  check(/界面/.test(prefText), '首选项有「界面」一栏', prefText.replace(/\n/g, ' | ').slice(0, 120))
  // CurseForge Key 挪到这里了；端到端用 PULSES_CF_KEY="" 关掉查询，状态要如实显示
  check(prefText.includes('CurseForge API Key'), '首选项有 CurseForge API Key')
  check(/已禁用（环境变量/.test(prefText), 'CF Key 状态如实显示（端到端禁用）',
        prefText.replace(/\n/g, ' | ').slice(0, 200))
  for (const label of ['自动', '旧界面', '新界面']) {
    check(prefText.includes(label), `「界面」有「${label}」选项`)
  }
  // 真点一下：要落到配置里（不是只改了个本地 state）
  await clickText('新界面', { exact: true })
  let settings = await call('app.settings.get', {}, '读取设置')
  check(settings?.ui_mode === 'web', '选「新界面」已保存', JSON.stringify(settings?.ui_mode))
  await clickText('自动', { exact: true })
  settings = await call('app.settings.get', {}, '读取设置')
  check(settings?.ui_mode === 'auto', '改回「自动」已保存', JSON.stringify(settings?.ui_mode))
  await page.keyboard.press('Escape')
  check(await waitFor(async () => !(await pref.isVisible().catch(() => false))),
        'Esc 关闭首选项')

  // ---- E. 白名单：写入 / 回读 / 清洗 / 还原 ----
  const wlBefore = (await call('app.whitelist.get', {}, '读取白名单'))?.whitelist
  const wlSet = await call('app.whitelist.set', { items: ['mods', 'config'] },
                           '写白名单 ["mods","config"]')
  check(JSON.stringify(wlSet?.whitelist) === JSON.stringify(['mods', 'config']),
        '白名单写入结果正确', JSON.stringify(wlSet))
  const wlRead = (await call('app.whitelist.get', {}, '回读白名单'))?.whitelist
  check(JSON.stringify(wlRead) === JSON.stringify(['mods', 'config']),
        '白名单回读一致', JSON.stringify(wlRead))
  const wlDirty = await call('app.whitelist.set',
                             { items: ['../x', '', 'mods'] }, '写非法白名单')
  check(JSON.stringify(wlDirty?.whitelist) === JSON.stringify(['mods']),
        '非法项被清洗（../x、空串）', JSON.stringify(wlDirty))
  const wlAfterDirty = (await call('app.whitelist.get', {}, '回读白名单'))?.whitelist
  check(JSON.stringify(wlAfterDirty) === JSON.stringify(['mods']),
        '清洗后的值真的落盘', JSON.stringify(wlAfterDirty))
  await call('app.whitelist.set', { items: wlBefore ?? [] }, '还原白名单')
  check(JSON.stringify((await call('app.whitelist.get', {}, '回读白名单'))?.whitelist)
        === JSON.stringify(wlBefore), '白名单已还原', JSON.stringify(wlBefore))

  // ---- F. 数据库位置：读 / 改到临时目录 / 还原 ----
  const dbBefore = (await call('app.db.get', {}, '读取数据库位置'))?.path
  check(!!dbBefore && existsSync(dbBefore), '数据库路径存在', dbBefore)
  const dbAlt = join(work, 'db-alt')
  const dbSet = await call('app.db.set', { path: dbAlt }, '切到临时数据库')
  check(dbSet?.path === dbAlt, '切库返回新路径', JSON.stringify(dbSet))
  check((await call('app.db.get', {}, '回读数据库位置'))?.path === dbAlt,
        '数据库位置回读一致')
  // 库的形态是 config.json + projects/（不是单个 .db 文件）
  check(existsSync(join(dbAlt, 'config.json')) && existsSync(join(dbAlt, 'projects')),
        '临时数据库已建库', dbAlt)
  await call('app.db.set', { path: dbBefore }, '还原数据库位置')
  check((await call('app.db.get', {}, '回读数据库位置'))?.path === dbBefore,
        '数据库位置已还原', dbBefore)

  // ---- 应用 + 磁盘为准（界面说完成不算）----
  check(await page.getByRole('dialog', { name: '更新日志', exact: true }).count() === 0,
    '导入和比对阶段不自动弹日志')
  await clickText('写入更新', { exact: false })
  await closeAutoChangelog('3.0.0')
  check(await waitBody(/更新完成|已应用/, 180000), '更新应用完成')
  await sleep(400)
  const report = (await flowState())?.report
  check(report?.failed === 0, '复核 0 失败', JSON.stringify(report))
  const read = (p) => readFileSync(join(fixture.pack, p), 'utf8').replace(/\r\n/g, '\n')
  check(read('mods/old.jar') === 'NEW', 'mods 已替换')
  check(read('mods/added.jar') === 'ADDED', '新增文件已落地')
  check(!existsSync(join(fixture.pack, 'mods/gone.jar')), '本地多余文件已删除')
  check(read('config/mine.toml') === 'mine = 1\n', '玩家自己的配置没被动')
  check(read('config/sodium-options.json') === '{"render_distance": 8}\n',
        '智能剔除保护生效')
  check(read('resourcepacks/keep.zip') === 'PK-KEEP', '无需更新的文件没被重写')
  await page.screenshot({ path: join(work, 'e2e.png') })

  // ---- G. 开发者端：导入 → 选项 → 导出 ----
  await clickText('开发者', { exact: true })
  check(await waitBody(/第一步 · 选择导出内容/), '切到开发者视图')

  // 识别在后台跑：等 phase 离开 loading，别用"标题一直在"的页面文案当判据。
  // 还要等这一次操作真的落地：刚点完时后端可能还是上一次/初始快照，
  // 只看 phase !== 'loading' 会立刻返回旧状态（CI 上就撞过：实例还没识别完
  // 就断言 mode=instance）。predicate 用来确认是"这次"的结果。
  const waitDevIdle = (ok, timeout = 60000) => waitFor(async () => {
    const d = await devState()
    return d && d.phase !== 'loading' && ok(d) ? d : null
  }, timeout)

  // STEP 1 = 整合包定位，主路径是本地实例目录（不用先让启动器导出）
  await setPicks([fixture.pack])
  await clickText('开发者端整合包定位', { exact: true })
  let dev = await waitDevIdle((d) => d.mode === 'instance' && Boolean(d.instance?.root))
  check(dev?.mode === 'instance' && Boolean(dev?.instance?.root),
        '开发者定位本地实例', JSON.stringify(dev?.mode))
  check((dev?.strategies ?? []).length >= 2, '开发者列出更新范围',
        JSON.stringify((dev?.strategies ?? []).map((r) => r.name)))

  // 同一个入口也认启动器导出的包
  await setPicks([fixture.zip])
  await clickText('开发者端整合包定位', { exact: true })
  dev = await waitDevIdle((d) => d.mode === 'zip' && d.source?.name === 'E2EPack.zip')
  check(dev?.mode === 'zip' && dev?.source?.name === 'E2EPack.zip',
        '导出包也认（zip）', JSON.stringify(dev?.source))

  // 误拖更新包：要明确拒绝，而且不能把已有来源弄丢
  const rejected = await invoke('dev.open', { path: fixture.update })
  check(rejected?.ok === false && rejected?.error?.code === 'IS_UPDATE_PACK',
        '更新包被明确拒绝', JSON.stringify(rejected?.error?.code))
  dev = await devState()
  check(dev?.mode === 'zip' && Boolean(dev?.source), '拒绝后来源没丢',
        JSON.stringify({ mode: dev?.mode, source: dev?.source }))
  // 第一步标题本身包含「导出内容」，这里只确认旧的独立面板不再出现
  check(!(await bodyText()).includes('「导出内容」'), '旧的「导出内容」面板已移除')

  // ---- 特殊导出选项：扫到才出现，默认一个都不勾 ----
  mkdirSync(join(fixture.pack, 'screenshots'), { recursive: true })
  writeFileSync(join(fixture.pack, 'optionsof.txt'), 'fov:90\n')
  writeFileSync(join(fixture.pack, 'mods', 'extra.jar.disabled'), 'DISABLED')
  writeFileSync(join(fixture.pack, 'screenshots', 'shot.png'), 'PNG')
  await setPicks([fixture.pack])
  await clickText('开发者端整合包定位', { exact: true })
  dev = await waitDevIdle((d) => ['optifine', 'mods-disabled', 'screenshots']
    .every((k) => (d.specials ?? []).some((x) => x.key === k)))
  const specialKeys = (dev?.specials ?? []).map((x) => x.key)
  check(['optifine', 'mods-disabled', 'screenshots'].every((k) => specialKeys.includes(k)),
        '特殊导出选项只列出扫到的内容', JSON.stringify(specialKeys))
  check((dev?.specials ?? []).every((x) => x.checked === false),
        '特殊导出选项默认都不勾', JSON.stringify((dev?.specials ?? []).map((x) => [x.key, x.checked])))
  check(await waitBody(/特殊导出选项/), '右栏出现「特殊导出选项」')
  {
    const rows = Object.fromEntries((dev?.strategies ?? []).map((r) => [r.name, r]))
    check(!!rows['optionsof.txt'] && rows['optionsof.txt'].excluded === true,
      '没勾之前特殊文件只展示、不导出', JSON.stringify(rows['optionsof.txt']))
  }

  // 勾上 → 重扫后 optionsof.txt 出现在更新范围；再关掉恢复原样
  const waitDev = (fn) => waitFor(async () => {
    const d = await devState()
    return d && fn(d) ? d : null
  }, 60000)
  await clickText('OptiFine 画质设置')
  dev = await waitDev((d) => (d.specials ?? []).find((x) => x.key === 'optifine')?.checked === true)
  check(!!dev, '勾选特殊选项后状态回写')
  {
    const row = (dev?.strategies ?? []).find((r) => r.name === 'optionsof.txt')
    check(!!row && row.excluded === false,
      '勾选后文件进入更新范围', JSON.stringify(row))
  }
  await clickText('OptiFine 画质设置')
  dev = await waitDev((d) => (d.specials ?? []).find((x) => x.key === 'optifine')?.checked === false)
  {
    const row = (dev?.strategies ?? []).find((r) => r.name === 'optionsof.txt')
    check(!!row && row.excluded === true, '取消后文件退出更新范围', JSON.stringify(row))
  }

  // 排除 config（点目录名）—— 快照到了不代表行已经画出来
  await waitRow('config')
  await clickRowName('config')
  await clickText('下一步：设置策略', { exact: false })
  check(await waitBody(/第二步 · 更新策略与确认/), '进入策略确认')
  dev = await waitDev((d) => (d.strategies ?? []).find((r) => r.name === 'config')?.excluded === true)
  check(!!dev, '目录可被排除（config）')
  // 改策略
  await waitRow('mods')
  await clickRowChip('mods', '替换重名')
  dev = await waitDev((d) => (d.strategies ?? []).find((r) => r.name === 'mods')?.current === '替换重名')
  check(!!dev, '开发者策略可改（mods → 替换重名）')
  // 导出选项：旧「最小体积」已隐藏，只保留明确的 EAPK2 格式开关
  check(await page.getByText('压缩到最小体积', { exact: true }).count() === 0,
        '不再显示误导性的旧压缩名称')
  await clickText('EAPK2 高压缩', { exact: false })
  dev = await waitDev((d) => d.options?.super_compress === true)
  check(!!dev, 'EAPK2 高压缩可切换')
  await clickText('EAPK2 高压缩', { exact: false })
  await waitDev((d) => d.options?.super_compress === false)

  // ---- 子项悬浮层：悬停展开；安全三角由独立浏览器测试覆盖 ----
  const group = page.locator('[data-scope-row="resourcepacks"]')
  const packRow = group.getByRole('button', { name: 'resourcepacks', exact: true })
  check(await packRow.getAttribute('aria-expanded') === 'false', '资源包子项默认收起')
  await packRow.hover()
  await page.waitForTimeout(260)
  const layer = page.locator('[data-kind="sub"]')
  await layer.waitFor({ state: 'visible' })
  check(await packRow.getAttribute('aria-expanded') === 'true', '资源包悬停展开子项')
  // 悬停已展开时点行名 = 钉住（保持展开），再点一次才收起。
  // 旧行为是"悬停打开后点一下就关"：鼠标刚停下就点的用户会看到浮层闪没
  // （真机端到端偶发踩到）。用 dispatchEvent 直接点元素，避开浮层遮挡的干扰。
  await packRow.dispatchEvent('click')
  await page.waitForTimeout(220)
  check(await packRow.getAttribute('aria-expanded') === 'true',
        '悬停展开后点击行名仍是展开（钉住）')
  await packRow.dispatchEvent('click')
  await page.waitForTimeout(220)
  check(await packRow.getAttribute('aria-expanded') === 'false',
        '钉住状态下再点行名才收起')
  await page.mouse.move(4, 4)
  await packRow.hover()
  await page.waitForTimeout(260)
  await layer.waitFor({ state: 'visible' })
  const layerText = await layer.innerText()
  check(layerText.includes('资源包') && layerText.includes('keep.zip'),
        '浮层列出资源包里的每一项', layerText.slice(0, 120))
  check(layerText.includes('全选') && layerText.includes('父级'),
        '浮层带全选与父级策略提示')

  // 取消一项：计数回到 0/1，快照里 checked=false
  await layer.locator('button[aria-label="导出 keep.zip"]').click()
  dev = await waitDev((d) => {
    const row = (d.strategies ?? []).find((r) => r.name === 'resourcepacks')
    return row?.subs?.find((s) => s.name === 'keep.zip')?.checked === false
  })
  check(!!dev, '子项可以单独取消导出')
  check(await waitFor(async () =>
    (await packRow.evaluate((el) => el.parentElement?.innerText ?? '')).includes('0/1'), 3000),
        '父条目的已选计数同步（0/1）')

  // 单独给这一项设置策略：跳过重名
  await layer.locator('button', { hasText: /^跳过重名$/ }).first().click()
  dev = await waitDev((d) => {
    const row = (d.strategies ?? []).find((r) => r.name === 'resourcepacks')
    return row?.subs?.find((s) => s.name === 'keep.zip')?.strategy === '跳过重名'
  })
  check(!!dev, '子项可以单独设置更新策略')

  // 全选：全部回到导出状态
  await layer.locator('button', { hasText: '全选' }).first().click()
  dev = await waitDev((d) => {
    const row = (d.strategies ?? []).find((r) => r.name === 'resourcepacks')
    return row?.subs?.every((s) => s.checked) === true
  })
  check(!!dev, '浮层「全选」可用')

  await page.keyboard.press('Escape')
  await layer.waitFor({ state: 'hidden' })
  check(await packRow.getAttribute('aria-expanded') === 'false', 'Esc 收起悬浮子项')
  await packRow.hover()
  await page.waitForTimeout(260)
  await layer.waitFor({ state: 'visible' })
  check(await layer.getByRole('switch', { name: '导出 keep.zip', exact: true }).getAttribute('aria-checked') === 'true',
    '再次展开保留子项勾选')

  // ---- 更新日志：长按钮 → 独立窗口，所见即所得 ----
  await clickText('编写更新日志', { exact: true })
  // 判据必须是"抽屉里有可编辑正文"，不能靠文案：长按钮上本来就有「所见即所得」
  check(await waitFor(async () =>
    (await page.locator('[role="dialog"] [contenteditable="true"]').count()) === 1, 20000),
    '更新日志编辑器打开')
  await page.locator('[contenteditable="true"]').first().click()
  await page.keyboard.type('导出夹具')
  await page.keyboard.press('Enter')
  await clickText('无序列表', { exact: true })        // 工具栏：无序列表
  await page.keyboard.type('开发者端')
  await sleep(300)
  await clickText('预览', { exact: true })
  check(await waitBody(/导出夹具/), '预览里能看到刚写的内容')
  await clickText('Markdown', { exact: true })
  const md = await page.locator('textarea').last().inputValue()
  check(md.includes('导出夹具') && md.includes('开发者端'),
        'Markdown 原文同步（两种视图同一份内容）', md)
  await clickText('保存并关闭', { exact: true })
  const changelog = md
  dev = await waitDev((d) => (d.changelog ?? '').includes('导出夹具'))
  check(!!dev, '更新日志写回后端', JSON.stringify(dev?.changelog))
  check(await waitFor(async () => (await page.getByRole('button', { name: '编写更新日志', exact: true }).innerText()).includes('导出夹具')),
    '保存后日志摘要同步')
  await clickText('编写更新日志', { exact: true })
  const editDialog = page.getByRole('dialog', { name: '更新日志', exact: true })
  check(await waitFor(async () => (await editDialog.locator('[contenteditable="true"]').innerText()).includes('开发者端')),
    '重新打开日志内容保留')
  await editDialog.getByRole('button', { name: '保存并关闭', exact: true }).click()
  await editDialog.waitFor({ state: 'hidden' })
  // 输出位置（走 pick_path 的 save 分支）+ 开始制作
  const outFile = join(work, 'dev-out', 'E2EExport.eapack')
  await setPicks([outFile])
  await clickText('位置…', { exact: true })
  check(await waitFor(async () => {
    const v = await page.locator('input[placeholder="输出文件名"]').inputValue()
    return v === 'E2EExport.eapack'
  }), '输出文件名已回填', outFile)
  await clickText('开始制作更新包', { exact: true })
  check(await waitBody(/已生成：/, 120000), '开发者导出完成（完成态可见）')
  check(existsSync(outFile) && statSync(outFile).size > 500,
        '导出的 .eapack 存在', outFile)
  artifacts.exported = outFile
  artifacts.exportChangelog = changelog
  dev = await devState()
  check(dev?.phase === 'done' && dev?.outPath === outFile,
        '开发者完成态（快照）', JSON.stringify({ phase: dev?.phase, out: dev?.outPath }))

  // ---- 暂停（收尾用例）：扫描之后被外部改动 ----
  await clickText('玩家', { exact: true })
  // 等玩家视图真的挂上再继续：以前等 /更新策略/，开发者的
  // 「第二步 · 更新策略与确认」也匹配，角色切换还没完成/被拒时测试照样往下走，
  // 后面在开发者视图里等暂停条（只在玩家视图里）必然超时。
  check(await waitFor(async () =>
    (await page.locator('[aria-label="玩家端定位整合包"]').count()) > 0, 15000),
  '切回玩家视图')
  await call('pack.scan', {}, '重新扫描（暂停用例准备）')
  await waitScanDone()
  const jarBefore = readFileSync(join(fixture.pack, 'mods/old.jar'), 'utf8')
  writeFileSync(join(fixture.pack, 'config/shipped.toml'), 'tampered = true\n')
  await call('update.apply', {}, '开始更新（此时磁盘已被改过）')
  // 60s：慢机器/无桌面会话里"开始更新 → 检测外部改动 → 暂停"曾经卡到 30s 以上，
  // 30s 阈值把一条真的能用的产品判定成失败（失败时把状态一起打出来，别再靠猜）。
  const pausedShown = await waitFor(async () =>
    /更新已暂停/.test(await bodyText()), 60000)
  if (!pausedShown) {
    const snap = await flowState().catch(() => null)
    console.log('  暂停没显示时的后端状态：' + JSON.stringify(snap?.paused ?? null))
    const text = await bodyText().catch(() => '')
    console.log('  页面文字尾部：' + text.slice(-900))
    await page.screenshot({ path: 'e2e-pause-missing.png', fullPage: false })
        .catch(() => {})
  }
  check(!!pausedShown, '检测到外部改动后暂停并提示')
  const pausedSnap = await flowState()
  check(pausedSnap?.paused?.stage === 'start' &&
        (pausedSnap?.paused?.count ?? 0) >= 1, '暂停状态带原因与文件',
        JSON.stringify(pausedSnap?.paused))
  check(readFileSync(join(fixture.pack, 'mods/old.jar'), 'utf8') === jarBefore,
        '暂停期间没有改动任何文件')
  await clickText('继续更新', { exact: true, timeout: 30000 })
  const resumed = await waitFor(async () =>
    /更新完成/.test(await bodyText()), 120000)
  check(!!resumed, '选择继续后更新完成')
  const afterPause = await flowState()
  check((afterPause?.paused ?? null) === null, '完成后暂停条消失')
  check((await flowState())?.phase === 'done', '继续后流程走到完成态')
}

// ----------------------------------------------------------------------
// 真下载套件
// ----------------------------------------------------------------------
const barPct = () => page.evaluate(() => {
  const btn = document.querySelector('button[title="点击查看并行槽位"]')
  if (!btn) return null
  const widths = Array.from(btn.querySelectorAll('span'))
    .map((s) => parseFloat(s.style.width || ''))
    .filter((n) => Number.isFinite(n))
  return widths.length ? Math.max(...widths) : null
})

const slotBusy = () => page.evaluate(() => Array.from(
  document.querySelectorAll('[data-idle]'))
  .filter((r) => r.getAttribute('data-idle') === 'false')
  .map((r) => (r.innerText || '').replace(/\s+/g, ' ').trim()))

async function openSlots() {
  const bar = page.locator('button[title="点击查看并行槽位"]')
  if (await bar.count()) {
    await bar.first().click({ timeout: 5000 }).catch(() => {})
    await sleep(120)
  }
}

async function dismissDialogIfAny(timeout = 3000) {
  const ok = page.getByRole('button', { name: '好', exact: true })
  await ok.first().waitFor({ state: 'visible', timeout }).catch(() => {})
  if (await ok.count()) {
    await ok.first().click({ timeout: 5000 }).catch(() => {})
    await sleep(120)
  }
}

async function downloadSuite() {
  await page.waitForSelector('aside', { timeout: 30000 })
  check(true, '界面渲染')

  await setPicks([fixture.pack])
  await clickText('定位整合包')
  check(await waitBody(new RegExp(fixture.pack.split(/[\\/]/).pop())), '定位整合包')

  await setPicks([fixture.update])
  await clickStep('STEP 2')
  check(await waitBody(/E2EPackDL-a\.eapack/), '导入更新包（带 URL 文件）')

  
  const scan1 = await waitScanDone()
  check(!!scan1 && (scan1.strategies?.length ?? 0) > 0, '比对完成', JSON.stringify(scan1?.phase))
  await waitBody(/e2e-big\.jar/, 30000)      // 等新条目真的画出来
  const snap = (await waitScanDone()) ?? (await flowState())
  check(snap?.counts?.added === 4, '比对出 4 个新增文件',
        JSON.stringify(snap?.counts))
  check((snap?.groups ?? []).some((g) => g.items.some((i) => i.path.endsWith('e2e-big.jar'))),
        '要下载的大文件出现在变更列表')

  // ---- H：确认更新 → 日志自动弹出（可关，不中止后台） → 边下边采样 ----
  check(await page.getByRole('dialog', { name: '更新日志', exact: true }).count() === 0,
    '比对完成时尚未弹日志')
  await clickText('写入更新', { exact: false })
  await closeAutoChangelog('3.1.0')
  const seen = { barMid: 0, slots: new Set(), hints: new Set(), guard: null, done: false }
  const t0 = Date.now()
  let opened = false
  let guardChecked = false
  while (Date.now() - t0 < 180000) {
    const pct = await barPct()
    if (pct !== null && pct > 0 && pct < 100) seen.barMid++
    if (!opened && pct !== null) {
      opened = true
      await openSlots()
    }
    if (opened) {
      const busy = await slotBusy()
      busy.forEach((s) => seen.slots.add(s))
      // 确认真的在下载之后，再问"能不能关窗"：下载点关闭必须被拦住
      if (!guardChecked && (seen.barMid > 0 || busy.length > 0)) {
        guardChecked = true
        const guard = await closeGuard()
        seen.guard = guard?.data
        if (seen.guard?.blocked) await dismissDialogIfAny()
      }
    }
    const body = await bodyText()
    const hit = body.match(/下载 \d+\/\d+|正在下载/)
    if (hit) seen.hints.add(hit[0])
    if (/更新完成|已应用/.test(body)) { seen.done = true; break }
    await sleep(60)
  }
  check(seen.done, '下载 + 应用完成')
  check(seen.barMid > 0, '进度条出现过下载中的进度', `采样 ${seen.barMid} 次`)
  check(seen.slots.size > 0, '槽位面板出现过活动槽位',
        JSON.stringify([...seen.slots].slice(0, 3)))
  check(seen.hints.size > 0, '提示文案有下载进度', JSON.stringify([...seen.hints]))
  check(seen.guard?.blocked === true, '下载中关闭守卫拦截（can_close=False）',
        JSON.stringify(seen.guard))

  const report = (await flowState())?.report
  check(report?.failed === 0, '复核 0 失败', JSON.stringify(report))
  for (const f of fixture.files) {
    const target = join(fixture.pack, f.path)
    check(existsSync(target) && sha256(target) === f.sha256,
          `下载并落地：${f.name}（${f.size} B）`, target)
  }
  check(readFileSync(join(fixture.pack, 'mods/e2e-inpack.jar'), 'utf8') === 'INPACK',
        '包内文件照常落地')
  check(existsSync(join(fixture.pack, 'config/e2e-dl.toml')), '配置随包落地')
  const guardAfter = await closeGuard()
  check(guardAfter?.data?.blocked === false, '空闲时关闭守卫放行',
        JSON.stringify(guardAfter?.data))
  await page.screenshot({ path: join(work, 'download.png') })

  // ---- H2：下载中中止 → 状态不卡死 → 续传完成 ----
  await call('update.clear', {}, '清空上一轮比对')
  await setPicks([fixture.abortPack])
  await clickText('定位整合包')
  check(await waitBody(new RegExp(fixture.abortPack.split(/[\\/]/).pop())),
        '定位第二个整合包')
  await setPicks([fixture.abortUpdate])
  await clickStep('STEP 2')
  check(await waitBody(/E2EPackDL-b\.eapack/), '导入续传用更新包')
  
  const scan2 = await waitScanDone()
  check(!!scan2 && (scan2.strategies?.length ?? 0) > 0, '比对完成（续传包）',
        JSON.stringify(scan2?.phase))
  // 上一轮的变更树可能还没被替换掉：等这一轮独有的条目出现
  check(await waitBody(/e2e-abort-big\.jar/, 30000), '变更列表已换成续传包内容')
  await clickText('写入更新', { exact: false })
  await closeAutoChangelog('3.1.1')
  // 下载态的唯一可靠信号：主按钮变成「取消下载」（界面必须能取消）
  const started = await waitFor(async () =>
    (await buttonLabels()).includes('停止下载'), 20000)
  check(!!started, '进入下载态（主按钮变成「停止下载」）')
  page.once('dialog', (d) => d.accept())
  await clickText('停止下载', { exact: true })
  check(await waitBody(/已请求中止/, 10000), '中止请求已送到后端')
  const stopped = await waitFor(async () => {
    const st = (await invoke('flow.state'))?.data?.phase
    return st === 'idle' || st === 'done' ? st : null
  }, 40000)
  check(stopped === 'idle', '中止后状态回到空闲（不卡死）', JSON.stringify(stopped))
  const afterAbort = await flowState()
  // 主动停止不是失败：不进待补入，也不会被"放弃"永久剔除
  check((afterAbort?.pending ?? []).length === 0, '主动停止不产生待补入',
        JSON.stringify(afterAbort?.pending))
  check(await waitBody(/已停止下载/), '界面提示已停止下载')
  check(!(await waitBody(/还差 \d+ 个文件/)), '停止后不显示"还差文件"')
  check(((afterAbort?.resume?.total ?? 0) > 0), '停止后仍保留续传记录',
        JSON.stringify(afterAbort?.resume))
  const guardAborted = await closeGuard()
  check(guardAborted?.data?.blocked === false, '中止后可以正常关窗（守卫放行）',
        JSON.stringify(guardAborted?.data))

  // 续传：重新比对 → 自动继续下载 → 应用
  const doneBefore = ((await bodyText()).match(/更新完成/g) ?? []).length
  await call('update.resume', {}, '继续上次的更新')
  check(await waitFor(async () =>
    ((await bodyText()).match(/更新完成/g) ?? []).length > doneBefore, 180000),
        '续传后更新完成')
  const abortFile = join(fixture.abortPack, fixture.abortFile.path)
  check(existsSync(abortFile) && sha256(abortFile) === fixture.abortFile.sha256,
        '续传后文件字节与源一致', abortFile)
  const report2 = (await flowState())?.report
  check(report2?.failed === 0, '续传后复核 0 失败', JSON.stringify(report2))
  artifacts.downloaded = fixture.files.map((f) => join(fixture.pack, f.path))
  artifacts.aborted = abortFile
}

try {
  await page.goto(url, { waitUntil: 'load' })
  if (suite === 'download') await downloadSuite()
  else await basicSuite()
} catch (err) {
  check(false, `套件（${suite}）异常中断`, String(err).slice(0, 400))
  try { await page.screenshot({ path: join(work, `fail-${suite}.png`) }) } catch { /* 忽略 */ }
}

writeFileSync(join(work, 'artifacts.json'),
              JSON.stringify(artifacts, null, 2), 'utf-8')
check(errors.filter((e) => !/ERR_ABORTED|net::ERR/.test(e)).length === 0,
      '无控制台错误', errors.join(' | ').slice(0, 400))
await browser.close()
console.log(failed ? `\n${failed} 项失败` : '\n全部通过')
process.exit(failed ? 1 : 0)
