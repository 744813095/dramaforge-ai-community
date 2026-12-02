function cleanMap(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return {}
  return Object.fromEntries(
    Object.entries(value)
      .filter(([key, url]) => (
        typeof key === 'string'
        && key.trim()
        && typeof url === 'string'
        && url.trim()
      ))
      .map(([key, url]) => [key.trim(), url.trim()]),
  )
}

export function referenceDraftFromGroup(group) {
  const expressions = cleanMap(group?.expressions)
  const outfits = cleanMap(group?.outfits)
  const alternateExpressionKey = Object.keys(expressions)
    .filter((key) => key !== 'neutral')
    .sort()[0] || 'expression_alt'
  return {
    front: group?.front || '',
    left_profile: group?.left_profile || '',
    right_profile: group?.right_profile || '',
    expressions,
    outfits,
    alternate_expression_key: alternateExpressionKey,
    identity_prompt: group?.identity_prompt || '',
  }
}

export function referenceUpdateFromDraft(draft) {
  return {
    front: draft?.front || '',
    left_profile: draft?.left_profile || '',
    right_profile: draft?.right_profile || '',
    expressions: cleanMap(draft?.expressions),
    outfits: cleanMap(draft?.outfits),
    identity_prompt: draft?.identity_prompt || '',
  }
}

export function referenceEditorFromCharacter(character) {
  return {
    ...character,
    draft: referenceDraftFromGroup(character?.reference_group),
  }
}

export function formatReferenceApiError(error) {
  const detail = error?.response?.data?.detail
  if (Array.isArray(detail)) {
    return detail.map((item) => {
      const location = Array.isArray(item?.loc)
        ? item.loc.filter((part) => part !== 'body').join('.')
        : ''
      const message = item?.msg || String(item)
      return location ? `${location}：${message}` : message
    }).join('；')
  }
  if (typeof detail === 'string') return detail
  if (detail && typeof detail === 'object') return detail.message || JSON.stringify(detail)
  return error?.message || '保存参考组失败'
}

export function createComicReferenceCoordinator() {
  let epoch = 0
  let loadGeneration = 0
  let activeLoadGeneration = null
  let activeProject = null
  const saveGenerations = new Map()

  function selectProject(projectId) {
    epoch += 1
    activeLoadGeneration = null
    saveGenerations.clear()
    activeProject = { projectId, epoch }
    return activeProject
  }

  function isCurrentProject(token) {
    return Boolean(
      token
      && activeProject
      && token.epoch === activeProject.epoch
      && token.projectId === activeProject.projectId,
    )
  }

  function isCurrentSave(token) {
    return Boolean(
      token
      && isCurrentProject(token)
      && saveGenerations.get(token.characterId) === token.generation,
    )
  }

  function isCurrentLoad(token) {
    return Boolean(
      token
      && isCurrentProject(token)
      && token.generation === activeLoadGeneration,
    )
  }

  return {
    selectProject,
    clearProject() {
      epoch += 1
      activeLoadGeneration = null
      activeProject = null
      saveGenerations.clear()
    },
    currentProjectToken() {
      return activeProject
    },
    isCurrentProject,
    startLoad(projectToken) {
      loadGeneration += 1
      const token = {
        projectId: projectToken?.projectId,
        epoch: projectToken?.epoch,
        generation: loadGeneration,
      }
      if (isCurrentProject(projectToken)) activeLoadGeneration = token.generation
      return token
    },
    isCurrentLoad,
    finishLoad(token) {
      if (!isCurrentLoad(token)) return false
      activeLoadGeneration = null
      return true
    },
    startSave(projectId, characterId) {
      const generation = (saveGenerations.get(characterId) || 0) + 1
      saveGenerations.set(characterId, generation)
      return { projectId, characterId, generation, epoch }
    },
    isCurrentSave,
    finishSave(token) {
      if (!isCurrentSave(token)) return false
      saveGenerations.delete(token.characterId)
      return true
    },
  }
}
