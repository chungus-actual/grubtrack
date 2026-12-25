// node tests/test_search.mjs: the Pantry search matcher (frontend/src/lib/search.js).
import assert from 'node:assert/strict'
import { matcher, words } from '../frontend/src/lib/search.js'

const m = (q, text) => {
  const f = matcher(q)
  return f ? f(text) : true
}
const item = 'Soft & juicy mandarins Snacks SOFT & JUICY MANDARINS'
assert.equal(m('mandarin', item), true, 'singular finds the plural')
assert.equal(m('mandarins', 'Mandarin orange chicken'), true, 'plural finds the singular')
assert.equal(m('soft', item), true, 'a word from the receipt line')
assert.equal(m('juicy soft', item), true, 'words in any order')
assert.equal(m('mand', item), true, 'the start of a word')
assert.equal(m('mandrin', item), true, 'one typo in a long word')
assert.equal(m('mandarin chicken', item), false, 'every word has to be there')
assert.equal(m('ice', 'Rice noodles'), false, 'three letters only match a word start')
assert.equal(m('rice', 'Wild rice blend'), true)
assert.equal(m('berry', 'Organic blueberries'), true, 'part of a longer word, plural folded')
assert.equal(m('tomato', 'Canned tomatoes'), true)
assert.equal(m('hummus', 'Pine nut hummus'), true)
assert.equal(m('creme', 'Crème fraîche'), true, 'accents folded')
assert.equal(m('mac and cheese', 'Mac & cheese'), true, '& is and')
assert.equal(m('sofa', 'Soft pretzels'), false, 'one typo needs 5+ letters')
assert.equal(matcher('   '), null, 'blank is no filter')
assert.deepEqual(words('Berries & Cream!'), ['berry', 'and', 'cream'])
console.log('search: all good')
