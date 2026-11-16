/**
 * T1 左栏 IM 化：常驻联系人/群混合列表 + ⊕ 入口 + 不再劫持全局侧栏。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import ShenmotangImRail from '../src/components/ShenmotangImRail.vue'

const contacts = {
  ok: true,
  contacts: [
    { id: 'p1', name: 'Codex', hue: 210, transport: 'acp', provider: 'openai' },
    { id: 'p2', name: 'Kimi', hue: 20, transport: 'acp', provider: 'moonshot' },
  ],
}
const rooms = {
  ok: true,
  rooms: [{ id: 'r1', name: '论文攻坚', members: [{}, {}], announcement: '写论文' }],
}

describe('T1 神魔堂 IM 左栏', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    globalThis.fetch = vi.fn(async (url) => {
      const u = String(url)
      if (u.includes('/agents/contacts')) return { ok: true, json: async () => contacts }
      if (u.includes('/bot/rooms')) return { ok: true, json: async () => rooms }
      return { ok: true, json: async () => ({}) }
    })
  })

  it('渲染联系人 + 群混列 + ⊕ 入口', async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/shenmotang', component: { template: '<div/>' } }],
    })
    const wrapper = mount(ShenmotangImRail, {
      global: { plugins: [router, createPinia()] },
      props: { selectedKey: '' },
    })
    await new Promise(r => setTimeout(r, 20))
    const text = wrapper.text()
    expect(text).toContain('联系人')
    expect(text).toContain('群聊')
    expect(text).toContain('Codex')
    expect(text).toContain('Kimi')
    expect(text).toContain('论文攻坚')
    expect(text).toContain('添加联系人')
    expect(text).toContain('用量与成本')
  })

  it('点击联系人/群发出 select 事件', async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/shenmotang', component: { template: '<div/>' } }],
    })
    const wrapper = mount(ShenmotangImRail, {
      global: { plugins: [router, createPinia()] },
      props: { selectedKey: '' },
    })
    await new Promise(r => setTimeout(r, 20))
    const btns = wrapper.findAll('button')
    const codexBtn = btns.find(b => b.text().includes('Codex'))
    await codexBtn.trigger('click')
    expect(wrapper.emitted('select-contact')?.[0]?.[0]?.id).toBe('p1')
    const roomBtn = btns.find(b => b.text().includes('论文攻坚'))
    await roomBtn.trigger('click')
    expect(wrapper.emitted('select-room')?.[0]?.[0]?.id).toBe('r1')
    const plus = btns.find(b => (b.attributes('title') || '').includes('拉群'))
    expect(plus).toBeTruthy()
    await plus.trigger('click')
    expect(wrapper.emitted('create-group')).toBeTruthy()
  })

  it('dm-* 的 1:1 房不进群聊列表（防与联系人区重复）', async () => {
    globalThis.fetch = vi.fn(async (url) => {
      const u = String(url)
      if (u.includes('/agents/contacts')) return { ok: true, json: async () => contacts }
      if (u.includes('/bot/rooms')) {
        return {
          ok: true,
          json: async () => ({
            ok: true,
            rooms: [
              { id: 'r1', name: '论文攻坚', members: [{}, {}] },
              { id: 'dm-p1', name: '1:1 · Codex', members: [{}] },
              { id: 'dm-p2', name: '1:1 · Kimi', members: [{}] },
            ],
          }),
        }
      }
      return { ok: true, json: async () => ({}) }
    })
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/shenmotang', component: { template: '<div/>' } }],
    })
    const wrapper = mount(ShenmotangImRail, {
      global: { plugins: [router, createPinia()] },
      props: { selectedKey: '' },
    })
    await new Promise(r => setTimeout(r, 20))
    const text = wrapper.text()
    expect(text).toContain('论文攻坚')
    expect(text).not.toContain('1:1 · Codex')
    expect(text).not.toContain('1:1 · Kimi')
  })

  it('Shenmotang 不再劫持 sidebarOpen（源码断言）', async () => {
    const fs = await import('node:fs')
    const path = await import('node:path')
    const src = fs.readFileSync(
      path.resolve('src/components/Shenmotang.vue'),
      'utf8',
    )
    expect(src).toContain('ShenmotangImRail')
    expect(src).not.toContain('chat.sidebarOpen = false')
    expect(src).not.toContain('wasSidebarOpen')
  })

  it('点左栏群 / 建群成功都必须 selectRoom 打开会话', async () => {
    const fs = await import('node:fs')
    const path = await import('node:path')
    const src = fs.readFileSync(
      path.resolve('src/components/Shenmotang.vue'),
      'utf8',
    )
    // 退化修复：只改 selectedKey 高亮、不打开会话 → 消息流仍停在旧房
    expect(src).toMatch(/onSelectRoom[\s\S]*bot\.selectRoom\(rid\)/)
    expect(src).toMatch(/onGroupCreated[\s\S]*bot\.selectRoom\(rid\)/)
  })

  // 2026-11-11 双左栏层级降权（2.5.4 遗留已知问题）
  // 目标：全局侧栏 = 一级导航（灰底 + 常规分隔线）；IM 栏 = 二级列表
  // （与主区同底 + 发丝分隔线）。旧样式两栏同色同线，读作两个同级侧栏。
  it('层级契约：IM 栏降权、全局侧栏保持强表面、主区同底', async () => {
    const fs = await import('node:fs')
    const path = await import('node:path')
    const rail = fs.readFileSync(
      path.resolve('src/components/ShenmotangImRail.vue'),
      'utf8',
    )
    const sidebar = fs.readFileSync(
      path.resolve('src/components/Sidebar.vue'),
      'utf8',
    )
    const shell = fs.readFileSync(
      path.resolve('src/components/Shenmotang.vue'),
      'utf8',
    )
    const rootClass = /<aside class="([^"]+)"/.exec(rail)?.[1] || ''
    // IM 栏：与主区同底 + 发丝线；布局宽度不回退
    expect(rootClass).toContain('bg-white dark:bg-gray-900')
    expect(rootClass).toContain('border-gray-100 dark:border-gray-800')
    expect(rootClass).toContain('w-56 shrink-0 h-full flex flex-col')
    expect(rootClass).not.toContain('bg-gray-50')          // 不再与全局侧栏同表面
    expect(rootClass).not.toContain('border-gray-200')     // 不再与全局侧栏同分隔线
    // 栏内上下分隔线同步降权，不能只改根元素
    expect(rail).toContain('border-b border-gray-100 dark:border-gray-800')
    expect(rail).toContain('border-t border-gray-100 dark:border-gray-800')
    expect(rail).not.toContain('border-b border-gray-200 dark:border-gray-700')
    // 全局侧栏仍是一级导航：灰底 + 常规分隔线 + w-56
    expect(sidebar).toContain('bg-gray-50 dark:bg-gray-800 border-r border-gray-200 dark:border-gray-700')
    expect(sidebar).toContain("chat.sidebarOpen ? 'w-56' : 'w-10'")
    // 主区与 IM 栏同底，层级靠全局侧栏的灰底拉开
    expect(shell).toContain('bg-white dark:bg-gray-900')
    // 纯样式改动：不得借机回退 T1「不劫持 sidebarOpen」的决定
    expect(shell).not.toContain('chat.sidebarOpen = false')
  })

  it('mount 出来的 aside 真带降权 class（不是只写在注释里）', async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/shenmotang', component: { template: '<div/>' } }],
    })
    const wrapper = mount(ShenmotangImRail, {
      global: { plugins: [router, createPinia()] },
      props: { selectedKey: '' },
    })
    await new Promise(r => setTimeout(r, 20))
    const cls = wrapper.find('aside').classes()
    expect(cls).toContain('bg-white')
    expect(cls).toContain('dark:bg-gray-900')
    expect(cls).toContain('border-gray-100')
    expect(cls).toContain('dark:border-gray-800')
    expect(cls).toContain('w-56')
    expect(cls).not.toContain('bg-gray-50')
    expect(cls).not.toContain('border-gray-200')
  })
})
