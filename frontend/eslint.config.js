import js from '@eslint/js'
import globals from 'globals'
import reactHooks from 'eslint-plugin-react-hooks'
import reactRefresh from 'eslint-plugin-react-refresh'
import tseslint from 'typescript-eslint'
import { defineConfig, globalIgnores } from 'eslint/config'

export default defineConfig([
  globalIgnores(['dist']),
  {
    files: ['**/*.{ts,tsx}'],
    extends: [
      js.configs.recommended,
      tseslint.configs.recommended,
      reactHooks.configs.flat.recommended,
      reactRefresh.configs.vite,
    ],
    languageOptions: {
      ecmaVersion: 2020,
      globals: globals.browser,
    },
    rules: {
      'no-restricted-properties': [
        'error',
        {
          object: 'URL',
          property: 'createObjectURL',
          message:
            "Use downloadBlob from '@/lib/download' instead of URL.createObjectURL; unit tests inherit the default stub from src/test-setup.ts.",
        },
        {
          object: 'URL',
          property: 'revokeObjectURL',
          message:
            "Use downloadBlob from '@/lib/download' instead of URL.revokeObjectURL; unit tests inherit the default stub from src/test-setup.ts.",
        },
      ],
    },
  },
  {
    files: ['src/**/*.{test,spec}.{ts,tsx}'],
    rules: {
      'no-restricted-syntax': [
        'error',
        ...[
          // it(), it.only(), it.each([])(), it.each``()
          ...['callee', 'callee.object', 'callee.callee.object', 'callee.tag.object'].flatMap(
            (path) => [
              `CallExpression[${path}.name=/^(it|test|describe)$/] > :function ~ Literal[raw=/^[0-9]/]`,
              `CallExpression[${path}.name=/^(it|test|describe)$/] > ObjectExpression > Property[key.name='timeout']`,
            ],
          ),
          'CallExpression[callee.name=/^(before|after)(Each|All)$/] > Literal[raw=/^[0-9]/]',
          // waitFor(), vi.waitFor(), screen.findByRole(), findByRole()
          ...['callee', 'callee.property'].flatMap((path) => [
            `CallExpression[${path}.name=/^(waitFor|waitUntil|waitForElementToBeRemoved)$/] > :function ~ Literal[raw=/^[0-9]/]`,
            `CallExpression[${path}.name=/^(waitFor|waitUntil|waitForElementToBeRemoved|find(All)?By.*)$/] > ObjectExpression > Property[key.name='timeout']`,
          ]),
        ].map((selector) => ({
          selector,
          message:
            'Remove this limit: tests share testTimeout in vite.config.ts and asyncUtilTimeout in src/test-setup.ts, so a busy machine does not fail them.',
        })),
      ],
    },
  },
  {
    files: [
      'src/lib/download.ts',
      'src/lib/__tests__/download.test.ts',
      'src/test-setup.ts',
    ],
    rules: {
      'no-restricted-properties': 'off',
    },
  },
])
