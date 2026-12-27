/**
 * Setup secrets 頁測試（oauth-onboarding-ui §10.7）。
 *
 * 覆蓋：
 * - 來源 badge 渲染（db / env / none）
 * - master.key 警告 banner 永久顯示
 * - import-from-env 橫幅 + mutation
 * - 設定密碼 dialog 觸發 PUT
 * - 刪除密碼 dialog 觸發 DELETE
 */
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import SetupSecretsPage from '../secrets'
import { renderWithProviders } from '@/test-utils'

vi.mock('@/lib/api-client', () => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiPut: vi.fn(),
  apiDelete: vi.fn(),
}))

import { apiDelete, apiGet, apiPost, apiPut } from '@/lib/api-client'

const mockApiGet = vi.mocked(apiGet)
const mockApiPut = vi.mocked(apiPut)
const mockApiPost = vi.mocked(apiPost)
const mockApiDelete = vi.mocked(apiDelete)

const baseItems = [
  {
    bank_code: 'CTBC',
    has_db_secret: true,
    has_env_secret: false,
    effective_source: 'db' as const,
  },
  {
    bank_code: 'ESUN',
    has_db_secret: false,
    has_env_secret: true,
    effective_source: 'env' as const,
  },
  {
    bank_code: 'HSBC',
    has_db_secret: false,
    has_env_secret: false,
    effective_source: 'none' as const,
  },
]

beforeEach(() => {
  vi.clearAllMocks()
})

