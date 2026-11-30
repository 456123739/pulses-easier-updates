/**
 * 「安全三角」指针走廊。
 *
 * 主条目（锚点）的靠近子菜单一侧的中点是顶点，子菜单靠近主条目的
 * 上下两个角是底边。鼠标从主条目斜着移向子菜单时，只要还在三角形内，
 * 就认为用户仍在这组菜单上，不应因为经过中间的间隙而收起。
 *
 * 子菜单在左侧、上方时做同样的镜像处理；命中区域额外包含两个矩形
 * 本身，避免指针刚好停在边缘时被误判为离开。
 */

export type Point = { x: number; y: number }

export type RectLike = {
  left: number
  top: number
  right: number
  bottom: number
  width?: number
  height?: number
}

export function rectOf(el: Element): RectLike {
  const r = el.getBoundingClientRect()
  return {
    left: r.left,
    top: r.top,
    right: r.right,
    bottom: r.bottom,
    width: r.width,
    height: r.height,
  }
}

export function pointInRect(point: Point, rect: RectLike, pad = 0): boolean {
  return point.x >= rect.left - pad && point.x <= rect.right + pad
    && point.y >= rect.top - pad && point.y <= rect.bottom + pad
}

/** 用有向面积判断点是否在三角形内；pad 用重心方向外扩，容错更自然。 */
export function pointInTriangle(
  point: Point,
  a: Point,
  b: Point,
  c: Point,
  pad = 0,
): boolean {
  // 退化三角形（例如菜单高度为 0）不能把任意点都判成命中。
  if (Math.abs(cross(a, b, c)) < 0.5) return false
  const [pa, pb, pc] = pad > 0
    ? inflateTriangle(a, b, c, pad)
    : [a, b, c]
  const d1 = cross(point, pa, pb)
  const d2 = cross(point, pb, pc)
  const d3 = cross(point, pc, pa)
  const hasNeg = d1 < -0.001 || d2 < -0.001 || d3 < -0.001
  const hasPos = d1 > 0.001 || d2 > 0.001 || d3 > 0.001
  return !(hasNeg && hasPos)
}

/** 锚点靠近子菜单的一侧中点 → 子菜单靠近锚点的一侧上下角。 */
export function safeTriangle(
  anchor: RectLike,
  flyout: RectLike,
): [Point, Point, Point] {
  const acx = (anchor.left + anchor.right) / 2
  const acy = (anchor.top + anchor.bottom) / 2
  const fcx = (flyout.left + flyout.right) / 2
  const fcy = (flyout.top + flyout.bottom) / 2
  const dx = fcx - acx
  const dy = fcy - acy

  if (Math.abs(dx) >= Math.abs(dy)) {
    const toRight = dx >= 0
    const ax = toRight ? anchor.right : anchor.left
    const bx = toRight ? flyout.left : flyout.right
    return [
      { x: ax, y: acy },
      { x: bx, y: flyout.top },
      { x: bx, y: flyout.bottom },
    ]
  }

  const below = dy >= 0
  const ay = below ? anchor.bottom : anchor.top
  const by = below ? flyout.top : flyout.bottom
  return [
    { x: acx, y: ay },
    { x: flyout.left, y: by },
    { x: flyout.right, y: by },
  ]
}

/** 指针是否仍在“主菜单 → 子菜单”的安全走廊里。 */
export function isInSafeRegion(
  anchor: RectLike,
  flyout: RectLike,
  point: Point,
  pad = 10,
): boolean {
  if (pointInRect(point, anchor, pad) || pointInRect(point, flyout, pad)) {
    return true
  }
  const [a, b, c] = safeTriangle(anchor, flyout)
  return pointInTriangle(point, a, b, c, pad)
}

function cross(p: Point, a: Point, b: Point): number {
  return (p.x - a.x) * (b.y - a.y) - (p.y - a.y) * (b.x - a.x)
}

function inflateTriangle(
  a: Point,
  b: Point,
  c: Point,
  pad: number,
): [Point, Point, Point] {
  const cx = (a.x + b.x + c.x) / 3
  const cy = (a.y + b.y + c.y) / 3
  return [a, b, c].map((p) => {
    const dx = p.x - cx
    const dy = p.y - cy
    const len = Math.hypot(dx, dy) || 1
    return { x: p.x + (dx / len) * pad, y: p.y + (dy / len) * pad }
  }) as [Point, Point, Point]
}
