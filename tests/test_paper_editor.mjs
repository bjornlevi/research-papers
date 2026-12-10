import assert from 'node:assert/strict';
import test from 'node:test';
import { getSchema } from '@tiptap/core';
import { MarkdownManager } from '@tiptap/markdown';
import { joinBackward } from '@tiptap/pm/commands';
import { Node as ProseMirrorNode } from '@tiptap/pm/model';
import { EditorState, TextSelection } from '@tiptap/pm/state';
import { assertMarkdownRoundTrip, inspectMarkdownImages, MarkdownImage, PaperStarterKit } from '../web/markdown-image.js';

function manager() {
  return new MarkdownManager({
    extensions: [PaperStarterKit, MarkdownImage],
    markedOptions: { breaks: true, gfm: true },
  });
}

test('preserves image markup when surrounding text changes', () => {
  const markdown = manager();
  const images = [
    '![Figure 1](/library/paper/pdf-page?id=doi%3A10.1%2Fpaper&page=2&sha256=abc&xref=24)',
    '![Figure [2]](https://example.test/figure.png "Figure title")',
  ];
  const document = markdown.parse(`Before ${images[0]} after\n\n${images[1]}`);
  document.content[0].content[0].text = 'Changed ';
  const result = markdown.serialize(document);
  assert.match(result, /^Changed /);
  for (const image of images) assert.ok(result.includes(image), image);
});

test('standalone and inline images keep a valid document that permits paragraph deletion', () => {
  const markdown = manager();
  const image = '![Figure](/figure.png)';
  const source = `First paragraph.\n\nSecond paragraph.\n\n${image}\n\nText with ${image} inline.`;
  const parsed = markdown.parse(source);
  const schema = getSchema([PaperStarterKit, MarkdownImage]);
  const doc = ProseMirrorNode.fromJSON(schema, parsed);
  assert.doesNotThrow(() => doc.check());
  assert.equal(parsed.content[2].type, 'paragraph');
  assert.equal(parsed.content[2].content[0].type, 'markdownImage');
  assertMarkdownRoundTrip(markdown, source, markdown.serialize(parsed));

  const end = doc.child(0).nodeSize + doc.child(1).nodeSize - 1;
  const state = EditorState.create({ doc, selection: TextSelection.create(doc, 1, end) });
  const transaction = state.tr.deleteSelection();
  assert.ok(transaction.docChanged);
  transaction.doc.check();
  const remaining = markdown.serialize(transaction.doc.toJSON());
  assert.equal((remaining.match(/!\[Figure\]\(\/figure\.png\)/g) || []).length, 2);
  assert.ok(!remaining.includes('First paragraph.'));
  assert.ok(!remaining.includes('Second paragraph.'));
});

test('backspace removes an empty paragraph in a document containing a standalone image', () => {
  const markdown = manager();
  const schema = getSchema([PaperStarterKit, MarkdownImage]);
  const doc = ProseMirrorNode.fromJSON(schema, markdown.parse(
    'First\n\n\n\nSecond\n\n![Figure](/figure.png)',
  ));
  const state = EditorState.create({
    doc, selection: TextSelection.create(doc, doc.child(0).nodeSize + 1),
  });
  let transaction;
  assert.equal(joinBackward(state, tr => { transaction = tr; }), true);
  assert.ok(transaction.docChanged);
  transaction.doc.check();
  assert.equal(transaction.doc.childCount, 3);
  assert.ok(markdown.serialize(transaction.doc.toJSON()).includes('![Figure](/figure.png)'));
});

test('reference-style images fall back rather than lose their definitions', () => {
  assert.throws(
    () => manager().parse('![Figure][source]\n\n[source]: /figure.png'),
    /Reference-style images/,
  );
});

test('rejects image contexts and unparsed markup that cannot round-trip safely', () => {
  const markdown = manager();
  for (const source of [
    '[![alt](/image)](/target)',
    '**![alt](/image)**',
    '![Figure][source]\n\n[source]: /figure.png',
    '`![not an image]`',
  ]) {
    assert.throws(() => inspectMarkdownImages(source, markdown.instance.lexer(source)), /image/i, source);
  }
  const source = '![one](/image) ![one](/image)';
  assert.deepEqual(inspectMarkdownImages(source, markdown.instance.lexer(source)), [
    '![one](/image)', '![one](/image)',
  ]);
});

test('rejects document Markdown that the visual editor would change semantically', () => {
  const markdown = manager();
  for (const [source, safe] of [
    ['Paragraph with **emphasis** and [a link](https://example.test).', true],
    ['- [x] A checked item', false],
  ]) {
    const roundTrip = markdown.serialize(markdown.parse(source));
    if (safe) assert.doesNotThrow(() => assertMarkdownRoundTrip(markdown, source, roundTrip));
    else assert.throws(() => assertMarkdownRoundTrip(markdown, source, roundTrip), /Markdown source/);
  }
});

test('preserves loose and tight lists when nearby text changes', () => {
  const markdown = manager();
  for (const source of [
    'Before.\n\n- **First** — reference one.\n\n- **Second** — reference two.\n\nAfter.',
    'Before.\n\n- First\n- Second\n\nAfter.',
    'Before.\n\n1. First\n\n2. Second\n\nAfter.',
    'Before.\n\n- Parent\n  - Child one\n\n  - Child two\n\n- Other\n\nAfter.',
    'Before.\n\n- First\n\n  Another paragraph.\n\n- Second\n\nAfter.',
  ]) {
    const parsed = markdown.parse(source);
    parsed.content[0].content[0].text = 'Changed.';
    const result = markdown.serialize(parsed);
    assertMarkdownRoundTrip(markdown, source.replace('Before.', 'Changed.'), result);
  }
});
