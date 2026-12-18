/**
 * 执行轮询深模块：单点管理「执行是异步资源，轮询到终态并反馈 UI」的全部机制——
 * 定时器注册表、卸载清理、间隔/上限策略、favicon 三态、结果提示。
 *
 * 此前 5 份实现（CaseList runCase/pollOne、CaseDesigner onRun、ReportDetail
 * schedulePollIfRunning、Execution startAutoRefresh）各自维护定时器数组与
 * 魔法数（2s/3s、150/300），节奏与超时策略漂移且无法单点治理。
 *
 * 接口（窄）：
 * - runWithFeedback：单用例完整体验（执行→进度消息→轮询→三态 favicon→结果提示）
 * - pollUntilDone：纯轮询到终态（批量/数据驱动的 Promise.all 汇总用）
 * - refreshWhileRunning：进行中（排队中/执行中）自刷新循环（列表/详情页）；fetcher
 *   返回 false 或抛错即停；返回 stop() 供主动终止
 *
 * 执行记录的进行中状态有两种：queued（已受理、等待执行线程）与 running（执行中）。
 * 对轮询而言二者等价——都还没出结果；本模块一律用 isExecutionActive 判定，不写死 running。
 */
import { onUnmounted } from 'vue'
import { ElMessage } from 'element-plus'
import { caseApi, execApi, planApi, type ExecutionRecord, type ExecutionSummary } from '@/api'
import { useFaviconStatus } from '@/composables/useFaviconStatus'
import { isExecutionActive } from '@/utils/format'

export interface ExecRecordLike {
  id: number
  status: string
  summary?: ExecutionSummary
}

export interface PollOptions {
  /** 轮询间隔（ms），缺省 2000 */
  interval?: number
  /** 最大轮询次数，缺省 300（2s 间隔约 10 分钟） */
  maxPolls?: number
  /** 自刷新连续失败几次后停（refreshWhileRunning），缺省 5 */
  maxFailures?: number
}

