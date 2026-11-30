// 安全三角纯几何回归：不启动浏览器，只验证"主条目 → 子菜单"的走廊。
// Node 22+ 可直接去掉 TypeScript 类型执行。
import assert from 'node:assert/strict'
import { isInSafeRegion, pointInTriangle, safeTriangle } from '../src/lib/safeTriangle.ts'

const anchor = { left: 100, top: 200, right: 300, bottom: 240 }
const right = { left: 420, top: 160, right: 700, bottom: 380 }

const [vertex, top, bottom] = safeTriangle(anchor, right)
assert.deepEqual(vertex, { x: 300, y: 220 })
assert.deepEqual(top, { x: 420, y: 160 })
assert.deepEqual(bottom, { x: 420, y: 380 })
assert.equal(pointInTriangle({ x: 360, y: 220 }, vertex, top, bottom), true)
assert.equal(pointInTriangle({ x: 360, y: 20 }, vertex, top, bottom), false)
assert.equal(isInSafeRegion(anchor, right, { x: 360, y: 220 }), true)
assert.equal(isInSafeRegion(anchor, right, { x: 360, y: 20 }), false)
assert.equal(isInSafeRegion(anchor, right, { x: 150, y: 220 }), true)
assert.equal(isInSafeRegion(anchor, right, { x: 500, y: 200 }), true)

// 放到左边/上方时镜像处理，不能只在右侧生效。
const left = { left: -300, top: 160, right: -20, bottom: 380 }
const [lv] = safeTriangle(anchor, left)
assert.equal(lv.x, 100)
assert.equal(isInSafeRegion(anchor, left, { x: 40, y: 220 }), true)
assert.equal(isInSafeRegion(anchor, left, { x: 40, y: 20 }), false)

// 退化三角形不能把任意位置都判成命中。
const flat = { left: 420, top: 220, right: 700, bottom: 220 }
assert.equal(isInSafeRegion(anchor, flat, { x: 360, y: 20 }), false)
console.log('PASS safe triangle geometry')
