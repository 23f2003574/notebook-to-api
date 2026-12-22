// A small GPU fluid whose dye is cut into a mask between two pictures: move the pointer and the second one shows
// through, then the surface closes again.
//
// Adapted from "liquid cursor reveal" by Philip Nisevich (https://github.com/philipnisevich/liquid-cursor-reveal),
// MIT License, Copyright (c) 2026 Philip Nisevich. Rewritten on plain WebGL2 (no three.js), for a wide, short surface,
// and stopped whenever nothing is moving.

const CONFIG = {
  simHeight: 64, // velocity and pressure cells over the surface's height
  dyeHeight: 256,
  maxWidth: 1024,
  stepMs: 1000 / 60,
  pressureIterations: 16,
  velocityDissipation: 0.955,
  densityDissipation: 0.985, // slow fade: the reveal lingers like a puddle
  force: 0.55, // share of the pointer's own speed the fluid picks up
  brush: 0.15, // brush radius over the surface's height
  revealSize: 3.9,
  edgeSoftness: 0.5,
  edgeWidth: 0.03,
  restSteps: 330, // steps after the last movement until every trace has faded below the mask's edge
}

const HEAD = '#version 300 es\nprecision highp float;\nin vec2 uv;\nout vec4 color;\n'
const VERTEX = '#version 300 es\nout vec2 uv;\nvoid main() {\n  uv = vec2((gl_VertexID << 1) & 2, gl_VertexID & 2);\n  gl_Position = vec4(uv * 2.0 - 1.0, 0.0, 1.0);\n}'
const FRAGMENTS = {
  advect: `uniform sampler2D velocity, source; uniform vec2 texel; uniform float keep;
    void main() { color = keep * texture(source, uv - texture(velocity, uv).xy * texel); }`,
  splat: `uniform sampler2D source; uniform vec2 point; uniform vec3 amount; uniform float aspect, radius;
    void main() { vec2 p = (uv - point) * vec2(aspect, 1.0);
      color = vec4(texture(source, uv).xyz + exp(-dot(p, p) / (radius * radius)) * amount, 1.0); }`,
  divergence: `uniform sampler2D velocity; uniform vec2 texel;
    void main() { vec2 c = texture(velocity, uv).xy;
      float l = uv.x < texel.x ? -c.x : texture(velocity, uv - vec2(texel.x, 0.0)).x;
      float r = uv.x > 1.0 - texel.x ? -c.x : texture(velocity, uv + vec2(texel.x, 0.0)).x;
      float b = uv.y < texel.y ? -c.y : texture(velocity, uv - vec2(0.0, texel.y)).y;
      float t = uv.y > 1.0 - texel.y ? -c.y : texture(velocity, uv + vec2(0.0, texel.y)).y;
      color = vec4(0.5 * (r - l + t - b), 0.0, 0.0, 1.0); }`,
  pressure: `uniform sampler2D pressure, divergence; uniform vec2 texel;
    void main() { vec2 x = vec2(texel.x, 0.0), y = vec2(0.0, texel.y);
      color = vec4((texture(pressure, uv - x).x + texture(pressure, uv + x).x + texture(pressure, uv - y).x
        + texture(pressure, uv + y).x - texture(divergence, uv).x) * 0.25, 0.0, 0.0, 1.0); }`,
  project: `uniform sampler2D pressure, velocity; uniform vec2 texel;
    void main() { vec2 x = vec2(texel.x, 0.0), y = vec2(0.0, texel.y);
      color = vec4(texture(velocity, uv).xy - 0.5 * vec2(texture(pressure, uv + x).x - texture(pressure, uv - x).x,
        texture(pressure, uv + y).x - texture(pressure, uv - y).x), 0.0, 1.0); }`,
  composite: `uniform sampler2D base, reveal, dye; uniform float gain, edge, width;
    void main() { float mask = smoothstep(edge, edge + width, texture(dye, uv).r * gain);
      color = vec4(mix(texture(base, uv).rgb, texture(reveal, uv).rgb, mask), 1.0); }`,
}

