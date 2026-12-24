import { defineConfig } from 'vitest/config';

export default defineConfig({
  test: {
    include: ['tests/**/*.test.ts', 'tests/**/*.test.tsx'],
    environment: 'node',
    globals: false,
    // The texts the tests expect are English on every computer.
    env: { OPENPROGRAM_LANGUAGE: 'en' },
  },
  esbuild: {
    jsx: 'automatic',
  },
});
