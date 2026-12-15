// Shared Markdown -> Matrix HTML rendering (used by server.ts and hooks/subagent.ts).

export function escapeHtml(s: string): string {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;')
}

/**
 * Render Markdown (as written by Claude) to Matrix-compatible HTML via Bun's built-in renderer.
 * Raw HTML in the source is escaped, not passed through, so text like `List<String>` survives.
 * Single newlines inside paragraphs become <br>, matching chat expectations.
 * Returns undefined when the text has no formatting, so plain messages stay plain.
 */
export function markdownToHtml(text: string): string | undefined {
  let html: string
  try {
    html = Bun.markdown.html(text, { noHtmlBlocks: true, noHtmlSpans: true, autolinks: true }).trim()
  } catch (err) {
    console.error('Markdown render failed, sending plain text:', err)
    return undefined
  }
  html = html.replace(/<p>([\s\S]*?)<\/p>/g, (_, inner: string) => `<p>${inner.replace(/\n/g, '<br>\n')}</p>`)
  if (!html || html === `<p>${escapeHtml(text.trim())}</p>`) return undefined
  return html
}
