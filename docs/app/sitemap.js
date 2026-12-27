// Routes come from content/**/*.mdx via scripts/generate-agent-docs.mjs, which
// runs before every build, so new pages reach the sitemap without edits here.
import routes from './routes.generated.json'

const BASE_URL = 'https://solathon.vercel.app'

export default function sitemap() {
  return routes.map(({ path, lastModified }) => ({
    url: `${BASE_URL}${path === '/' ? '' : path}`,
    ...(lastModified ? { lastModified } : {}),
    changeFrequency: 'weekly',
    priority: path === '/' ? 1.0 : path.split('/').length > 3 ? 0.7 : 0.9
  }))
}
