import { useEffect, useRef, useState } from 'react'
import { invoke } from '@/bridge'
import { AnimatePresence, motion } from 'framer-motion'
import { pickPath } from '@/bridge'
import type { AppState, FlowSnapshot } from '@/bridge/protocol'
import { useApp } from '@/store/app'
import { usePlayer } from '@/store/player'
import { useUi } from '@/store/ui'
import DropZone from './DropZone'
import StrategyCard from './StrategyCard'
import ChangeTree from './ChangeTree'
import ProgressBar from './ProgressBar'
import LogPanel from './LogPanel'
import MainButton from './MainButton'
import SlotPanel from './SlotPanel'
import PendingBanner from './PendingBanner'
import PauseBanner from './PauseBanner'
import styles from './PlayerView.module.css'

export default function PlayerView() {
  const connected = useApp((s) => s.connected)
  const flow = useApp((s) => s.state?.flow)
  const applyFlow = usePlayer((s) => s.applyFlow)
  const pushToast = useApp((s) => s.pushToast)
  const openSheet = useUi((s) => s.openSheet)
  const progress = useApp((s) => s.progress)
  const setProgress = usePlayer((s) => s.setProgress)
  const bytes = useApp((s) => s.bytes)
  const resetTransfers = useApp((s) => s.resetTransfers)

  // 后端快照是唯一事实来源：连上桥就覆盖本地演示态
  useEffect(() => {
    if (flow) applyFlow(flow)
  }, [flow, applyFlow])

  useEffect(() => {
    if (connected && flow?.phase === 'idle' && !progress) resetTransfers()
  }, [connected, flow?.phase, progress, resetTransfers])

  // 进度条只认后端推来的 progress：以前这里没人接，条一直停在演示态的 100%
  useEffect(() => {
    if (!progress) {
      if (connected) setProgress(null)      // 真有桥但还没开始：不显示假进度
      return
    }
    const pct =
      progress.percent === null || progress.percent === undefined
        ? null
        : Math.round(Math.max(0, Math.min(1, progress.percent)) * 100)
    setProgress(pct)
  }, [progress, connected, setProgress])
  const pack = useApp((s) => s.state?.pack)
  const updatePack = usePlayer((s) => s.updatePack)
  const hint = usePlayer((s) => s.hint)
  const hintLevel = usePlayer((s) => s.hintLevel)
  const phase = usePlayer((s) => s.phase)
  const groups = usePlayer((s) => s.groups)
  const indexPercent = usePlayer((s) => s.indexPercent)
  const paused = usePlayer((s) => s.paused)
  const slotsOpen = usePlayer((s) => s.slotsOpen)
  const pendingCount = usePlayer((s) => s.pendingCount)
  const pendingMode = usePlayer((s) => s.pendingMode)
  const toggleSlots = usePlayer((s) => s.toggleSlots)
  const setHint = usePlayer((s) => s.setHint)
  const [showTree, setShowTree] = useState(true)
  const setState = useApp((s) => s.setState)
  const strategyCommit = useRef<() => Promise<boolean>>(async () => true)
  const [pendingChangelog, setPendingChangelog] = useState<string | null>(null)
  const [strategyBusy, setStrategyBusy] = useState(false)
  const [clearBusy, setClearBusy] = useState(false)
  const [importBusy, setImportBusy] = useState(false)
  const [locateBusy, setLocateBusy] = useState(false)
  const patchState = useApp((s) => s.patchState)

  // 续传会先重新比对，再进入下载；按阶段展示，不能用接口回包前的旧状态判断。
  useEffect(() => {
    if (!pendingChangelog || flow?.update?.path !== pendingChangelog) return
    if (!flow.changelog || flow.error) {
      setPendingChangelog(null)
      return
    }
    if (flow.phase === 'download' || flow.phase === 'apply' || flow.phase === 'done') {
      setPendingChangelog(null)
      openSheet('changelog')
    }
  }, [pendingChangelog, flow?.update?.path, flow?.phase, flow?.changelog, flow?.error, openSheet])

  const onUpdateStarted = () => {
    // API 回包和事件泵独立，直接读当前后端快照以覆盖刚恢复更新包的情况。
    void invoke<FlowSnapshot>('flow.state').then((current) => {
      patchState({ flow: current })
      if (current.changelog && current.update) setPendingChangelog(current.update.path)
    }).catch((err: unknown) => {
      pushToast(err instanceof Error ? err.message : '读取更新日志失败，可点击下方按钮重试', 'error')
    })
  }

  /** 只有状态行还停在我们写的那句时才替换，避免覆盖更新的流程提示。 */
  const restoreHintIf = (expect: string, text: string) => {
    if (usePlayer.getState().hint === expect) setHint(text, 'info')
  }

  const onLocatePack = async () => {
    if (!connected || locateBusy) return
    setLocateBusy(true)
    setHint('正在定位整合包…', 'info')
    try {
      const path = await pickPath('file', '')
      if (!path) {
        // 取消：只在状态行仍是本次操作写的那句时回填。等待期间可能有新的
        // flow 事件写好"比对完成…"，用旧闭包无条件覆盖会把真状态盖掉。
        restoreHintIf('正在定位整合包…',
          pack ? '已取消选择，仍在使用当前整合包' : '先定位整合包，再拖入更新包')
        return
      }
      const res = await invoke<{ state: AppState }>('app.pick_pack', { path })
      if (res.state) {
        setState(res.state)
        setHint('整合包已定位，可以拖入更新包了', 'info')
      }
    } catch (err) {
      pushToast(err instanceof Error ? err.message : '定位失败', 'error')
      setHint('定位失败，请重新选择整合包', 'error')
    } finally {
      setLocateBusy(false)
    }
  }

  const onPickUpdate = async () => {
    if (!connected || importBusy) return
    setImportBusy(true)
    setHint('正在读取更新包…', 'info')
    try {
      const path = await pickPath('file', '')
      if (!path) {
        restoreHintIf('正在读取更新包…',
          updatePack ? '已取消选择，仍在用当前的更新包'
            : '拖入或选择 .eapack / .mrpack 更新包')
        return
      }
      await invoke('update.pick', { path })
      setHint(`已导入更新包：${path.split(/[\\/]/).pop()}，正在比对…`, 'info')
      if (pack) await invoke('pack.scan')
    } catch (err) {
      pushToast(err instanceof Error ? err.message : '导入失败', 'error')
      setHint('更新包导入失败，请重试', 'error')
    } finally {
      setImportBusy(false)
    }
  }

  const onClearUpdate = async () => {
    if (!connected || !updatePack || clearBusy) return
    if (!window.confirm('清空更新包和当前比对结果？')) return
    setClearBusy(true)
    try {
      await invoke('update.clear')
    } catch (err) {
      pushToast(err instanceof Error ? err.message : '清空失败，请重试', 'error')
    } finally {
      setClearBusy(false)
    }
  }

  const toggleChecked = async (name: string) => {
    if (!connected || strategyBusy) return
    const row = flow?.strategies.find((r) => r.name === name)
    setStrategyBusy(true)
    try {
      await invoke('update.strategy.set', { name, checked: !(row?.checked ?? true) })
    } catch (err) {
      pushToast(err instanceof Error ? err.message : '保存勾选失败，请重试', 'error')
    } finally {
      setStrategyBusy(false)
    }
  }

  const transfer = Object.values(bytes).reduce(
    (acc, item) => ({
      done: acc.done + (item.done || 0),
      total: acc.total + (item.total || 0),
      speed: acc.speed + (item.speed || 0),
    }),
    { done: 0, total: 0, speed: 0 },
  )
  const fmtBytes = (n: number) => {
    if (!n) return '0 B'
    const units = ['B', 'KB', 'MB', 'GB']
    let v = n; let i = 0
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1 }
    return `${v.toFixed(v >= 10 ? 0 : 1)} ${units[i]}`
  }
  const hasDiff = showTree && groups.some((g) => g.items.length > 0)
  const placeholderText = pack
    ? (updatePack ? '更新包已导入，点「比对变更」查看要改哪些文件' : '拖入更新包后，这里会列出要新增/修改/删除的文件')
    : '先在右侧「定位整合包」选一个实例，再拖入更新包'
  // 后端进度文案优先：玩家看到的"正在下载/正在应用/更新完成"都来自这里
  const liveHint =
    phase !== 'idle' || (progress?.percent ?? 0) >= 1
      ? progress?.message || hint
      : hint

  return (
    <div className={styles.page}>
      <section className={styles.left}>
        <div className={styles.dropWrap}>
          <DropZone
            step="STEP 1"
            title={locateBusy ? '正在定位…' : pack ? pack.name : '定位整合包'}
            subtitle={pack ? '点击更换实例' : '实例目录 / 整合包文件'}
            hint={locateBusy ? '正在读取目录' : pack ? undefined : '或点击选择'}
            height={104}
            locked={locateBusy}
            onPick={onLocatePack}
            ariaLabel="玩家端定位整合包"
            dropTarget="pack"
          />
          <DropZone
            step="STEP 2"
            title={updatePack ? `更新包：${updatePack.name}` : '拖入更新包'}
            subtitle={updatePack ? undefined : '支持 .zip / .eapack'}
            hint={updatePack ? undefined : '或点击选择'}
            height={112}
            highlight={!updatePack}
            dropTarget="update"
            locked={importBusy}
            onPick={onPickUpdate}
          />
          <div className={styles.clearRow}>
            <button
              className="btn btn-ghost"
              style={{ height: 28, fontSize: 11.5 }}
              onClick={onClearUpdate}
              disabled={!updatePack || clearBusy}
            >
              {clearBusy ? '清空中…' : '清空'}
            </button>
          </div>
        </div>

        <StrategyCard
          onToggle={connected ? toggleChecked : undefined}
          busy={strategyBusy}
          registerCommit={(fn) => { strategyCommit.current = fn }}
        />

        <MainButton
          onScanToggle={() => setShowTree((v) => !v)}
          beforeConfirm={() => strategyCommit.current()}
          onUpdateStarted={onUpdateStarted}
        />
      </section>

      <section className={styles.right}>
        <div className={styles.treeArea}>
          <AnimatePresence initial={false}>
            {paused ? (
              <motion.div
                key="paused"
                className={styles.pendingSlot}
                initial={{ opacity: 0, y: -6 }}
                animate={{ opacity: 1, y: 0 }}
                exit={{ opacity: 0, y: -6 }}
                transition={{ type: 'spring', stiffness: 320, damping: 30 }}
              >
                <PauseBanner />
              </motion.div>
            ) : null}
          </AnimatePresence>
          <AnimatePresence mode="wait" initial={false}>
            {pendingCount > 0 && pendingMode ? (
              <motion.div
                key="pending"
                className={styles.pendingSlot}
                initial={{ opacity: 0, y: 6 }}
                animate={{ opacity: 1, y: 0 }}
                exit={{ opacity: 0, y: -6 }}
                transition={{ type: 'spring', stiffness: 320, damping: 30 }}
              >
                <PendingBanner count={pendingCount} mode={pendingMode} />
              </motion.div>
            ) : null}
            {hasDiff ? (
              <motion.div
                key="tree"
                className={styles.treeSlot}
                initial={{ opacity: 0, y: 8 }}
                animate={{ opacity: 1, y: 0 }}
                exit={{ opacity: 0, y: -8 }}
                transition={{ type: 'spring', stiffness: 320, damping: 30 }}
              >
                <ChangeTree />
              </motion.div>
            ) : (
              <motion.div
                key="placeholder"
                className={`card ${styles.placeholder}`}
                initial={{ opacity: 0 }}
                animate={{ opacity: 1 }}
                exit={{ opacity: 0 }}
              >
                <span>{placeholderText}</span>
              </motion.div>
            )}
          </AnimatePresence>
        </div>

        <AnimatePresence initial={false}>
          {indexPercent !== null && (
            <motion.div
              className={styles.progressRow}
              initial={{ opacity: 0, height: 0 }}
              animate={{ opacity: 1, height: 'auto' }}
              exit={{ opacity: 0, height: 0 }}
              transition={{ duration: 0.2, ease: [0.22, 1, 0.36, 1] }}
            >
              <ProgressBar onClick={toggleSlots} />
              {transfer.total > 0 && (
                <div className={styles.transferMeta}>
                  {fmtBytes(transfer.done)} / {fmtBytes(transfer.total)}
                  {transfer.speed > 0 ? ` · ${fmtBytes(transfer.speed)}/s` : ''}
                  {indexPercent !== null ? ` · ${indexPercent}%` : ''}
                </div>
              )}
            </motion.div>
          )}
        </AnimatePresence>

        {liveHint && (
          <div className={styles.hint} data-level={hintLevel} role="status" aria-live="polite">
            {liveHint}
          </div>
        )}

        <AnimatePresence initial={false}>
          {slotsOpen && (
            <motion.div
              initial={{ opacity: 0, height: 0 }}
              animate={{ opacity: 1, height: 'auto' }}
              exit={{ opacity: 0, height: 0 }}
              transition={{ type: 'spring', stiffness: 300, damping: 32 }}
              style={{ overflow: 'hidden' }}
            >
              <SlotPanel onClose={toggleSlots} />
            </motion.div>
          )}
        </AnimatePresence>

        <LogPanel />

        <div className={styles.footRow}>
          <button
            className="btn"
            style={{ height: 36, padding: '0 18px' }}
            onClick={() => openSheet('changelog')}
          >
            查看更新日志
          </button>
          <span className={styles.packHint}>
            {pack ? `${pack.name} · ${pack.fileCount ?? 0} 个模组` : '尚未定位整合包'}
            {phase !== 'idle' ? ` · ${phase}` : ''}
          </span>
        </div>
      </section>
    </div>
  )
}
