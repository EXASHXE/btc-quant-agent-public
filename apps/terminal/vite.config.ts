import {defineConfig} from 'vitest/config';
import react from '@vitejs/plugin-react';
import tailwind from '@tailwindcss/vite';
export default defineConfig({plugins:[react(),tailwind()],server:{host:'127.0.0.1'},build:{rollupOptions:{output:{manualChunks:{charts:['lightweight-charts'],react:['react','react-dom']}}}},test:{environment:'jsdom',maxWorkers:1,clearMocks:true,restoreMocks:true}});