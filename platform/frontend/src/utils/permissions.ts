import { useAppStore } from '@/stores'

type Owned = { owner_id?: number | null; created_by?: number | null } | null | undefined

/**
 * 管理员，或这个项目的创建人——和后端 auth.can_manage_project 同一个口径。
 * 删除项目 / 环境、管理项目的 API 密钥、清理项目的执行记录只限这两种人；后端会拦（403），
 * 界面按同一个规则决定给不给入口。归属（owner_id）为空时看创建人：迁移之后、重启之前旧代码
 * 建的项目就是这样的。项目不存在（环境没有归属项目）时只有管理员
 */
export function canManageProject(project: Owned): boolean {
  const user = useAppStore().user
  if (!user) return false
  if (user.role === 'admin') return true
  if (!project) return false
  return (project.owner_id ?? project.created_by) === user.id
}
