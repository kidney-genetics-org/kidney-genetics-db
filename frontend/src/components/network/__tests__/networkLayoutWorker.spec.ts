/* global structuredClone -- browser and Node global; the shared ESLint globals list predates it */
/**
 * The force-directed layout runs in a web worker: its positions reach the graph through a
 * fitted `preset` layout, a superseded or unmounted layout is terminated, and a worker that cannot
 * run falls back to the main thread.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import type { LayoutPositions, LayoutRequest } from '../networkLayout'

const layouts = vi.hoisted(() => [] as { name: string; fit?: boolean; animate?: unknown }[])

vi.mock('cytoscape', async importOriginal => {
  const real = ((await importOriginal()) as { default: any }).default
  const factory = Object.assign((opts: Record<string, unknown>) => {
    const cy = real({ ...opts, container: undefined, headless: true })
    const layout = cy.layout.bind(cy)
    cy.layout = (o: (typeof layouts)[number]) => {
      layouts.push(o)
      return layout({ ...o, animate: false })
    }
    return cy
  }, real)
  return { default: factory }
})
vi.mock('../canvasColor', () => ({ canvasColor: (v: string) => v, clearCanvasColors: () => {} }))
vi.stubGlobal('logService', { info: vi.fn(), warn: vi.fn(), error: vi.fn(), debug: vi.fn() })

class FakeWorker {
  static all: FakeWorker[] = []
  onmessage: ((_e: { data: LayoutPositions }) => void) | null = null
  onerror: ((_e: { message?: string }) => void) | null = null
  request!: LayoutRequest
  terminate = vi.fn()
  constructor() {
    FakeWorker.all.push(this)
  }
  postMessage(request: LayoutRequest) {
    this.request = structuredClone(request) // throws on anything a real worker would reject
  }
  answer() {
    this.onmessage?.({
      data: Object.fromEntries(this.request.nodes.map((n, i) => [n.id, { x: i * 50, y: i * 20 }]))
    })
  }
}

import NetworkGraph from '../NetworkGraph.vue'

function network(genes: number, cluster?: number) {
  const elements: { data: Record<string, unknown> }[] = []
  for (let i = 1; i <= genes; i++) {
    elements.push({ data: { id: `${i}`, gene_id: i, label: `G${i}`, cluster_id: cluster } })
    if (i > 1) elements.push({ data: { id: `1_${i}`, source: '1', target: `${i}`, weight: 0.7 } })
  }
  return { nodes: genes, edges: genes - 1, components: 1, cytoscape_json: { elements } }
}

const settle = async () => {
  for (let i = 0; i < 4; i++) {
    await flushPromises()
    await new Promise(r => setTimeout(r, 20))
  }
}

const mountGraph = async (genes = 4) => {
  const wrapper = mount(NetworkGraph, { props: { networkData: network(genes) } })
  await settle()
  return { wrapper, cy: (wrapper.vm as any).cyInstance }
}

describe('NetworkGraph layout worker', () => {
  beforeEach(() => {
    layouts.length = 0
    FakeWorker.all = []
    vi.stubGlobal('Worker', FakeWorker)
  })

  it('computes fCoSE in a worker and applies its positions, fitted', async () => {
    const { wrapper, cy } = await mountGraph()
    const worker = FakeWorker.all[0]!
    expect(worker.request.nodes).toHaveLength(4)
    expect(worker.request.edges).toContainEqual({ source: '1', target: '2' })
    expect(worker.request.options).toMatchObject({
      name: 'fcose',
      quality: 'default',
      randomize: true
    })
    // Makes the layout several times slower and its result more crowded
    expect(worker.request.options.uniformNodeDimensions).toBeFalsy()
    expect(wrapper.text()).toContain('Laying out the network')
    expect(layouts).toEqual([])

    worker.answer()
    await settle()
    expect(layouts).toHaveLength(1)
    expect(layouts[0]).toMatchObject({ name: 'preset', fit: true, padding: 50 })
    expect(cy.getElementById('3').position()).toEqual({ x: 100, y: 40 })
    expect(wrapper.text()).not.toContain('Laying out the network')
    expect(worker.terminate).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('terminates a superseded layout and starts from scratch until one has finished', async () => {
    const { wrapper } = await mountGraph()
    await wrapper.setProps({ networkData: network(5) })
    await settle()
    const [first, second] = FakeWorker.all
    expect(first!.terminate).toHaveBeenCalled()
    first!.answer() // late: ignored
    await settle()
    expect(layouts).toEqual([])
    expect(second!.request.nodes).toHaveLength(5)

    // Same layout again before the first result: nothing is placed yet, so still randomized
    ;(wrapper.vm as any).runLayout()
    await settle()
    const third = FakeWorker.all[2]!
    expect(second!.terminate).toHaveBeenCalled()
    expect(third.request.options.randomize).toBe(true)
    third.answer()
    await settle()

    ;(wrapper.vm as any).runLayout()
    await settle()
    expect(FakeWorker.all[3]!.request.options.randomize).toBe(false)
    expect(FakeWorker.all[3]!.request.nodes[2]).toEqual({ id: '3', x: 100, y: 40 })
    wrapper.unmount()
  })

  it('keeps the running layout when clustering only recolours the graph', async () => {
    const { wrapper, cy } = await mountGraph()
    await wrapper.setProps({ networkData: network(4, 7) })
    await settle()
    expect(FakeWorker.all).toHaveLength(1)
    FakeWorker.all[0]!.answer()
    await settle()
    expect(cy.getElementById('2').data('cluster_id')).toBe(7)
    expect(cy.getElementById('2').position()).toEqual({ x: 50, y: 20 })
    wrapper.unmount()
  })

  it('terminates the worker on unmount', async () => {
    const { wrapper } = await mountGraph()
    wrapper.unmount()
    expect(FakeWorker.all[0]!.terminate).toHaveBeenCalled()
  })

  it('lays out on the main thread when the worker fails', async () => {
    const { wrapper, cy } = await mountGraph()
    FakeWorker.all[0]!.onerror?.({ message: 'blocked' })
    await settle()
    expect(layouts.map(l => l.name)).toEqual(['fcose'])
    expect(cy.getElementById('2').position()).not.toEqual({ x: 0, y: 0 })
    expect(wrapper.text()).not.toContain('Laying out the network')
    wrapper.unmount()
  })
})

describe('layout.worker', () => {
  const run = async (options: LayoutRequest['options']): Promise<LayoutPositions> => {
    await import('../layout.worker')
    const post = vi.spyOn(window, 'postMessage').mockImplementation(() => {})
    const request: LayoutRequest = {
      nodes: ['a', 'b', 'c'].map((id, i) => ({ id, x: i * 200, y: i * i * 100 })),
      edges: [{ source: 'a', target: 'b' }],
      options
    }
    window.onmessage?.(new MessageEvent('message', { data: request }) as MessageEvent)
    const positions = post.mock.calls[0]![0] as LayoutPositions
    post.mockRestore()
    window.onmessage = null
    vi.resetModules()
    return positions
  }

  it('starts from the given positions, so a layout switch refines the current picture', async () => {
    expect(await run({ name: 'preset' })).toEqual({
      a: { x: 0, y: 0 },
      b: { x: 200, y: 100 },
      c: { x: 400, y: 400 }
    })
  })

  it('returns a distinct position per node for fCoSE', async () => {
    const positions = Object.values(await run({ name: 'fcose', randomize: true }))
    expect(positions.every(p => Number.isFinite(p.x) && Number.isFinite(p.y))).toBe(true)
    expect(new Set(positions.map(p => `${p.x},${p.y}`)).size).toBe(3)
  })
})
