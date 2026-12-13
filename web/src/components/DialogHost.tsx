import { useEffect, useId, useRef } from 'react'
import { AnimatePresence, motion } from 'framer-motion'
import { invoke } from '@/bridge'
import { useApp } from '@/store/app'
import styles from './DialogHost.module.css'

/** 已作答过的「弹窗 id + 按钮」：组件重挂/退出动画期间也只允许发一次。
 *  放在模块级而不是 useRef —— 弹窗关闭会触发重渲染，ref 不保证活到那时。 */
const answered = new Set<string>()

/** 弹窗宿主：alert/confirm/locate/choice 用同一个壳。 */
export default function DialogHost() {
  const dialog = useApp((s) => s.dialog)
  const close = useApp((s) => s.closeDialog)
  const connected = useApp((s) => s.connected)
  const titleId = useId()
  const cardRef = useRef<HTMLDivElement | null>(null)
  const returnFocus = useRef<HTMLElement | null>(null)

  const respond = (buttonId: string, checked?: boolean) => {
    if (connected && dialog) {
      void invoke('app.dialog.respond', {
        id: dialog.id,
        button: buttonId,
        checked: Boolean(checked),
      }).catch(() => {})
    }
    close()
  }

  const buttons = dialog?.buttons ?? [{ id: 'ok', label: '好', primary: true }]

  /** Esc/点击只能答一次：退出动画期间按键、重渲染都不能再发一遍 respond。 */
  const reply = (buttonId: string) => {
    const key = `${dialog?.id ?? ''}:${buttonId}`
    if (answered.has(key)) return
    answered.add(key)
    respond(buttonId)
  }

  const dismiss = () => {
    // Esc 的语义是"退出"，不是"确认"：有取消类按钮就答取消，
    // 只有提示类（单按钮/无取消）才当作"知道了"。以前一律取 primary，
    // 于是 Esc 会替用户点了「删除」。
    const cancel = buttons.find((b) => /cancel|no|later/i.test(b.id))
      ?? buttons.find((b) => !b.primary)
    const pick = cancel ?? buttons.find((b) => b.primary) ?? buttons[0]
    if (pick) reply(pick.id)
    else close()
  }

  // 遮罩会挡住整窗：焦点必须进来，否则键盘用户以为界面卡死；
  // 关闭后归还到打开前的控件。
  useEffect(() => {
    if (!dialog) return
    returnFocus.current = document.activeElement as HTMLElement | null
    const id = requestAnimationFrame(() => {
      const host = cardRef.current
      if (!host) return
      const first = host.querySelector<HTMLElement>('button:not([disabled])')
      ;(first ?? host).focus()
    })
    return () => {
      cancelAnimationFrame(id)
      const active = document.activeElement
      const ours = !active || active === document.body
        || Boolean(cardRef.current?.contains(active))
      // 叠层关闭时如果焦点已经被别的层拿走，不要抢回来
      if (ours && returnFocus.current?.isConnected) returnFocus.current.focus()
    }
  }, [dialog])

  useEffect(() => {
    if (!dialog) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      // 捕获阶段处理并阻断：底层 Sheet 的监听器注册在冒泡阶段，
      // 否则同一次 Esc 会把弹窗和抽屉一起关掉。
      e.preventDefault()
      e.stopPropagation()
      dismiss()
    }
    window.addEventListener('keydown', onKey, true)
    return () => window.removeEventListener('keydown', onKey, true)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [dialog, connected])

  return (
    <AnimatePresence>
      {dialog && (
        <motion.div
          className={styles.mask}
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: 0.17 }}
        >
          <motion.div
            ref={cardRef}
            className={styles.card}
            initial={{ opacity: 0, y: 16, scale: 0.97 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{ opacity: 0, y: 8, scale: 0.98 }}
            transition={{ duration: 0.3, ease: [0.22, 1, 0.36, 1] }}
            role="dialog"
            aria-modal="true"
            aria-labelledby={dialog.title ? titleId : undefined}
            aria-label={dialog.title ? undefined : dialog.message.slice(0, 60)}
            tabIndex={-1}
          >
            {dialog.title && (
              <div className={styles.title} id={titleId}>{dialog.title}</div>
            )}
            <div className={styles.message}>{dialog.message}</div>
            {dialog.detail && <div className={`${styles.detail} selectable`}>{dialog.detail}</div>}
            <div className={styles.actions}>
              {buttons.map((b) => (
                <button
                  key={b.id}
                  className={`${styles.btn}${b.primary ? ' ' + styles.primary : ''}`}
                  onClick={() => reply(b.id)}
                >
                  {b.label}
                </button>
              ))}
            </div>
          </motion.div>
        </motion.div>
      )}
    </AnimatePresence>
  )
}
