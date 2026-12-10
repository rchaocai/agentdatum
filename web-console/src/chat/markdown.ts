import MarkdownIt from "markdown-it";

// Bundled, html:false — the renderer never interprets HTML in a model
// answer; bold, lists and code spans are all it owes the transcript.
// linkify is on: URLs in answers become links, forced to open in a new
// context without leaking the opener.
const md = new MarkdownIt({ html: false, linkify: true, typographer: false });

const defaultLinkOpen =
  md.renderer.rules.link_open ??
  ((tokens, idx, options, _env, self) => self.renderToken(tokens, idx, options));

md.renderer.rules.link_open = (tokens, idx, options, env, self) => {
  tokens[idx].attrSet("target", "_blank");
  tokens[idx].attrSet("rel", "noopener noreferrer");
  return defaultLinkOpen(tokens, idx, options, env, self);
};

export function renderMarkdown(text: string): string {
  return md.render(text);
}
