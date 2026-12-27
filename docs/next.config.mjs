import nextra from 'nextra'

const withNextra = nextra({})

// Clients that ask for Markdown (`Accept: text/markdown`, which several AI
// coding agents send) get the generated .md copy of a page instead of HTML.
// The same files are always reachable directly by adding `.md` to a page URL.
const wantsMarkdown = [{ type: 'header', key: 'accept', value: '(.*)text/markdown(.*)' }]

export default withNextra({
  poweredByHeader: false,
  reactStrictMode: true,
  turbopack: {
    root: process.cwd(),
    resolveAlias: {
      'next-mdx-import-source-file': './mdx-components.js'
    }
  },
  async rewrites() {
    return {
      beforeFiles: [
        { source: '/', has: wantsMarkdown, destination: '/index.md' },
        {
          source: '/:path((?!_next/|api/)(?:[^/.]+/)*[^/.]+)',
          has: wantsMarkdown,
          destination: '/:path.md'
        }
      ]
    }
  },
  async headers() {
    return [
      {
        source: '/:file(llms\\.txt|llms-full\\.txt)',
        headers: [{ key: 'Content-Type', value: 'text/plain; charset=utf-8' }]
      },
      {
        source: '/:path*.md',
        headers: [{ key: 'Content-Type', value: 'text/markdown; charset=utf-8' }]
      }
    ]
  }
})
