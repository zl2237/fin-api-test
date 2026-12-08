import { ref } from 'vue'

/** 列表页「页面级加载失败」的错误状态：列表与分组树各记各的。
 *
 *  为什么分开记：两者并发加载，又各自重载（改筛选、导入后只重载列表；分组管理后只重载分组）。
 *  共用一个字符串时，「列表重载成功」会把「分组加载失败」冲掉——左侧分组树还空着，
 *  页面却不再有任何提示。
 *
 *  展示上也分开用（见用例管理 / 接口管理）：
 *  - listError：没有列表可展示，整块替换成错误块 + 重试；
 *  - groupsError：列表照常可用，只在列表上方给出提示 + 重试。 */
export function useLoadErrors() {
  const listError = ref('')
  const groupsError = ref('')

  /** 列表开始重载：清掉自己的旧错误，结果落定后再记 */
  function resetList() {
    listError.value = ''
  }

  /** 列表加载失败 */
  function failList(reason?: string) {
    listError.value = reason || '加载失败'
  }

  /** 分组加载失败：带上「分组」二字——列表有数据时，用户需要知道坏的是哪一块 */
  function failGroups(reason?: string) {
    groupsError.value = `分组加载失败：${reason || '请稍后重试'}`
  }

  /** 分组加载成功 */
  function clearGroups() {
    groupsError.value = ''
  }

  return { listError, groupsError, resetList, failList, failGroups, clearGroups }
}
