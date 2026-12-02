import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'

import {
  createComicReferenceCoordinator,
  formatReferenceApiError,
  referenceDraftFromGroup,
  referenceEditorFromCharacter,
  referenceUpdateFromDraft,
} from '../src/utils/comicReferenceGroup.mjs'

const comicStudioUrl = new URL('../src/views/ComicStudio.vue', import.meta.url)
const comicApiUrl = new URL('../src/api/comic.ts', import.meta.url)

test('comic API exposes a typed canonical reference-group update helper', async () => {
  const source = await readFile(comicApiUrl, 'utf8')

  assert.match(source, /export interface CharacterReferenceGroup/)
  assert.match(source, /ordered_urls:\s*string\[\]/)
  assert.match(source, /export interface CharacterReferenceGroupUpdate/)
  assert.match(source, /updateCharacterReferenceGroup/)
  assert.match(source, /characters\/\$\{characterId\}\/reference-group/)
})

test('ComicStudio has separate editable slots and principal blocking status', async () => {
  const source = await readFile(comicStudioUrl, 'utf8')

  assert.match(source, /角色参考组/)
  assert.match(source, /正面/)
  assert.match(source, /左侧面/)
  assert.match(source, /右侧面/)
  assert.match(source, /中性表情/)
  assert.match(source, /补充表情/)
  assert.match(source, /主服装/)
  assert.match(source, /referenceGroupIsPrincipal/)
  assert.match(source, /type="danger"/)
  assert.match(source, /saveReferenceGroup/)
  assert.match(source, /:disabled="referenceBusy\[character\.id\]"/)
})

test('ComicStudio loads groups on project selection and keeps the panel responsive', async () => {
  const source = await readFile(comicStudioUrl, 'utf8')

  assert.match(source, /loadReferenceGroups\(p\.id, projectRequest\)/)
  assert.match(source, /referenceCoordinator\.selectProject\(p\.id\)/)
  assert.match(source, /referenceCoordinator\.startLoad\(projectRequest\)/)
  assert.match(source, /referenceCoordinator\.isCurrentLoad\(loadRequest\)/)
  assert.match(source, /referenceCoordinator\.finishLoad\(loadRequest\)/)
  assert.match(source, /reference-group-grid/)
  assert.match(source, /@media\s*\(max-width:\s*600px\)/)
  assert.match(source, /\.reference-fields\s*\{[^}]*grid-template-columns:\s*1fr/s)
})

test('ComicStudio imports the character reference type it uses', async () => {
  const source = await readFile(comicStudioUrl, 'utf8')

  assert.match(
    source,
    /import type\s*\{[^}]*\bComicCharacterReference\b[^}]*\}\s*from '\.\.\/api\/comic'/s,
  )
})

const canonicalGroup = () => ({
  character_id: 7,
  character_name: '林夏',
  role_type: 'protagonist',
  front: '/storage/front.png',
  left_profile: '/storage/left.png',
  right_profile: '/storage/right.png',
  expressions: {
    neutral: '/storage/neutral.png',
    angry: '/storage/angry.png',
    smile: '/storage/smile.png',
  },
  outfits: {
    primary: '/storage/primary.png',
    casual: '/storage/casual.png',
    formal: '/storage/formal.png',
  },
  identity_prompt: '黑发琥珀眼',
  missing: [],
  ready: true,
  ordered_urls: [],
})

test('reference draft preserves complete maps and retains or removes the original alternate key', () => {
  const draft = referenceDraftFromGroup(canonicalGroup())

  assert.equal(draft.alternate_expression_key, 'angry')
  assert.deepEqual(draft.expressions, canonicalGroup().expressions)
  assert.deepEqual(draft.outfits, canonicalGroup().outfits)

  draft.expressions.angry = '/storage/angry-v2.png'
  let update = referenceUpdateFromDraft(draft)
  assert.deepEqual(update.expressions, {
    neutral: '/storage/neutral.png',
    angry: '/storage/angry-v2.png',
    smile: '/storage/smile.png',
  })
  assert.deepEqual(update.outfits, canonicalGroup().outfits)

  draft.expressions.angry = ''
  update = referenceUpdateFromDraft(draft)
  assert.deepEqual(update.expressions, {
    neutral: '/storage/neutral.png',
    smile: '/storage/smile.png',
  })
  assert.deepEqual(update.outfits, canonicalGroup().outfits)
})

test('canonical group maps through editor, PUT serialization, and canonical refresh losslessly', () => {
  const character = {
    id: 7,
    name: '林夏',
    role_type: 'protagonist',
    image_url: null,
    image_preview_url: '',
    reference_group: canonicalGroup(),
  }
  const editor = referenceEditorFromCharacter(character)
  editor.draft.expressions.neutral = '/storage/neutral-v2.png'
  editor.draft.outfits.primary = '/storage/primary-v2.png'

  const payload = referenceUpdateFromDraft(editor.draft)
  assert.equal(payload.expressions.smile, '/storage/smile.png')
  assert.equal(payload.outfits.formal, '/storage/formal.png')

  const refreshed = referenceEditorFromCharacter({
    ...character,
    reference_group: {
      ...canonicalGroup(),
      expressions: payload.expressions,
      outfits: payload.outfits,
    },
  })
  assert.deepEqual(refreshed.draft.expressions, payload.expressions)
  assert.deepEqual(refreshed.draft.outfits, payload.outfits)
  assert.equal(refreshed.draft.alternate_expression_key, 'angry')
})

