/* global self -- worker global; the shared ESLint globals list has no worker entry */
/** Web worker for networkLayout.ts: lays the network out headless and posts the positions back */
import cytoscape from 'cytoscape'
import fcose from 'cytoscape-fcose'
import { LAYOUT_NODE_STYLE, type LayoutPositions, type LayoutRequest } from './networkLayout'

cytoscape.use(fcose)

self.onmessage = ({ data: { nodes, edges, options } }: MessageEvent<LayoutRequest>) => {
  const cy = cytoscape({
    headless: true,
    styleEnabled: true, // layouts read node sizes from the style
    style: [{ selector: 'node', style: LAYOUT_NODE_STYLE }],
    layout: { name: 'preset' }, // keep the given positions: the default is an immediate grid
    elements: [
      ...nodes.map(({ id, x, y }) => ({ data: { id }, position: { x, y } })),
      ...edges.map(data => ({ data }))
    ]
  })
  // Without animation both force-directed layouts finish inside run()
  cy.layout({ ...options, animate: false, fit: false } as cytoscape.LayoutOptions).run()
  const positions: LayoutPositions = {}
  cy.nodes().forEach(node => {
    positions[node.id()] = { ...node.position() }
  })
  self.postMessage(positions)
}
