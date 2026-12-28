/* global Worker -- browser global; the shared ESLint globals list predates it */
/**
 * Runs a Cytoscape layout in a web worker, so a large network never freezes the page.
 * One worker per layout: a layout blocks its worker, so terminating is the only way to cancel it.
 */

/** Node box shared by the graph stylesheet and the worker: layouts space nodes by their size */
export const LAYOUT_NODE_STYLE = { width: 40, height: 40, 'border-width': 1 }

/** Layout options that can be posted to a worker (no functions) */
export type LayoutOptions = { name: string } & Record<
  string,
  string | number | boolean | { x1: number; y1: number; w: number; h: number }
>

export interface LayoutRequest {
  nodes: { id: string; x: number; y: number }[]
  edges: { source: string; target: string }[]
  options: LayoutOptions
}

/** Node id -> position */
export type LayoutPositions = Record<string, { x: number; y: number }>

export interface LayoutJob {
  /** Rejects when the worker cannot start or fails; stays pending once cancelled */
  positions: Promise<LayoutPositions>
  cancel: () => void
}

export function startLayoutJob(request: LayoutRequest): LayoutJob {
  let worker: Worker | undefined
  const cancel = () => {
    worker?.terminate()
    worker = undefined
  }
  const positions = new Promise<LayoutPositions>((resolve, reject) => {
    worker = new Worker(new URL('./layout.worker.ts', import.meta.url), { type: 'module' })
    worker.onmessage = (event: MessageEvent<LayoutPositions>) => {
      cancel()
      resolve(event.data)
    }
    // Also fires when the script is blocked or cannot be loaded
    worker.onerror = event => {
      cancel()
      reject(new Error(event.message || 'Layout worker failed to load'))
    }
    worker.postMessage(request)
  })
  return { positions, cancel }
}
