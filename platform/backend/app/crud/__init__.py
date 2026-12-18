"""crud 包：按域组织的数据访问与业务规则模块。

迁移策略：
- 原平铺 crud.py 已移至 legacy.py，所有旧函数从这里 re-export 保持兼容；
- 各域逻辑逐步迁移为子模块（如 users / executions），router 逐步改用域模块；
- 新代码一律写域模块，不往 legacy.py 加内容。
"""
from .datasets import (  # noqa: F401  数据集域（数据驱动测试）
    get_dataset,
    get_row,
    list_bound_datasets,
    list_datasets,
    list_rows,
)
from .field_dictionaries import (  # noqa: F401  字段字典域（项目级字段名 → 中文含义的读写）
    batch_upsert_field_dictionaries,
    create_field_dictionary,
    delete_field_dictionary,
    get_field_dict_map,
    get_field_dict_value_maps,
    get_field_dictionary,
    get_field_dictionary_by_key,
    list_field_dictionaries,
    update_field_dictionary,
)
from .files_center import (  # noqa: F401  文件中心域（文件记录与分类的读写）
    create_file_category,
    delete_file,
    delete_file_category,
    delete_files,
    get_file,
    get_file_by_sha256,
    get_file_category,
    list_file_categories,
    list_files,
    query_files_for_batch,
    register_another_copy,
    store_upload,
    update_file,
    update_file_category,
)
from .apis import (  # noqa: F401  接口定义域（写入：新增、更新、批量移动、分组；批量新增整批一次提交）
    add_api,
    batch_move_apis,
    create_api,
    create_api_group,
    create_apis,
    update_api,
    update_api_group,
)
from .plans import (  # noqa: F401  方案域（执行方案）
    get_plan,
    list_plans,
)
from .legacy import *  # noqa: F401,F403  兼容期：旧引用 from app import crud; crud.xxx 继续可用
from .legacy import (  # noqa: F401  显式 re-export
    fill_audit_names_batch as fill_audit_names_batch,
    log_operation as log_operation,
)
from .versions import (  # noqa: F401  项目版本域（快照/diff/回滚，自 legacy 整族迁出）
    build_project_snapshot,
    create_project_version,
    delete_project_version,
    diff_project_versions,
    fill_version_audit_names,
    get_project_version,
    list_project_versions,
    rollback_project_version,
)
