import { useEffect, useId, useRef } from 'react'
import { AnimatePresence, motion } from 'framer-motion'
import { invoke } from '@/bridge'
import { useApp } from '@/store/app'
import styles from './DialogHost.module.css'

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
  const dismiss = () => {
    // Esc / 唯一按钮：按"最不意外"的那个作答。弹窗都是提示类，没有
    // 需要用户拒绝才会继续的后端等待，所以直接照主按钮作答。
    const pick = buttons.find((b) => b.primary) ?? buttons[0]
    if (pick) respond(pick.id)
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
      if (returnFocus.current?.isConnected) returnFocus.current.focus()
    }
  }, [dialog])

  useEffect(() => {
    if (!dialog) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        dismiss()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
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
                  onClick={() => respond(b.id)}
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
