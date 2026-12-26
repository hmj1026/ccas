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
