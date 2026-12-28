import { defineConfig } from 'vitest/config';

export default defineConfig({
  test: {
    include: ['tests/**/*.test.ts', 'tests/**/*.test.tsx'],
    environment: 'node',
    globals: false,
    // Avoid oversubscribing workers beyond the longest test file's critical path.
    maxWorkers: 6,
    // The texts the tests expect are English on every computer.
    env: { OPENPROGRAM_LANGUAGE: 'en' },
  },
});
