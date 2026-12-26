import { readFileSync, readdirSync } from 'node:fs';
import { join } from 'node:path';
import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';

const demoModule = /\/src\/(?:data\/fixtures\.|platform\/fixture(?:Preview)?\.|r42\/(?:demo\.|sim\/|simEngine\.|(?:AccountView|ActionSheet|MarketView|OpportunitiesView|SystemView|TradeDetailView)\.tsx|(?:account|market|system|opportunities|action-sheet|trade-detail|charts)\/(?!Live|MarketCandleChart)[^/]+\.tsx))/;

// Remove only simple class-rooted rules exclusive to the simulator. Keep mixed
// selectors, theme rules and shared controls in their original cascade order.
function demoClasses() {
  const live = new Set<string>();
  const demo = new Set<string>();
  for (const file of readdirSync('src/r42', { recursive: true, encoding: 'utf8' })) {
    if (!file.endsWith('.tsx')) continue;
    const path = join('src/r42', file);
    const classes = demoModule.test('/' + path.replaceAll('\\', '/')) ? demo : live;
    for (const name of readFileSync(path, 'utf8').match(/r42-[\w-]+/g) ?? []) classes.add(name);
  }
  for (const name of live) demo.delete(name);
  return demo;
}

export default defineConfig(({ command }) => {
  const excluded = command === 'build' ? demoClasses() : new Set<string>();
  return {
    plugins: [react(), {
      name: 'live-terminal-only',
      apply: 'build',
      generateBundle(_, bundle) {
        for (const chunk of Object.values(bundle)) {
          if (chunk.type !== 'chunk') continue;
          for (const id of Object.keys(chunk.modules)) {
            if (demoModule.test(id)) this.error(`Demo module in production: ${id}`);
          }
        }
      },
    }],
    css: { postcss: { plugins: [{
      postcssPlugin: 'omit-demo-styles',
      Rule(rule) {
        if (rule.selectors.every(s => excluded.has(s.match(/^\.(r42-[\w-]+)/)?.[1] ?? ''))) rule.remove();
      },
    }] } },
    server: { host: '127.0.0.1' },
    build: { rollupOptions: { output: { manualChunks: { charts: ['lightweight-charts'], react: ['react','react-dom'] } } } },
    test: { environment: 'jsdom', maxWorkers: 1, clearMocks: true, restoreMocks: true },
  };
});
