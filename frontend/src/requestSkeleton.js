const BY_TYPE = { int: 0, float: 0, number: 0, str: '', string: '', bool: false, boolean: false, list: [], dict: {} }

// A starting request body for a function with no recorded example: every parameter, filled with its
// default or an empty value of its declared type (null when the type is unknown).
export function requestSkeleton(args) {
  const body = {}
  for (const arg of args) {
    if (!arg || typeof arg.name !== 'string') continue
    if (arg.default !== null && arg.default !== undefined) body[arg.name] = arg.default
    else {
      const base = String(arg.type || '').toLowerCase().split('[')[0]
      body[arg.name] = base in BY_TYPE ? BY_TYPE[base] : null
    }
  }
  return body
}
