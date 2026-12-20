import {defineConfig} from 'vitest/config';
import react from '@vitejs/plugin-react';
export default defineConfig({plugins:[react()],server:{host:'127.0.0.1'},build:{rollupOptions:{output:{manualChunks:{charts:['lightweight-charts'],react:['react','react-dom']}}}},test:{environment:'jsdom',maxWorkers:1,clearMocks:true,restoreMocks:true}});