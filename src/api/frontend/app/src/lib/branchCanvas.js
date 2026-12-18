export function duplicateWorkflow(graph, trigger) {
  const selected = new Set([trigger])
  const children = new Map(graph.nodes.map(node => [node.id, []]))
  for (const edge of graph.edges) children.get(edge.from).push(edge.to)
  for (const id of selected) {
    for (const child of children.get(id)) selected.add(child)
  }
  const nodes = graph.nodes.filter(node => selected.has(node.id))
  const edges = graph.edges.filter(edge => selected.has(edge.from))
  const offset = Math.max(...graph.nodes.map(n => n.y)) + 440 - Math.min(...nodes.map(n => n.y))
  const suffix = '_copy_' + Date.now()
  const copy = JSON.parse(JSON.stringify({ nodes, edges }))
  return {
    ...graph,
    nodes: [...graph.nodes, ...copy.nodes.map(n => ({ ...n, id: n.id + suffix, y: n.y + offset }))],
    edges: [...graph.edges, ...copy.edges.map(e => ({
      ...e, id: e.id + suffix, from: e.from + suffix, to: e.to + suffix,
    }))],
  }
}
