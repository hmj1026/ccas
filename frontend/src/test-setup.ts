/**
 * Vitest 全域測試設定。
 *
 * 載入 jest-dom 擴充 matchers（如 toBeInTheDocument、toHaveClass 等），
 * 讓所有測試檔案可直接使用 DOM 斷言。
 */
import '@testing-library/jest-dom/vitest'
import { configure } from '@testing-library/react'
import { afterEach, beforeEach, vi } from 'vitest'
import { teardownActiveProviderRender } from './test-utils'

// findBy* and waitFor return as soon as they succeed, so this only bounds a
// failure. The 1 s default is reached by a busy machine.
configure({ asyncUtilTimeout: 15_000 })

// Vitest 5's URL.createObjectURL bridge throws on jsdom 31 Blobs; install a
// clean default stub for every unit test so tests never add ad-hoc polyfills.
beforeEach(() => {
  vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:test-object-url')
  vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
})

afterEach(async () => {
  await teardownActiveProviderRender()
  vi.restoreAllMocks()
})
