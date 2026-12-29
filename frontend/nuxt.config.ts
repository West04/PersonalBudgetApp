// https://nuxt.com/docs/api/configuration/nuxt-config
const isStaticSpa = process.env.NUXT_SSR === 'false'

export default defineNuxtConfig({
  compatibilityDate: '2025-07-15',
  devtools: { enabled: true },
  ssr: !isStaticSpa,
  css: ['~/assets/css/tokens.css', '~/assets/css/themes.css', '~/assets/css/base.css'],
  routeRules: isStaticSpa ? {} : {
    '/api/**': { proxy: 'http://backend:8000/**' }
  }
})
