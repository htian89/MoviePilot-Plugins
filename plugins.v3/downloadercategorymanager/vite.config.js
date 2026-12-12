import federation from '@originjs/vite-plugin-federation'
import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vite'

export default defineConfig({
  plugins: [
    vue(),
    federation({
      name: 'DownloaderCategoryManager',
      filename: 'remoteEntry.js',
      exposes: { './Config': './src/Config.vue', './Page': './src/Page.vue' },
      shared: { vue: { requiredVersion: false, generate: false } },
    }),
  ],
  build: { target: 'esnext', rollupOptions: { input: {} } },
})
