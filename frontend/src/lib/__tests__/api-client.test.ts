/**
 * api-client 單元測試 -- ApiError、錯誤訊息萃取、query 參數、HTTP 動詞、
 * FormData 上傳、AbortSignal 傳遞與 Blob 下載。
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  ApiError,
  apiDelete,
  apiFetchBlob,
  apiGet,
  apiPatch,
  apiPost,
  apiPostFormData,
  apiPut,
  isApiError,
} from '@/lib/api-client'

type FetchArgs = readonly [string, RequestInit?]

function stubFetch(response: Response) {
  const mock = vi.fn().mockResolvedValue(response)
  vi.stubGlobal('fetch', mock)
  return mock
}

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function firstCall(mock: ReturnType<typeof vi.fn>): FetchArgs {
  return mock.mock.calls[0] as unknown as FetchArgs
}

function blobResponse(status: number, blob: Blob): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    blob: () => Promise.resolve(blob),
  } as unknown as Response
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('api-client', () => {
  it('throws typed ApiError with extracted messages across envelope, detail, and fallback formats', async () => {
    const cases: ReadonlyArray<{
      readonly response: () => Response
      readonly status: number
      readonly expected: string
    }> = [
      {
        response: () => jsonResponse(400, { success: false, message: '參數錯誤', data: null }),
        status: 400,
        expected: '參數錯誤',
      },
      {
        response: () =>
          jsonResponse(422, {
            detail: [
              { loc: ['query', 'month'], msg: 'Field required', type: 'missing' },
              'raw-entry',
            ],
          }),
        status: 422,
        expected: 'Field required; raw-entry',
      },
      {
        response: () => jsonResponse(404, { detail: 'Not Found' }),
        status: 404,
        expected: 'Not Found',
      },
      {
        response: () => jsonResponse(422, { detail: [] }),
        status: 422,
        expected: 'HTTP 422',
      },
      {
        response: () => new Response('not json', { status: 502 }),
        status: 502,
        expected: 'HTTP 502',
      },
    ]

    for (const c of cases) {
      stubFetch(c.response())
      const err = await apiGet('/api/test').catch((e: unknown) => e)
      expect(isApiError(err)).toBe(true)
      expect(err).toBeInstanceOf(ApiError)
      expect((err as ApiError).status).toBe(c.status)
      expect((err as ApiError).message).toBe(c.expected)
      expect((err as ApiError).message).not.toContain('[object Object]')
    }
    expect(isApiError(new Error('plain'))).toBe(false)
  })

  it('apiGet builds query params, omits Content-Type, forwards signal, and handles 204', async () => {
    const controller = new AbortController()
    const mock = stubFetch(jsonResponse(200, { value: 42 }))

    await expect(
      apiGet<{ value: number }>(
        '/api/items',
        { keep: 'yes', num: 7, flag: false, skipUndef: undefined, skipEmpty: '' },
        { signal: controller.signal },
      ),
    ).resolves.toEqual({ value: 42 })

    const [url, init] = firstCall(mock)
    expect(url).toContain('keep=yes')
    expect(url).toContain('num=7')
    expect(url).toContain('flag=false')
    expect(url).not.toContain('skipUndef')
    expect(url).not.toContain('skipEmpty')
    expect(init?.credentials).toBe('include')
    expect(init?.headers).toBeUndefined()
    expect(init?.signal).toBe(controller.signal)

    stubFetch(new Response(null, { status: 204 }))
    await expect(apiGet('/api/empty')).resolves.toBeNull()
  })

  it('apiPost, apiPut, and apiPatch send JSON headers, serialized body, credentials, and signal', async () => {
    const controller = new AbortController()
    const cases = [
      { fn: apiPost, method: 'POST', path: '/api/things', payload: { name: 'a' } },
      { fn: apiPut, method: 'PUT', path: '/api/things/1', payload: { name: 'b' } },
      { fn: apiPatch, method: 'PATCH', path: '/api/things/1', payload: { name: 'c' } },
    ] as const

    for (const c of cases) {
      const mock = stubFetch(jsonResponse(200, { ok: c.method }))
      await expect(
        c.fn(c.path, c.payload, { signal: controller.signal }),
      ).resolves.toEqual({ ok: c.method })

      const [url, init] = firstCall(mock)
      expect(url.endsWith(c.path)).toBe(true)
      expect(init?.method).toBe(c.method)
      expect(init?.body).toBe(JSON.stringify(c.payload))
      expect(init?.headers).toEqual({ 'Content-Type': 'application/json' })
      expect(init?.credentials).toBe('include')
      expect(init?.signal).toBe(controller.signal)
    }
  })

  it('apiPostFormData sends FormData without Content-Type and throws ApiError on failure', async () => {
    const form = new FormData()
    form.append('file', new Blob(['{}']), 'creds.json')
    const controller = new AbortController()
    const mock = stubFetch(jsonResponse(200, { saved_path: '/tmp/c.json' }))

    await expect(
      apiPostFormData('/api/setup/gmail/credentials', form, {
        signal: controller.signal,
      }),
    ).resolves.toEqual({ saved_path: '/tmp/c.json' })

    const [, init] = firstCall(mock)
    expect(init?.method).toBe('POST')
    expect(init?.body).toBe(form)
    expect(init?.headers).toBeUndefined()
    expect(init?.credentials).toBe('include')
    expect(init?.signal).toBe(controller.signal)

    stubFetch(jsonResponse(400, { message: '檔案格式錯誤' }))
    const err = await apiPostFormData('/api/setup/gmail/credentials', form).catch(
      (e: unknown) => e,
    )
    expect(err).toBeInstanceOf(ApiError)
    expect((err as ApiError).status).toBe(400)
    expect((err as ApiError).message).toBe('檔案格式錯誤')
  })

  it('apiDelete omits Content-Type and handles 200 JSON and 204 No Content', async () => {
    const controller = new AbortController()
    const mock = stubFetch(jsonResponse(200, { deleted: true }))

    await expect(
      apiDelete('/api/things/1', { signal: controller.signal }),
    ).resolves.toEqual({ deleted: true })
    const [, init] = firstCall(mock)
    expect(init?.method).toBe('DELETE')
    expect(init?.headers).toBeUndefined()
    expect(init?.signal).toBe(controller.signal)

    stubFetch(new Response(null, { status: 204 }))
    await expect(apiDelete('/api/things/1')).resolves.toBeNull()
  })

  it('apiFetchBlob downloads Blob with params/signal and extracts ApiError body on non-ok', async () => {
    const controller = new AbortController()
    const mock = stubFetch(blobResponse(200, new Blob(['csv-data'])))

    const blob = await apiFetchBlob(
      '/api/export',
      { month: '2026-06', skip: undefined },
      { signal: controller.signal },
    )
    expect(blob).toBeInstanceOf(Blob)
    const [url, init] = firstCall(mock)
    expect(url).toContain('month=2026-06')
    expect(url).not.toContain('skip')
    expect(init?.headers).toBeUndefined()
    expect(init?.signal).toBe(controller.signal)

    stubFetch(jsonResponse(422, { message: '日期區間無效' }))
    const jsonErr = await apiFetchBlob('/api/export').catch((e: unknown) => e)
    expect(jsonErr).toBeInstanceOf(ApiError)
    expect((jsonErr as ApiError).status).toBe(422)
    expect((jsonErr as ApiError).message).toBe('日期區間無效')

    stubFetch(new Response(null, { status: 500 }))
    const rawErr = await apiFetchBlob('/api/export').catch((e: unknown) => e)
    expect(rawErr).toBeInstanceOf(ApiError)
    expect((rawErr as ApiError).status).toBe(500)
    expect((rawErr as ApiError).message).toBe('HTTP 500')
  })
})
