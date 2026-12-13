import { useEffect, useRef, useState } from 'react'
import { invoke } from '@/bridge'
import { useApp } from '@/store/app'
import { useUi } from '@/store/ui'
import Sheet from './Sheet'

/** 白名单：这些顶层目录会被逐文件比对（能删掉新版已移除的文件）。 */
export default function WhitelistSheet() {
  const open = useUi((s) => s.sheet) === 'whitelist'
  const close = useUi((s) => s.closeSheet)
  const connected = useApp((s) => s.connected)
  const pushToast = useApp((s) => s.pushToast)
  const [items, setItems] = useState<string[]>([])
  const [draft, setDraft] = useState('')
  const [busy, setBusy] = useState(false)
  const [loadError, setLoadError] = useState('')
  const [reloadKey, setReloadKey] = useState(0)
  // 会话代际：关掉再打开 / 重试会产生新的一代，旧一代的 then/catch 一律丢弃。
  // 否则先发的慢请求回来会把新读到的内容覆盖成旧值。
  const session = useRef(0)

  useEffect(() => {
    if (!open || !connected) return
    const mine = ++session.current
    setLoadError('')
    invoke<{ whitelist: string[] }>('app.whitelist.get')
      .then((r) => {
        if (mine !== session.current) return     // 过期响应
        setItems(r?.whitelist ?? [])
      })
      .catch((err: unknown) => {
        if (mine !== session.current) return
        // 读失败曾经被当成"白名单是空的"，用户再点一次保存就把旧条目
        // 从库里抹掉了。这里明确报错，不许它伪装成空态。
        setLoadError(err instanceof Error ? err.message : '读取白名单失败')
      })
    return () => { session.current += 1 }
  }, [open, connected, reloadKey])

  const ready = !loadError && !busy

  const save = async (next: string[]) => {
    if (!connected || busy || loadError) return
    const mine = session.current
    const prev = items
    setItems(next)          // 乐观更新，失败必须回滚
    setBusy(true)
    try {
      await invoke('app.whitelist.set', { items: next })
    } catch (err) {
      // 只回滚"还是同一次操作、且界面仍是我们乐观写入的值"的失败。
      // 否则会把之后成功读到/写入的新状态盖回旧值。
      if (mine === session.current && items.length === next.length
          && items.every((v, i) => v === next[i])) {
        setItems(prev)
      }
      pushToast(err instanceof Error ? err.message : '保存失败，已还原', 'error')
    } finally {
      setBusy(false)
    }
  }

  const add = () => {
    const name = draft.trim().replace(/^\/+|\/+$/g, '')
    if (!name || name.includes('/') || items.includes(name)) return
    setDraft('')
    void save([...items, name])
  }

  return (
    <Sheet
      open={open}
      title="白名单"
      subtitle="列在这里的目录按文件逐个比对，可以删除新版已移除的文件"
      width={520}
      onClose={close}
      footer={
        <button className="btn btn-primary" onClick={close}>
          完成
        </button>
      }
    >
      <div style={{ display: 'grid', gap: 10, paddingTop: 6 }}>
        <div style={{ display: 'flex', gap: 8 }}>
          <input
            className="input"
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => e.key === 'Enter' && add()}
            placeholder="目录名，例如 mods"
            style={{ flex: 1 }}
            disabled={!ready}
          />
          <button className="btn" disabled={!ready} onClick={add}>
            添加
          </button>
        </div>
        {loadError && (
          <div className="t-small" data-level="error">
            读取失败：{loadError}
            <button
              className="btn btn-ghost"
              style={{ height: 26, marginLeft: 8 }}
              onClick={() => setReloadKey((v) => v + 1)}
            >
              重试
            </button>
          </div>
        )}
        <div style={{ display: 'grid', gap: 6 }}>
          {!loadError && items.length === 0 && (
            <div className="t-small">还没有白名单目录。</div>
          )}
          {items.map((name) => (
            <div
              key={name}
              style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                padding: '8px 12px',
                borderRadius: 10,
                background: 'rgba(255,255,255,0.03)',
                border: '1px solid var(--hairline)',
              }}
            >
              <span className="t-body">{name}</span>
              <button
                className="btn btn-ghost"
                style={{ height: 26 }}
                disabled={!ready}
                onClick={() => void save(items.filter((i) => i !== name))}
              >
                移除
              </button>
            </div>
          ))}
        </div>
      </div>
    </Sheet>
  )
}