describe('SetupSecretsPage', () => {
  it('renders source badges and the permanent master.key warning', async () => {
    mockApiGet.mockResolvedValue({
      success: true,
      data: baseItems,
      message: '',
    })

    renderWithProviders(<SetupSecretsPage />)

    await waitFor(() =>
      expect(screen.getByText('CTBC')).toBeInTheDocument(),
    )
    expect(screen.getByLabelText('目前來源：DB')).toBeInTheDocument()
    expect(screen.getByLabelText('目前來源：env')).toBeInTheDocument()
    expect(screen.getByLabelText('目前來源：未設定')).toBeInTheDocument()
    expect(screen.getByRole('note')).toHaveTextContent('master.key')
  })

  it('shows import-from-env banner when env-only secrets exist', async () => {
    mockApiGet.mockResolvedValue({
      success: true,
      data: baseItems,
      message: '',
    })
    mockApiPost.mockResolvedValue({
      success: true,
      data: {
        imported: 1,
        skipped_already_in_db: 0,
        bank_codes_imported: ['ESUN'],
      },
      message: '',
    })

    const user = userEvent.setup()
    renderWithProviders(<SetupSecretsPage />)

    const button = await screen.findByRole('button', {
      name: '一鍵匯入 env 密碼',
    })
    await user.click(button)

    await waitFor(() =>
      expect(mockApiPost).toHaveBeenCalledWith(
        '/api/setup/secrets/import-from-env',
        {},
      ),
    )
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('已匯入 1'),
    )

    mockApiPost.mockRejectedValueOnce(new Error('匯入失敗'))
    await user.click(button)
    expect(await screen.findByRole('alert')).toHaveTextContent('匯入失敗')
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
  })

  it('sets a password, keeping errors in the dialog and clearing input on close', async () => {
    mockApiGet.mockResolvedValue({
      success: true,
      data: [baseItems[2]!],
      message: '',
    })
    mockApiPut.mockRejectedValueOnce(new Error('master.key 不符'))
    mockApiPut.mockResolvedValueOnce({
      success: true,
      data: { bank_code: 'HSBC', effective_source: 'db' },
      message: '',
    })

    const user = userEvent.setup()
    renderWithProviders(<SetupSecretsPage />)

    await user.click(
      await screen.findByRole('button', { name: '設定 HSBC 密碼' }),
    )
    // 無 env-only 條目時不顯示匯入橫幅。
    expect(
      screen.queryByRole('button', { name: '一鍵匯入 env 密碼' }),
    ).not.toBeInTheDocument()
    await user.type(await screen.findByLabelText('HSBC 新密碼'), 'wrong-pw')
    await user.click(screen.getByRole('button', { name: '儲存 HSBC 密碼' }))
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('master.key 不符')
    expect(screen.getByRole('dialog')).toContainElement(alert)

    await user.click(screen.getByRole('button', { name: '取消' }))
    await waitFor(() =>
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument(),
    )
    await user.click(screen.getByRole('button', { name: '設定 HSBC 密碼' }))
    const input = await screen.findByLabelText('HSBC 新密碼')
    expect(input).toHaveValue('')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    await user.type(input, 'super-secret-pw')
    await user.click(screen.getByRole('button', { name: '儲存 HSBC 密碼' }))

    await waitFor(() =>
      expect(mockApiPut).toHaveBeenCalledWith(
        '/api/setup/secrets/HSBC',
        { password: 'super-secret-pw' },
      ),
    )
  })

  it('submits DELETE when user confirms in delete dialog', async () => {
    mockApiGet.mockResolvedValue({
      success: true,
      data: [baseItems[0]!],
      message: '',
    })
    mockApiDelete.mockRejectedValueOnce(new Error('刪除失敗'))
    mockApiDelete.mockResolvedValueOnce({
      success: true,
      data: { bank_code: 'CTBC', effective_source: 'none' },
      message: '',
    })

    const user = userEvent.setup()
    renderWithProviders(<SetupSecretsPage />)

    await user.click(
      await screen.findByRole('button', { name: '刪除 CTBC DB 密碼' }),
    )
    const confirm = await screen.findByRole('button', { name: '確認刪除 CTBC' })
    await user.click(confirm)
    const alert = await screen.findByRole('alert')
    expect(screen.getByRole('dialog')).toContainElement(alert)
    expect(alert).toHaveTextContent('刪除失敗')

    await user.click(confirm)
    await waitFor(() =>
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument(),
    )
    expect(mockApiDelete).toHaveBeenLastCalledWith('/api/setup/secrets/CTBC')
  })

  it('adds, displays, and deletes extra password candidates without exposing secrets', async () => {
    mockApiGet.mockResolvedValue({
      success: true,
      data: [
        {
          ...baseItems[0]!,
          extra_candidates: [
            {
              id: 7,
              label: '證券對帳單',
              created_at: '2026-12-26T00:00:00Z',
            },
            {
              id: 8,
              label: '',
              created_at: '2026-12-26T01:00:00Z',
            },
          ],
        },
      ],
      message: '',
    })
    mockApiPost.mockResolvedValue({
      success: true,
      data: {
        id: 9,
        label: '期貨帳單',
        created_at: '2026-12-26T02:00:00Z',
      },
      message: '',
    })
    mockApiDelete.mockResolvedValue({
      success: true,
      data: { bank_code: 'CTBC', deleted_id: 7 },
      message: '',
    })

    const user = userEvent.setup()
    renderWithProviders(<SetupSecretsPage />)

    expect(await screen.findByText('證券對帳單')).toBeInTheDocument()
    expect(screen.getByText('備用密碼 #8')).toBeInTheDocument()

    await user.click(
      screen.getByRole('button', { name: '新增 CTBC 備用密碼' }),
    )
    await user.type(
      await screen.findByLabelText('CTBC 備用密碼標籤'),
      '期貨帳單',
    )
    await user.type(
      screen.getByLabelText('CTBC 備用密碼'),
      'broker-secret-pw',
    )
    await user.click(
      screen.getByRole('button', { name: '儲存 CTBC 備用密碼' }),
    )

    await waitFor(() =>
      expect(mockApiPost).toHaveBeenCalledWith(
        '/api/setup/secrets/CTBC/candidates',
        { password: 'broker-secret-pw', label: '期貨帳單' },
      ),
    )

    await user.click(
      await screen.findByRole('button', {
        name: '刪除 CTBC 備用密碼 證券對帳單',
      }),
    )
    // 先確認才刪除。
    const confirm = await screen.findByRole('button', {
      name: '確認刪除 CTBC 備用密碼 證券對帳單',
    })
    expect(mockApiDelete).not.toHaveBeenCalled()
    await user.click(confirm)
    await waitFor(() =>
      expect(mockApiDelete).toHaveBeenCalledWith(
        '/api/setup/secrets/CTBC/candidates/7',
      ),
    )
  })
})
