import api from '../api'
import type {
  FinalMediaReport,
  QualityDomain,
  QualityReviewItem,
  ReviewActionPayload,
  ReviewStatus,
} from '../types/quality'

export interface ReviewListQuery {
  status?: ReviewStatus | ''
  domain?: QualityDomain | ''
  limit?: number
  offset?: number
}

function reviewListParams(query: ReviewListQuery) {
  const params: Record<string, string | number> = {}
  if (query.status) params.status = query.status
  if (query.domain) params.domain = query.domain
  if (query.limit !== undefined) params.limit = query.limit
  if (query.offset !== undefined) params.offset = query.offset
  return params
}

export const listQualityReviewItems = (query: ReviewListQuery = {}) =>
  api.get('/quality/review-items', { params: reviewListParams(query) }) as Promise<QualityReviewItem[]>

export const submitQualityReviewAction = (reviewId: string, payload: ReviewActionPayload) =>
  api.post(`/quality/review-items/${encodeURIComponent(reviewId)}/actions`, payload) as Promise<QualityReviewItem>

export async function loadQualityFinalReport(jobId: string): Promise<FinalMediaReport | null> {
  const payload = await api.get(
    `/quality/jobs/${encodeURIComponent(jobId)}/final-report`,
    { validateStatus: (status) => (status >= 200 && status < 300) || status === 404 },
  ) as unknown

  if (payload && typeof payload === 'object' && 'detail' in payload && !('job_id' in payload)) {
    return null
  }
  if (!payload || typeof payload !== 'object' || !('job_id' in payload)) {
    throw new Error('成片报告响应格式无效')
  }
  return payload as FinalMediaReport
}