test('project request epochs supersede same-project and different-project loads and clear invalidates', () => {
  const coordinator = createComicReferenceCoordinator()
  const first = coordinator.selectProject(7)
  const sameProjectReload = coordinator.selectProject(7)

  assert.equal(coordinator.isCurrentProject(first), false)
  assert.equal(coordinator.isCurrentProject(sameProjectReload), true)

  const differentProject = coordinator.selectProject(8)
  assert.equal(coordinator.isCurrentProject(sameProjectReload), false)
  assert.equal(coordinator.isCurrentProject(differentProject), true)

  coordinator.clearProject()
  assert.equal(coordinator.isCurrentProject(differentProject), false)
  assert.equal(coordinator.currentProjectToken(), null)
})

test('stale load successes and errors are rejected by the project coordinator', async () => {
  const coordinator = createComicReferenceCoordinator()
  const published = []
  const stale = coordinator.selectProject(7)
  const current = coordinator.selectProject(7)

  await Promise.resolve().then(() => {
    if (coordinator.isCurrentProject(stale)) published.push('stale-success')
  })
  await Promise.reject(new Error('stale-error')).catch(() => {
    if (coordinator.isCurrentProject(stale)) published.push('stale-error')
  })
  await Promise.resolve().then(() => {
    if (coordinator.isCurrentProject(current)) published.push('current-success')
  })

  assert.deepEqual(published, ['current-success'])
})

test('same-project-token stale load success cannot replace the latest load result', () => {
  const coordinator = createComicReferenceCoordinator()
  const project = coordinator.selectProject(7)
  const staleLoad = coordinator.startLoad(project)
  const currentLoad = coordinator.startLoad(project)
  const published = []

  if (coordinator.isCurrentLoad(staleLoad)) published.push('stale-success')
  if (coordinator.isCurrentLoad(currentLoad)) published.push('current-success')

  assert.deepEqual(published, ['current-success'])
})

test('same-project-token stale load error cannot clear the latest load result', () => {
  const coordinator = createComicReferenceCoordinator()
  const project = coordinator.selectProject(7)
  const staleLoad = coordinator.startLoad(project)
  const currentLoad = coordinator.startLoad(project)
  const publishedErrors = []

  if (coordinator.isCurrentLoad(staleLoad)) publishedErrors.push('stale-error')
  if (coordinator.isCurrentLoad(currentLoad)) publishedErrors.push('current-error')

  assert.deepEqual(publishedErrors, ['current-error'])
})

test('stale load finally cannot clear a newer load and project changes invalidate it', () => {
  const coordinator = createComicReferenceCoordinator()
  const project = coordinator.selectProject(7)
  const staleLoad = coordinator.startLoad(project)
  const currentLoad = coordinator.startLoad(project)
  let loading = true

  if (coordinator.finishLoad(staleLoad)) loading = false
  assert.equal(loading, true)
  assert.equal(coordinator.isCurrentLoad(currentLoad), true)

  coordinator.selectProject(8)
  assert.equal(coordinator.finishLoad(currentLoad), false)

  const nextProject = coordinator.currentProjectToken()
  const clearedLoad = coordinator.startLoad(nextProject)
  coordinator.clearProject()
  assert.equal(coordinator.isCurrentLoad(clearedLoad), false)
  assert.equal(coordinator.finishLoad(clearedLoad), false)
})

test('only the latest save in the current project can publish success or error state', () => {
  const coordinator = createComicReferenceCoordinator()
  coordinator.selectProject(7)
  const staleSave = coordinator.startSave(7, 21)
  const currentSave = coordinator.startSave(7, 21)

  assert.equal(coordinator.isCurrentSave(staleSave), false)
  assert.equal(coordinator.isCurrentSave(currentSave), true)
  assert.equal(coordinator.finishSave(staleSave), false)
  assert.equal(coordinator.finishSave(currentSave), true)

  const oldProjectSave = coordinator.startSave(7, 21)
  coordinator.selectProject(8)
  assert.equal(coordinator.isCurrentSave(oldProjectSave), false)
})

test('422 validation details are formatted with their field locations', () => {
  const error = {
    response: {
      status: 422,
      data: {
        detail: [
          { loc: ['body', 'front'], msg: 'Value error, URL 不安全' },
          { loc: ['body', 'expressions', 'angry'], msg: 'Input should be a valid string' },
        ],
      },
    },
  }

  assert.equal(
    formatReferenceApiError(error),
    'front：Value error, URL 不安全；expressions.angry：Input should be a valid string',
  )
})
