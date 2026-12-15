// DIAG（临时）：统计各组件渲染次数，定位真机 React #185 的循环来源，定位后删除。
export function countRender(name: string): void {
  if (typeof window === 'undefined') return
  const w = window as unknown as { __peRenders?: Record<string, number> }
  const r = w.__peRenders ?? (w.__peRenders = {})
  r[name] = (r[name] ?? 0) + 1
}
