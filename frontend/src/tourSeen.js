// The tour opens by itself on every visit until the person skips or finishes it once; from then on only the Tour button
// opens it. Remembered per browser. Where storage is blocked the answer lasts until the page is reloaded.
const KEY = 'n2a.tourSeen'
let seenThisPage = false

export function tourSeen() {
  try {
    return seenThisPage || window.localStorage.getItem(KEY) === 'yes'
  } catch {
    return seenThisPage
  }
}

export function markTourSeen() {
  seenThisPage = true
  try {
    window.localStorage.setItem(KEY, 'yes')
  } catch {
    // remembered for this page only
  }
}

export function forgetTourSeen() {
  seenThisPage = false
  try {
    window.localStorage.removeItem(KEY)
  } catch {
    // nothing was stored
  }
}
