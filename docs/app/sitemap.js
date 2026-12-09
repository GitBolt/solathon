const BASE_URL = 'https://solathon.vercel.app'

const ROUTES = [
  { path: '/', priority: 1.0, changeFrequency: 'weekly' },
  { path: '/clients/client', priority: 0.9, changeFrequency: 'weekly' },
  { path: '/clients/client_async', priority: 0.9, changeFrequency: 'weekly' },
  { path: '/clients/websocket', priority: 0.9, changeFrequency: 'weekly' },
  { path: '/models/publickey', priority: 0.85, changeFrequency: 'monthly' },
  { path: '/models/keypair', priority: 0.85, changeFrequency: 'monthly' },
  { path: '/models/signature', priority: 0.8, changeFrequency: 'monthly' },
  { path: '/models/transaction/transaction', priority: 0.9, changeFrequency: 'monthly' },
  { path: '/models/transaction/instructions', priority: 0.85, changeFrequency: 'monthly' },
  { path: '/models/versioned-transactions', priority: 0.9, changeFrequency: 'weekly' },
  { path: '/tokens', priority: 0.9, changeFrequency: 'weekly' },
  { path: '/programs', priority: 0.9, changeFrequency: 'weekly' },
  { path: '/solana-pay', priority: 0.85, changeFrequency: 'monthly' },
  { path: '/solana-pay/functions/encode_url', priority: 0.7, changeFrequency: 'monthly' },
  { path: '/solana-pay/functions/parse_url', priority: 0.7, changeFrequency: 'monthly' },
  { path: '/solana-pay/functions/create_qr', priority: 0.7, changeFrequency: 'monthly' },
  { path: '/solana-pay/functions/create_transfer', priority: 0.75, changeFrequency: 'monthly' },
  { path: '/solana-pay/functions/fetch_transaction', priority: 0.75, changeFrequency: 'monthly' },
  { path: '/solana-pay/functions/find_reference', priority: 0.7, changeFrequency: 'monthly' },
  { path: '/solana-pay/functions/validate_transfer', priority: 0.75, changeFrequency: 'monthly' },
  { path: '/utility/functions', priority: 0.75, changeFrequency: 'monthly' },
  { path: '/utility/borsh', priority: 0.85, changeFrequency: 'monthly' },
  { path: '/performance', priority: 0.9, changeFrequency: 'weekly' }
]

export default function sitemap() {
  const lastModified = new Date()
  return ROUTES.map(({ path, priority, changeFrequency }) => ({
    url: `${BASE_URL}${path}`,
    lastModified,
    changeFrequency,
    priority
  }))
}