function buildProgram(gl, fragment) {
  const program = gl.createProgram()
  for (const [type, source] of [[gl.VERTEX_SHADER, VERTEX], [gl.FRAGMENT_SHADER, HEAD + fragment]]) {
    const shader = gl.createShader(type)
    gl.shaderSource(shader, source)
    gl.compileShader(shader)
    gl.attachShader(program, shader)
    gl.deleteShader(shader)
  }
  gl.linkProgram(program)
  if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(program) || 'shader failed')
  const uniforms = {}
  for (let i = 0; i < gl.getProgramParameter(program, gl.ACTIVE_UNIFORMS); i += 1) {
    const { name, type } = gl.getActiveUniform(program, i)
    uniforms[name] = { at: gl.getUniformLocation(program, name), type }
  }
  return { program, uniforms }
}

/**
 * Start the effect on `canvas`. `drawLayers(width, height, ratio)` returns the two pictures as [base, reveal] canvases.
 * Returns { move(x, y), resize(), destroy() } with x and y in 0..1 from the top left, or null when the browser cannot run it.
 */
export function createLiquidReveal(canvas, drawLayers, { onLost } = {}) {
  const gl = canvas.getContext('webgl2', { alpha: false, antialias: false, powerPreference: 'low-power' })
  if (!gl || !gl.getExtension('EXT_color_buffer_float')) return null

  const programs = {}
  try {
    for (const [name, source] of Object.entries(FRAGMENTS)) programs[name] = buildProgram(gl, source)
  } catch {
    return null
  }
  gl.bindVertexArray(gl.createVertexArray())

  let targets = null
  let layers = []
  let frame = 0
  let last = 0
  let owed = 0
  let resting = CONFIG.restSteps
  let pointer = null
  let queued = null

  const texture = (filter) => {
    const made = gl.createTexture()
    gl.bindTexture(gl.TEXTURE_2D, made)
    for (const [key, value] of [[gl.TEXTURE_MIN_FILTER, filter], [gl.TEXTURE_MAG_FILTER, filter],
      [gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE], [gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE]]) gl.texParameteri(gl.TEXTURE_2D, key, value)
    return made
  }
  const field = (width, height) => {
    const made = texture(gl.LINEAR)
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA16F, width, height, 0, gl.RGBA, gl.HALF_FLOAT, null)
    const buffer = gl.createFramebuffer()
    gl.bindFramebuffer(gl.FRAMEBUFFER, buffer)
    gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, made, 0)
    gl.clearColor(0, 0, 0, 1)
    gl.clear(gl.COLOR_BUFFER_BIT)
    return { texture: made, buffer, width, height }
  }
  const pair = (width, height) => ({ read: field(width, height), write: field(width, height) })
  const swap = (fields) => { [fields.read, fields.write] = [fields.write, fields.read] }

  function release() {
    layers.forEach((layer) => gl.deleteTexture(layer))
    layers = []
    if (!targets) return
    for (const each of [targets.velocity, targets.pressure, targets.dye].flatMap((p) => [p.read, p.write]).concat(targets.divergence)) {
      gl.deleteTexture(each.texture)
      gl.deleteFramebuffer(each.buffer)
    }
    targets = null
  }

  function run(name, values, target) {
    const { program, uniforms } = programs[name]
    gl.useProgram(program)
    let unit = 0
    for (const [key, value] of Object.entries(values)) {
      const uniform = uniforms[key]
      if (!uniform) continue
      if (uniform.type === gl.SAMPLER_2D) {
        gl.activeTexture(gl.TEXTURE0 + unit)
        gl.bindTexture(gl.TEXTURE_2D, value)
        gl.uniform1i(uniform.at, unit)
        unit += 1
      } else if (uniform.type === gl.FLOAT_VEC2) gl.uniform2fv(uniform.at, value)
      else if (uniform.type === gl.FLOAT_VEC3) gl.uniform3fv(uniform.at, value)
      else gl.uniform1f(uniform.at, value)
    }
    gl.bindFramebuffer(gl.FRAMEBUFFER, target ? target.buffer : null)
    gl.viewport(0, 0, target ? target.width : canvas.width, target ? target.height : canvas.height)
    gl.drawArrays(gl.TRIANGLES, 0, 3)
  }

  const into = (fields, name, values) => {
    run(name, values, fields.write)
    swap(fields)
  }

  function step() {
    const { velocity, pressure, divergence, dye, texel, aspect } = targets
    if (queued) {
      const { x, y, dx, dy } = queued
      const brush = { point: [x, y], aspect, radius: CONFIG.brush }
      into(velocity, 'splat', { ...brush, source: velocity.read.texture, amount: [dx * CONFIG.force / texel[0], dy * CONFIG.force / texel[1], 0] })
      into(dye, 'splat', { ...brush, source: dye.read.texture, amount: [1, 1, 1] })
      queued = null
      resting = 0
    } else resting += 1
    into(velocity, 'advect', { velocity: velocity.read.texture, source: velocity.read.texture, texel, keep: CONFIG.velocityDissipation })
    into(dye, 'advect', { velocity: velocity.read.texture, source: dye.read.texture, texel, keep: CONFIG.densityDissipation })
    run('divergence', { velocity: velocity.read.texture, texel }, divergence)
    for (let i = 0; i < CONFIG.pressureIterations; i += 1) {
      into(pressure, 'pressure', { pressure: pressure.read.texture, divergence: divergence.texture, texel })
    }
    into(velocity, 'project', { pressure: pressure.read.texture, velocity: velocity.read.texture, texel })
  }

  const paint = () => run('composite', {
    base: layers[0], reveal: layers[1], dye: targets.dye.read.texture,
    gain: CONFIG.revealSize, edge: CONFIG.edgeSoftness, width: CONFIG.edgeWidth,
  }, null)

  function tick(now) {
    // A fixed step, so a 120 Hz screen does not run the fluid twice as fast; never more than two to catch up.
    owed = Math.min(owed + now - last, CONFIG.stepMs * 2)
    last = now
    while (owed >= CONFIG.stepMs * 0.9) {
      step()
      owed = Math.max(0, owed - CONFIG.stepMs)
    }
    paint()
    frame = resting < CONFIG.restSteps ? requestAnimationFrame(tick) : 0
  }

  function wake() {
    if (frame || !targets) return
    last = performance.now() - CONFIG.stepMs
    frame = requestAnimationFrame(tick)
  }

  function resize() {
    const { width, height } = canvas.getBoundingClientRect()
    if (!width || !height || gl.isContextLost()) return
    const ratio = Math.min(window.devicePixelRatio || 1, 2)
    canvas.width = Math.round(width * ratio)
    canvas.height = Math.round(height * ratio)
    release()
    const aspect = width / height
    const size = (rows) => [Math.min(CONFIG.maxWidth, Math.round(rows * aspect)), rows]
    const sim = size(CONFIG.simHeight)
    targets = { velocity: pair(...sim), pressure: pair(...sim), divergence: field(...sim), dye: pair(...size(CONFIG.dyeHeight)),
      texel: [1 / sim[0], 1 / sim[1]], aspect }
    gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, true)
    layers = drawLayers(width, height, ratio).map((picture) => {
      const made = texture(gl.LINEAR)
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, picture)
      return made
    })
    gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false)
    pointer = null
    paint()
  }

  function move(x, y) {
    const at = { x, y: 1 - y }
    const from = pointer || at
    const before = queued || { dx: 0, dy: 0 }
    queued = { ...at, dx: before.dx + at.x - from.x, dy: before.dy + at.y - from.y }
    pointer = at
    wake()
  }

  const lost = (event) => {
    event.preventDefault()
    cancelAnimationFrame(frame)
    frame = 0
    targets = null
    layers = []
    onLost?.()
  }
  canvas.addEventListener('webglcontextlost', lost)
  resize()

  return {
    move,
    leave: () => { pointer = null },
    resize,
    isRunning: () => frame !== 0,
    destroy() {
      cancelAnimationFrame(frame)
      frame = 0
      canvas.removeEventListener('webglcontextlost', lost)
      release()
      Object.values(programs).forEach(({ program }) => gl.deleteProgram(program))
    },
  }
}
