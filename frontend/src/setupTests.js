import '@testing-library/jest-dom/vitest'
import { cleanup } from '@testing-library/react'
import { afterEach, beforeEach } from 'vitest'
import { markTourSeen } from './tourSeen'

beforeEach(() => markTourSeen()) // the tour covers the page; its own tests start without this
afterEach(() => cleanup())
