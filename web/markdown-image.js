import { Node } from '@tiptap/core';
import StarterKit from '@tiptap/starter-kit';

export const PaperStarterKit = StarterKit.extend({
  addExtensions() {
    return this.parent().map(extension => {
      if (extension.name === 'paragraph') {
        return extension.extend({
          parseMarkdown(token, helpers) {
            if (token.tokens?.length === 1 && token.tokens[0].type === 'image') {
              return helpers.createNode('paragraph', undefined, helpers.parseInline(token.tokens));
            }
            return this.parent(token, helpers);
          },
        });
      }
      if (extension.name === 'bulletList' || extension.name === 'orderedList') {
        return extension.extend({
          addAttributes() {
            return { ...this.parent?.(), markdownLoose: { default: false, rendered: false } };
          },
          parseMarkdown(token, helpers) {
            const result = this.parent(token, helpers);
            if (!token.loose || !result || Array.isArray(result)) return result;
            return { ...result, attrs: { ...result.attrs, markdownLoose: true } };
          },
          renderMarkdown(node, helpers) {
            return node.content ? helpers.renderChildren(node.content, node.attrs?.markdownLoose ? '\n\n' : '\n') : '';
          },
        });
      }
      return extension;
    });
  },
});

export function assertMarkdownRoundTrip(markdown, original, serialized) {
  if (markdown.instance.parse(original) !== markdown.instance.parse(serialized)) {
    throw new Error('This draft contains Markdown not supported by visual editing. Use Markdown source to preserve it.');
  }
}

export function inspectMarkdownImages(text, tokens) {
  const images = [];
  function visit(value, formatted = false) {
    if (!value || typeof value !== 'object') return;
    if (Array.isArray(value)) {
      value.forEach(item => visit(item, formatted));
      return;
    }
    if (value.type === 'image') {
      if (formatted || !value.raw.endsWith(')')) {
        throw new Error('Linked, formatted or reference-style images are not supported by visual editing. Use Markdown source to preserve them.');
      }
      images.push(value.raw);
      return;
    }
    const nested = formatted || ['link', 'strong', 'em', 'del'].includes(value.type);
    for (const child of Object.values(value)) visit(child, nested);
  }
  visit(tokens);
  if ((text.match(/!\[/g) || []).length !== images.length) {
    throw new Error('This draft contains image markup not supported by visual editing. Use Markdown source to preserve it.');
  }
  return images;
}

export const MarkdownImage = Node.create({
  name: 'markdownImage',
  group: 'inline',
  inline: true,
  atom: true,
  addAttributes() {
    return { raw: { default: '' }, alt: { default: '' } };
  },
  renderHTML({ node }) {
    return ['span', { class: 'editor-image', contenteditable: 'false' },
      `[Image: ${node.attrs.alt || 'untitled'}]`];
  },
  markdownTokenName: 'image',
  parseMarkdown(token, helpers) {
    if (!token.raw.endsWith(')')) {
      throw new Error('Reference-style images are not supported by visual editing. Use Markdown source to preserve them.');
    }
    return helpers.createNode('markdownImage', { raw: token.raw, alt: token.text });
  },
  renderMarkdown(node) {
    return node.attrs.raw;
  },
});
