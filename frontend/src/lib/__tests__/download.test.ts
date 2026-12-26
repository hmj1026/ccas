import { afterEach, describe, expect, it, vi } from 'vitest'
import { downloadBlob } from '../download'

describe('downloadBlob', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('creates an object URL, clicks a temporary download anchor, and revokes the URL', () => {
    const createSpy = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:unit-url')
    const revokeSpy = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    const clicked: Array<{ href: string; download: string; connected: boolean }> = []
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(function (this: HTMLAnchorElement) {
        clicked.push({
          href: this.href,
          download: this.download,
          connected: this.isConnected,
        })
      })

    const blob = new Blob(['a,b\n1,2'], { type: 'text/csv' })
    downloadBlob(blob, 'report.csv')

    expect(createSpy).toHaveBeenCalledWith(blob)
    expect(clicked).toEqual([
      { href: 'blob:unit-url', download: 'report.csv', connected: true },
    ])
    expect(document.querySelector('a[download="report.csv"]')).toBeNull()
    expect(revokeSpy).toHaveBeenCalledWith('blob:unit-url')
    clickSpy.mockRestore()
  })

  it('still removes the anchor and revokes the URL when click throws', () => {
    vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:err-url')
    const revokeSpy = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(() => {
        throw new Error('click blocked')
      })

    expect(() => downloadBlob(new Blob(['x']), 'fail.csv')).toThrow('click blocked')
    expect(document.querySelector('a[download="fail.csv"]')).toBeNull()
    expect(revokeSpy).toHaveBeenCalledWith('blob:err-url')
    clickSpy.mockRestore()
  })
})
