// The header's two pictures: a notebook, and under it the API it compiles to. Each cell sits on its own endpoint.
const MONO = 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace'
const PAIRS = [
  { cell: ['def predict(rows: list[float]):', '    return model.predict(rows)'], call: ['POST /predict', '{"result": [0.93, 0.07]}'] },
  { cell: ['def summarize(text: str) -> str:', '    return text[:80]'], call: ['POST /summarize', '{"result": "Quarterly…"}'] },
  { cell: ['async def fetch(day: date):', '    return await load(day)'], call: ['POST /fetch', '{"result": {"rows": 128}}'] },
  { cell: ['def train(epochs: int = 10):', '    return fit(epochs)'], call: ['POST /train', '{"task_id": "7f3a…"}'] },
]
const THEMES = {
  notebook: { surface: '#0f172a', card: '#1e293b', edge: '#334155', label: '#94a3b8', first: '#e2e8f0', second: '#94a3b8' },
  api: { surface: '#065f46', card: '#064e3b', edge: '#34d399', label: '#a7f3d0', first: '#ecfdf5', second: '#6ee7b7' },
}
const CARD = { width: 330, height: 78, gap: 16 }

function drawLayer(theme, lines, label, width, height, ratio) {
  const picture = document.createElement('canvas')
  picture.width = Math.round(width * ratio)
  picture.height = Math.round(height * ratio)
  const pen = picture.getContext('2d')
  pen.scale(ratio, ratio)
  pen.fillStyle = theme.surface
  pen.fillRect(0, 0, width, height)
  const columns = Math.ceil(width / (CARD.width + CARD.gap)) + 1
  const rows = Math.ceil(height / (CARD.height + CARD.gap)) + 1
  for (let row = 0; row < rows; row += 1) {
    for (let column = 0; column < columns; column += 1) {
      const index = (row * 3 + column) % PAIRS.length
      const x = column * (CARD.width + CARD.gap) - (row % 2 ? CARD.width / 2 : 40)
      const y = row * (CARD.height + CARD.gap) - 22
      pen.fillStyle = theme.card
      pen.strokeStyle = theme.edge
      pen.beginPath()
      pen.roundRect(x + 0.5, y + 0.5, CARD.width, CARD.height, 8)
      pen.fill()
      pen.stroke()
      pen.font = `11px ${MONO}`
      pen.fillStyle = theme.label
      pen.fillText(label(row * columns + column + 1), x + 14, y + 20)
      pen.font = `13px ${MONO}`
      pen.fillStyle = theme.first
      pen.fillText(lines(PAIRS[index])[0], x + 14, y + 42)
      pen.fillStyle = theme.second
      pen.fillText(lines(PAIRS[index])[1], x + 14, y + 61)
    }
  }
  return picture
}

export function drawRevealLayers(width, height, ratio) {
  return [
    drawLayer(THEMES.notebook, (pair) => pair.cell, (n) => `In [${n}]:`, width, height, ratio),
    drawLayer(THEMES.api, (pair) => pair.call, () => '200 OK', width, height, ratio),
  ]
}
