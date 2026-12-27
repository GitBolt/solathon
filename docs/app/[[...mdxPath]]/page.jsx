import { generateStaticParamsFor, importPage } from 'nextra/pages'
import { useMDXComponents as getMDXComponents } from '../../mdx-components'

export const generateStaticParams = generateStaticParamsFor('mdxPath')

export async function generateMetadata({ params }) {
  const { mdxPath } = await params
  const { metadata } = await importPage(mdxPath)
  const slug = Array.isArray(mdxPath) && mdxPath.length > 0 ? `/${mdxPath.join('/')}` : '/'
  const canonical = `https://solathon.vercel.app${slug}`

  return {
    ...metadata,
    alternates: {
      canonical,
      types: {
        'text/markdown': `https://solathon.vercel.app${slug === '/' ? '/index' : slug}.md`
      }
    },
    openGraph: {
      title: metadata.title ? `${metadata.title} | Solathon Docs` : 'Solathon Docs',
      description: metadata.description,
      url: canonical,
      images: ['/og.png'],
      siteName: 'Solathon',
      type: 'article'
    },
    twitter: {
      card: 'summary_large_image',
      title: metadata.title ? `${metadata.title} | Solathon Docs` : 'Solathon Docs',
      description: metadata.description,
      images: ['/og.png']
    }
  }
}

const Wrapper = getMDXComponents().wrapper

export default async function Page(props) {
  const params = await props.params
  const { default: MDXContent, toc, metadata, sourceCode } = await importPage(
    params.mdxPath
  )

  return (
    <Wrapper toc={toc} metadata={metadata} sourceCode={sourceCode}>
      <MDXContent {...props} params={params} />
    </Wrapper>
  )
}
