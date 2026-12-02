import api from '../api'

export interface ComicRecipe {
  name: string
  label: string
  description: string
  style: string
  lighting: string
  camera_default: string
  min_shots: number
  max_shots: number
  negatives: string[]
  positives: string[]
  palette: string[]
}

export interface RecipeOption {
  name: string
  label: string
  description: string
  style: string
}

export async function listComicRecipes(): Promise<RecipeOption[]> {
  return api.get('/comic/recipes')
}

export async function getComicRecipe(name: string): Promise<ComicRecipe> {
  return api.get(`/comic/recipes/${name}`)
}

export async function previewRecipePrompt(name: string, focus?: string): Promise<{ prompt_suffix: string }> {
  return api.post(`/comic/recipes/${name}/preview-prompt`, { focus_actor: focus || '' })
}
