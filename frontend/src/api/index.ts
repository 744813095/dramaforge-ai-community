import axios from 'axios'
import { ElMessage } from 'element-plus'

const api = axios.create({
  baseURL: '/api',
  timeout: 300000, // AI 生成可能很慢，5 分钟
})

// 请求计数器（用于全局 loading）
let pendingRequests = 0
const loadingCallbacks: Array<(loading: boolean) => void> = []

export function onLoadingChange(cb: (loading: boolean) => void) {
  loadingCallbacks.push(cb)
}

function setLoading(loading: boolean) {
  loadingCallbacks.forEach(cb => cb(loading))
}

// 请求拦截
api.interceptors.request.use((config) => {
  pendingRequests++
  setLoading(true)
  return config
})

// 响应拦截
api.interceptors.response.use(
  (response) => {
    pendingRequests--
    if (pendingRequests <= 0) {
      pendingRequests = 0
      setLoading(false)
    }
    return response.data
  },
  (error) => {
    pendingRequests--
    if (pendingRequests <= 0) {
      pendingRequests = 0
      setLoading(false)
    }

    const status = error.response?.status
    const detail = error.response?.data?.detail
    const detailMessage = typeof detail === 'object' && detail
      ? (detail.message || detail.error_message || JSON.stringify(detail))
      : detail
    let message = '请求失败'

    if (status === 404) {
      message = detailMessage || '资源不存在'
    } else if (status === 400) {
      message = detailMessage || '请求参数错误'
    } else if (status === 500) {
      message = detailMessage || '服务器内部错误'
    } else if (status === 0 || !status) {
      message = '网络连接失败，请检查后端服务是否启动'
    } else {
      message = detailMessage || `请求失败 (${status})`
    }

    ElMessage.error(message)
    console.error('API Error:', error.response?.data || error.message)
    return Promise.reject(error)
  }
)

export default api
