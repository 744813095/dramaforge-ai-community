import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'

const comicStudioUrl = new URL('../src/views/ComicStudio.vue', import.meta.url)
const comicRunInspectorUrl = new URL('../src/components/comic/ComicRunInspector.vue', import.meta.url)
const indexHtmlUrl = new URL('../index.html', import.meta.url)

test('ComicStudio imports watch before using it in setup', async () => {
  const source = await readFile(comicStudioUrl, 'utf8')
  const vueImport = source.match(/import\s*\{([^}]+)\}\s*from\s*['"]vue['"]/)

  assert.ok(vueImport, 'expected ComicStudio to import Vue composition APIs')
  assert.match(source, /\bwatch\s*\(/, 'expected this regression test to cover a watch call')

  const importedApis = vueImport[1]
    .split(',')
    .map((name) => name.trim())

  assert.ok(importedApis.includes('watch'), 'watch must be imported from vue')
})

test('frontend declares a favicon instead of requesting /favicon.ico implicitly', async () => {
  const source = await readFile(indexHtmlUrl, 'utf8')

  assert.match(source, /<link\s+rel=['"]icon['"][^>]*>/i)
})

test('ComicStudio mounts the five-stage production console', async () => {
  const source = await readFile(comicStudioUrl, 'utf8')

  assert.match(source, /<ComicProductionConsole/)
  assert.match(source, /useComicProduction/)
})

test('comic run inspector displays the active video provider and model', async () => {
  const source = await readFile(comicRunInspectorUrl, 'utf8')

  assert.match(source, /run\.output_summary\?\.video_provider/)
  assert.match(source, /run\.output_summary\?\.video_model/)
  assert.match(source, /视频服务/)
  assert.match(source, /视频模型/)
})
