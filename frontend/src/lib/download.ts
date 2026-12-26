/**
 * 單一瀏覽器 Blob 檔案下載入口。
 *
 * 所有前端匯出功能統一透過此函式觸發下載並回收 object URL，
 * 避免各頁面各自呼叫 URL.createObjectURL/URL.revokeObjectURL 並在測試重複 polyfill。
 */
export function downloadBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  try {
    a.click()
  } finally {
    a.remove()
    URL.revokeObjectURL(url)
  }
}
