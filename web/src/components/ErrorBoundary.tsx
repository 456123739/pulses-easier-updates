/**
 * ErrorBoundary — 界面渲染崩溃时的兜底
 *
 * 以前任何一次渲染崩溃（例如浮层位置计算进死循环触发的 React #185）都会让
 * 整页变成一片空白：玩家只看到窗口还在，什么也点不了；日志里也没有线索。
 * 现在接住错误、显示一句话和「重新加载界面」，并把 message + 组件栈记到
 * `window.__pe_crash`（页面内驱动会把它们一起回报）。
 */
import { Component, type ErrorInfo, type ReactNode } from 'react'

declare global {
  interface Window {
    __pe_crash?: { message: string; stack: string }
  }
}

type Props = { children: ReactNode }
type State = { message: string }

export default class ErrorBoundary extends Component<Props, State> {
  state: State = { message: '' }

  static getDerivedStateFromError(err: unknown): State {
    return { message: err instanceof Error ? err.message : String(err) }
  }

  componentDidCatch(err: unknown, info: ErrorInfo): void {
    const message = err instanceof Error ? err.message : String(err)
    const stack = `${message}\n${info.componentStack ?? ''}`
    window.__pe_crash = { message, stack }
    console.error('[ui-crash]', stack)
  }

  render(): ReactNode {
    if (!this.state.message) return this.props.children
    return (
      <div role="alert" style={{
        padding: '28px 32px', fontFamily: 'system-ui, "Microsoft YaHei UI", sans-serif',
        color: '#e8e8ea', background: '#1c1c1f', minHeight: '100vh', boxSizing: 'border-box',
      }}>
        <h2 style={{ margin: '0 0 8px', fontSize: 20 }}>界面出错了</h2>
        <p style={{ margin: '0 0 14px', fontSize: 14, color: '#a9a9b2' }}>
          这是界面代码里的错误，不影响磁盘上的整合包文件。重新加载界面即可继续使用。
        </p>
        <pre style={{
          margin: '0 0 16px', padding: '10px 12px', fontSize: 12, overflow: 'auto',
          maxHeight: 200, background: '#111113', borderRadius: 8, color: '#c9c9d1',
        }}>{this.state.message}</pre>
        <button type="button" onClick={() => window.location.reload()}
          style={{
            height: 34, padding: '0 16px', borderRadius: 8, border: 'none',
            background: '#5b8cff', color: '#fff', fontSize: 14, cursor: 'pointer',
          }}>重新加载界面</button>
      </div>
    )
  }
}
