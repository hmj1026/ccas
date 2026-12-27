/**
 * route-imports 測試 -- 驗證所有導出皆為 dynamic import 工廠且能成功解析為模組物件。
 */
import { describe, expect, it } from 'vitest'
import * as routeImports from '@/lib/route-imports'

type ImportFactory = () => Promise<Record<string, unknown>>

const factories = Object.entries(routeImports) as ReadonlyArray<
  readonly [string, ImportFactory]
>

describe('route-imports', () => {
  it('exports only dynamic import factories that resolve to non-empty module objects', async () => {
    expect(factories.length).toBeGreaterThan(0)
    const modules = await Promise.all(
      factories.map(async ([, factory]) => {
        expect(typeof factory).toBe('function')
        return factory()
      }),
    )
    for (const mod of modules) {
      expect(mod).toBeTruthy()
      expect(typeof mod).toBe('object')
      expect(Object.keys(mod).length).toBeGreaterThan(0)
    }
  })
})
