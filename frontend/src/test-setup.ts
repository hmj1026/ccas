/**
 * Vitest 全域測試設定。
 *
 * 載入 jest-dom 擴充 matchers（如 toBeInTheDocument、toHaveClass 等），
 * 讓所有測試檔案可直接使用 DOM 斷言。
 */
import '@testing-library/jest-dom/vitest'
import { afterEach } from 'vitest'
import { teardownActiveProviderRender } from './test-utils'

afterEach(async () => {
  await teardownActiveProviderRender()
})
