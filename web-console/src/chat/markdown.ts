import MarkdownIt from "markdown-it";

// Bundled, html:false — the renderer never interprets HTML in a model
// answer; bold, lists and code spans are all it owes the transcript.
const md = new MarkdownIt({ html: false, linkify: false, typographer: false });

export function renderMarkdown(text: string): string {
  return md.render(text);
}
