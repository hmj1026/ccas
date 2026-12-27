/**
 * API client -- 封裝 fetch，統一 session cookie 認證與錯誤處理。
 */

const API_BASE = import.meta.env.VITE_API_BASE ?? ''

/** JSON body 請求共用的標準 headers。 */
const JSON_HEADERS: HeadersInit = { 'Content-Type': 'application/json' }

/** Query 參數物件型別（undefined 與空字串會自動略過）。 */
export type QueryParams = Record<string, string | number | boolean | undefined>

/** 可選的 fetch 請求設定（目前支援 AbortSignal 取消飛行中請求）。 */
export interface ApiRequestOptions {
  readonly signal?: AbortSignal
}

/**
 * 帶 HTTP 狀態碼的型別化 API 錯誤。
 * 供 React Query 區分 4xx（跳過重試 / 401 失效 session）與 5xx / 網路錯誤。
 */
export class ApiError extends Error {
  readonly status: number

  constructor(message: string, status: number) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

/** 判斷錯誤是否為 {@link ApiError}。 */
export function isApiError(error: unknown): error is ApiError {
  return error instanceof ApiError
}

/**
 * 從錯誤回應 body 萃取可讀的錯誤訊息。
 * 優先序：`message` 欄位 → FastAPI 422 `detail` 陣列（串接各項 msg）
 * → `detail` 字串 → HTTP 狀態碼。
 *
 * @param body - 解析後的回應 body（可能為 null）
 * @param status - HTTP 狀態碼，作為最後 fallback
 */
export function extractErrorMessage(body: unknown, status: number): string {
  if (body && typeof body === 'object') {
    if ('message' in body) {
      const { message } = body as { message: unknown }
      if (typeof message === 'string' && message) return message
    }
    // 保留 detail fallback 以相容 FastAPI 422 validation error 陣列與標準 HTTPException 回應。
    if ('detail' in body) {
      const { detail } = body as { detail: unknown }
      if (Array.isArray(detail)) {
        // Defensive: raw FastAPI validation errors are objects with a `msg`
        // field; join them so users never see "[object Object]".
        const joined = detail
          .map((item) =>
            item && typeof item === 'object' && 'msg' in item
              ? String((item as { msg: unknown }).msg)
              : String(item),
          )
          .join('; ')
        if (joined) return joined
      } else if (detail !== null && detail !== undefined) {
        return String(detail)
      }
    }
  }
  return `HTTP ${status}`
}

/** 組合 API URL 與非空 query 參數。 */
function buildUrl(path: string, params?: QueryParams): string {
  const url = new URL(`${API_BASE}${path}`, window.location.origin)
  if (params) {
    for (const [key, value] of Object.entries(params)) {
      if (value !== undefined && value !== '') {
        url.searchParams.set(key, String(value))
      }
    }
  }
  return url.toString()
}

/**
 * 解析 fetch Response，非 2xx 時拋出帶 HTTP 狀態碼的 {@link ApiError}。
 * 優先從回應 body 的 `message` 或 `detail` 欄位取得錯誤訊息。
 *
 * @param response - 原始 fetch Response
 * @returns 解析後的 JSON 資料
 * @throws {ApiError} HTTP 狀態非 OK 時
 */
async function handleResponse<T>(response: Response): Promise<T> {
  if (!response.ok) {
    const body = await response.json().catch(() => null)
    throw new ApiError(extractErrorMessage(body, response.status), response.status)
  }
  if (response.status === 204) {
    return null as T
  }
  return response.json() as Promise<T>
}

/**
 * 發送 GET 請求，支援 query 參數與 AbortSignal。
 * undefined 與空字串的參數會自動略過。
 *
 * @param path - API 路徑（含前綴 `/api/...`）
 * @param params - 可選的 query 參數，值為 undefined 或空字串時略過
 * @param options - 可選的請求設定（例如 `signal`）
 * @returns 解析後的 JSON 回應
 */
export async function apiGet<T>(
  path: string,
  params?: QueryParams,
  options?: ApiRequestOptions,
): Promise<T> {
  const response = await fetch(buildUrl(path, params), {
    credentials: 'include',
    ...(options?.signal ? { signal: options.signal } : {}),
  })
  return handleResponse<T>(response)
}

/**
 * 發送 POST 請求，body 序列化為 JSON。
 *
 * @param path - API 路徑
 * @param body - 請求 body
 * @param options - 可選的請求設定（例如 `signal`）
 * @returns 解析後的 JSON 回應
 */
export async function apiPost<T>(
  path: string,
  body: unknown,
  options?: ApiRequestOptions,
): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify(body),
    credentials: 'include',
    ...(options?.signal ? { signal: options.signal } : {}),
  })
  return handleResponse<T>(response)
}

