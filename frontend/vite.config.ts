import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

export default defineConfig({
  plugins: [react(), tailwindcss()],
  build: {
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes('node_modules')) {
            if (id.includes('react-router')) return 'router-vendor';
            if (id.includes('i18next')) return 'i18n-vendor';
            if (id.includes('react-dom') || id.includes('node_modules/react/')) return 'react-vendor';
          }
        },
      },
    },
  },
})