export function useExecutionRunner() {
  const favicon = useFaviconStatus()
  const timers: ReturnType<typeof setTimeout>[] = []
  const track = (t: ReturnType<typeof setTimeout>) => {
    timers.push(t)
    return t
  }
  const clearAll = () => {
    timers.forEach(clearTimeout)
    timers.length = 0
  }
  // 组件卸载统一清理：调用方不必再各自维护 pollTimers 数组
  onUnmounted(clearAll)

  /**
   * 轮询执行记录直到终态或达上限。超限不抛错——resolve 最后一次记录
   * （status 仍为进行中：queued / running），由调用方按「超时」语义处理。
   * 排队中（queued）还没出结果，与执行中一样继续轮询：只认 running 会在
   * 排队阶段就 resolve，页面永远停在「排队中」。
   */
  function pollUntilDone(execId: number, opts: PollOptions = {}): Promise<ExecRecordLike> {
    const interval = opts.interval ?? 2000
    const maxPolls = opts.maxPolls ?? 300
    return new Promise((resolve, reject) => {
      let count = 0
      const poll = async () => {
        count++
        try {
          const cur: ExecRecordLike = await execApi.get(execId, true)
          if (isExecutionActive(cur.status) && count < maxPolls) {
            track(setTimeout(poll, interval))
          } else {
            resolve(cur)
          }
        } catch (e) {
          reject(e)
        }
      }
      track(setTimeout(poll, interval))
    })
  }

  /**
   * 单用例执行完整反馈：execute → 进度消息（不自动关）→ 轮询 → favicon 三态
   * + 结果提示。返回最终记录（超时时 status 仍为进行中：queued / running）；
   * execute 失败或轮询网络错误在关闭进度消息、复位 favicon 后原样抛出。
   * 环境严格绑定：执行环境=用例绑定环境，此处不再接收 envId。
   */
  async function runWithFeedback(
    caseId: number,
    opts: PollOptions & { runningMsg?: string } = {},
  ): Promise<ExecRecordLike> {
    const rec: ExecRecordLike = await caseApi.execute(caseId)
    favicon.running()
    const msg = ElMessage({ message: opts.runningMsg ?? '执行中...', type: 'info', duration: 0 })
    try {
      const cur = await pollUntilDone(rec.id, opts)
      msg.close()
      if (cur.status === 'success') {
        favicon.success()
        ElMessage.success(`执行通过：${cur.summary?.passed ?? 0}/${cur.summary?.total ?? 0}`)
      } else if (isExecutionActive(cur.status)) {
        favicon.reset()
        ElMessage.warning('执行超时，请到执行记录查看结果')
      } else if (cur.status === 'interrupted') {
        // 已中断＝进程重启/停机打断了执行：没有「N 项未通过」可报，直接说中断并带
        // 后端给的原因；与失败同为未通过（红叉 favicon）
        favicon.failed()
        ElMessage.warning(cur.summary?.error ? `执行已中断：${cur.summary.error}` : '执行已中断')
      } else {
        favicon.failed()
        // 登录失败/环境异常等执行级错误直接带原因，用户无需进报告页排查
        const reason = cur.summary?.error ? `（${cur.summary.error}）` : ''
        ElMessage.warning(`执行失败：${cur.summary?.failed ?? 0} 项未通过${reason}`)
      }
      return cur
    } catch (e) {
      msg.close()
      favicon.reset()
      throw e
    }
  }

  /**
   * 方案一键执行完整反馈：execute → 批量轮询（execApi.list 按 plan_id 一页取回，
   * 不逐条轮询防成员多时定时器泛滥）→ 聚合提示 n/m 通过。
   * 本次运行按「基线 id」圈定：id ≥ execute 返回的最小 id——旧轮次 id 更小被排除，
   * 执行中陆续创建的成员行（id 恒大于基线）自动纳入。
   * 返回本次全部记录终态（超时含 running）；execute 失败（预检 400）原样抛出。
   * opts.file 非空 = 现场 Excel 执行（sheet 按节点名匹配成员，每套数据一条记录）。
   */
  async function runPlanWithFeedback(
    planId: number,
    name: string,
    opts: PollOptions & { file?: File } = {},
  ): Promise<ExecRecordLike[]> {
    const started: ExecutionRecord[] = opts.file
      ? await planApi.executeExcel(planId, opts.file)
      : await planApi.execute(planId)
    favicon.running()
    const msg = ElMessage({ message: `方案「${name}」执行中...`, type: 'info', duration: 0 })
    const baseline = Math.min(...started.map((r) => r.id))
    const interval = opts.interval ?? 2000
    const maxPolls = opts.maxPolls ?? 300
    try {
      let polls = 0
      for (;;) {
        // eslint-disable-next-line no-await-in-loop -- 轮询本身就是顺序重试
        await new Promise<void>((r) => track(setTimeout(r, interval)))
        polls++
        const page = await execApi.list({ plan_id: planId, limit: 500, sort_by: 'id', order: 'desc' })
        const cur = page.items.filter((r) => r.id >= baseline)
        // 未结束 = 排队中 + 执行中：排队中的成员同样要等，不能提前收尾
        const active = cur.filter((r) => isExecutionActive(r.status)).length
        if (active === 0 || polls >= maxPolls) {
          msg.close()
          const passed = cur.filter((r) => r.status === 'success').length
          if (active > 0) {
            favicon.reset()
            ElMessage.warning('执行超时，请到执行记录查看结果')
          } else if (passed === cur.length) {
            favicon.success()
            ElMessage.success(`方案「${name}」执行通过：${passed}/${cur.length}`)
          } else {
            favicon.failed()
            ElMessage.warning(`方案「${name}」执行完成：${passed}/${cur.length} 通过，${cur.length - passed} 未通过`)
          }
          return cur
        }
      }
    } catch (e) {
      msg.close()
      favicon.reset()
      throw e
    }
  }

  /**
   * 进行中（排队中/执行中）自刷新循环：每隔 interval 执行一次 fetcher；fetcher 返回
   * false 即停。返回 stop()。「还要不要继续」由调用方的 fetcher 决定（应基于 isExecutionActive）。
   *
   * fetcher 抛错不算停：服务重启的那几秒接口会 502 / 连不上，一次失败就停的话，页面会一直
   * 停在「执行中 / 排队中」，再也刷不到重启之后的「已中断」。失败的那一拍保留已有数据，
   * 下一拍再试；连续失败到 maxFailures（缺省 5 次）才停，之后靠用户手动刷新。
   */
  function refreshWhileRunning(fetcher: () => Promise<boolean>, opts: PollOptions = {}): () => void {
    let stopped = false
    let timer: ReturnType<typeof setTimeout> | null = null
    let failures = 0
    const tick = async () => {
      if (stopped) return
      let still = false
      try {
        still = await fetcher()
        failures = 0
      } catch {
        failures += 1
        still = failures < (opts.maxFailures ?? 5)
      }
      if (!stopped && still) timer = track(setTimeout(tick, opts.interval ?? 3000))
    }
    timer = track(setTimeout(tick, opts.interval ?? 3000))
    return () => {
      stopped = true
      if (timer) clearTimeout(timer)
    }
  }

  return { runWithFeedback, runPlanWithFeedback, pollUntilDone, refreshWhileRunning, clearAllPolls: clearAll }
}
