/**
 * 复用 /core/jobs/{job_id} 轮询 PT 自动化后台异步任务，避免 60 秒反代超时并实时展示进度。
 */
export async function pollPtJob(api, pluginId, jobId, onProgress) {
  const endpoint = `plugin/${pluginId}/core/jobs/${encodeURIComponent(jobId)}`
  const deadline = Date.now() + 30 * 60 * 1000
  while (Date.now() < deadline) {
    const job = await api.get(endpoint, { feedback: 'silent' })
    if (onProgress && job?.progress) {
      onProgress(job.progress, job.status)
    }
    if (job?.status === 'done') {
      return job
    }
    if (job?.status === 'interrupted') {
      throw new Error(job.error || '后台任务因插件重启已中断，请点击重试')
    }
    if (job?.status === 'failed' || job?.status === 'cancelled') {
      throw new Error(job.error || `后台任务异常结束 (${job.status})`)
    }
    await new Promise(resolve => setTimeout(resolve, 1500))
  }
  throw new Error('后台任务轮询超时，请点击刷新查看最新状态')
}
