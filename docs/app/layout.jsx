import Image from 'next/image'
import { Head } from 'nextra/components'
import { getPageMap } from 'nextra/page-map'
import { Footer, Layout, Navbar } from 'nextra-theme-docs'
import 'nextra-theme-docs/style.css'
import './globals.css'

const siteUrl = 'https://solathon.vercel.app'
const description =
  'Solathon 3 is the fastest pure-Python Solana SDK — zero Rust bindings, pooled HTTP/2 JSON-RPC, multiplexed WebSocket PubSub, v0/v1 transactions, Token-2022 extensions, ALT, Stake, Borsh, and Solana Pay.'

export const metadata = {
  metadataBase: new URL(siteUrl),
  title: {
    default: 'Solathon — High-Performance Pure-Python Solana SDK',
    template: '%s | Solathon Docs'
  },
  description,
  applicationName: 'Solathon',
  authors: [{ name: 'GitBolt', url: 'https://github.com/GitBolt' }],
  creator: 'GitBolt',
  publisher: 'Solathon',
  keywords: [
    'Solana Python SDK',
    'Solathon',
    'pure Python Solana',
    'Solana RPC Python',
    'Solana WebSocket Python',
    'Token-2022 Python',
    'Solana Pay Python',
    'Versioned Transactions Python',
    'Address Lookup Table Solana',
    'Solana Borsh Python',
    'solana-py alternative'
  ],
  robots: {
    index: true,
    follow: true,
    googleBot: {
      index: true,
      follow: true,
      'max-video-preview': -1,
      'max-image-preview': 'large',
      'max-snippet': -1
    }
  },
  alternates: {
    canonical: siteUrl
  },
  manifest: '/site.webmanifest',
  icons: {
    icon: [
      { url: '/favicon-16x16.png', sizes: '16x16', type: 'image/png' },
      { url: '/favicon-32x32.png', sizes: '32x32', type: 'image/png' },
      { url: '/favicon-96x96.png', sizes: '96x96', type: 'image/png' }
    ],
    apple: '/apple-touch-icon.png'
  },
  openGraph: {
    title: 'Solathon — High-Performance Pure-Python Solana SDK',
    description,
    url: siteUrl,
    images: [{ url: '/og.png', width: 1200, height: 630, alt: 'Solathon Pure-Python Solana SDK' }],
    siteName: 'Solathon',
    locale: 'en_US',
    type: 'website'
  },
  twitter: {
    card: 'summary_large_image',
    title: 'Solathon — High-Performance Pure-Python Solana SDK',
    description,
    images: ['/og.png']
  }
}

const jsonLd = {
  '@context': 'https://schema.org',
  '@type': 'SoftwareSourceCode',
  name: 'Solathon',
  description,
  url: siteUrl,
  codeRepository: 'https://github.com/GitBolt/solathon',
  programmingLanguage: {
    '@type': 'ComputerLanguage',
    name: 'Python'
  },
  runtimePlatform: 'Python 3.11+',
  license: 'https://opensource.org/licenses/MIT',
  version: '3.0.0'
}

const navbar = (
  <Navbar
    logo={
      <span className="solathon-logo">
        <Image src="/solathon.svg" alt="Solathon logo" width={28} height={28} priority />
        <strong>Solathon</strong>
        <span className="solathon-version-pill">v3.0</span>
      </span>
    }
    projectLink="https://github.com/GitBolt/solathon"
  />
)

const footer = (
  <Footer>
    <div className="solathon-footer">
      <span>MIT {new Date().getFullYear()} © Solathon — Pure-Python Solana SDK.</span>
      <div className="solathon-footer-links">
        <a href="https://pypi.org/project/solathon/" target="_blank" rel="noreferrer">
          PyPI
        </a>
        <a href="https://github.com/GitBolt/solathon" target="_blank" rel="noreferrer">
          GitHub
        </a>
        <a href="https://github.com/GitBolt/solathon/blob/master/CHANGELOG.md" target="_blank" rel="noreferrer">
          Changelog
        </a>
        <a href="https://solana.com/docs" target="_blank" rel="noreferrer">
          Solana Docs
        </a>
      </div>
    </div>
  </Footer>
)

export default async function RootLayout({ children }) {
  return (
    <html lang="en" dir="ltr" suppressHydrationWarning>
      <Head backgroundColor={{ light: '#ffffff', dark: '#09090b' }}>
        <script
          type="application/ld+json"
          dangerouslySetInnerHTML={{ __html: JSON.stringify(jsonLd) }}
        />
      </Head>
      <body>
        <Layout
          navbar={navbar}
          pageMap={await getPageMap()}
          docsRepositoryBase="https://github.com/GitBolt/solathon/tree/master/docs/content"
          editLink="Edit this page on GitHub"
          feedback={{ labels: 'documentation' }}
          footer={footer}
          navigation
          sidebar={{ autoCollapse: true, defaultMenuCollapseLevel: 2 }}
        >
          {children}
        </Layout>
      </body>
    </html>
  )
}