/**
 * 發送 multipart/form-data POST 請求（例如檔案上傳）。
 * 不手動設定 Content-Type，由瀏覽器自動附帶 boundary。
 *
 * @param path - API 路徑
 * @param body - FormData 物件
 * @param options - 可選的請求設定（例如 `signal`）
 * @returns 解析後的 JSON 回應
 */
export async function apiPostFormData<T>(
  path: string,
  body: FormData,
  options?: ApiRequestOptions,
): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    method: 'POST',
    body,
    credentials: 'include',
    ...(options?.signal ? { signal: options.signal } : {}),
  })
  return handleResponse<T>(response)
}

/**
 * 發送 PUT 請求，body 序列化為 JSON。
 *
 * @param path - API 路徑
 * @param body - 請求 body（完整替換）
 * @param options - 可選的請求設定（例如 `signal`）
 * @returns 解析後的 JSON 回應
 */
export async function apiPut<T>(
  path: string,
  body: unknown,
  options?: ApiRequestOptions,
): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    method: 'PUT',
    headers: JSON_HEADERS,
    body: JSON.stringify(body),
    credentials: 'include',
    ...(options?.signal ? { signal: options.signal } : {}),
  })
  return handleResponse<T>(response)
}

/**
 * 發送 PATCH 請求，body 序列化為 JSON。
 *
 * @param path - API 路徑
 * @param body - 請求 body（部分更新）
 * @param options - 可選的請求設定（例如 `signal`）
 * @returns 解析後的 JSON 回應
 */
export async function apiPatch<T>(
  path: string,
  body: unknown,
  options?: ApiRequestOptions,
): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    method: 'PATCH',
    headers: JSON_HEADERS,
    body: JSON.stringify(body),
    credentials: 'include',
    ...(options?.signal ? { signal: options.signal } : {}),
  })
  return handleResponse<T>(response)
}

/**
 * 發送 DELETE 請求。
 *
 * @param path - API 路徑（含資源 ID）
 * @param options - 可選的請求設定（例如 `signal`）
 * @returns 解析後的 JSON 回應
 */
export async function apiDelete<T>(
  path: string,
  options?: ApiRequestOptions,
): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    method: 'DELETE',
    credentials: 'include',
    ...(options?.signal ? { signal: options.signal } : {}),
  })
  return handleResponse<T>(response)
}

/**
 * 發送 GET 請求並回傳原始 Blob，用於 CSV / Excel / PDF 下載。
 * 非 OK 時解析回應 body 並拋出 {@link ApiError}。
 *
 * @param path - API 路徑
 * @param params - 可選的 query 參數
 * @param options - 可選的請求設定（例如 `signal`）
 * @returns 回應的 Blob 資料
 * @throws {ApiError} HTTP 狀態非 OK 時
 */
export async function apiFetchBlob(
  path: string,
  params?: QueryParams,
  options?: ApiRequestOptions,
): Promise<Blob> {
  const response = await fetch(buildUrl(path, params), {
    credentials: 'include',
    ...(options?.signal ? { signal: options.signal } : {}),
  })
  if (!response.ok) {
    const body = await response.json().catch(() => null)
    throw new ApiError(extractErrorMessage(body, response.status), response.status)
  }
  return response.blob()
}
