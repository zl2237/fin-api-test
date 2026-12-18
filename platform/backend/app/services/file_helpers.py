"""文件中心纯函数工具：路径构建、类型判定、流式读取与落盘、预览类型判断。

提取到独立模块便于单元测试，避免测试时触发 FastAPI 路由装饰器加载。
"""
import hashlib
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import BinaryIO

from ..core.settings import settings

logger = logging.getLogger(__name__)

# 上传根目录：默认 backend/uploads，可通过 .env 的 UPLOAD_ROOT 覆盖
UPLOAD_ROOT = settings.upload_root

# 读文件、写文件的块大小
_CHUNK = 1024 * 1024

# 类型按扩展名定（审计 SEC-10）：此前记的是客户端声明的 Content-Type，声明什么就是什么。
# 认识的扩展名 → 标准类型；其余的（含没有扩展名的）按二进制流存：只下载、不预览，
# 发给被测系统时带的也是这个类型
CONTENT_TYPES: dict[str, str] = {
    # 位图图片（不含 SVG，见下面 REFUSED_EXTENSIONS）
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
    ".webp": "image/webp", ".bmp": "image/bmp",
    ".pdf": "application/pdf",
    ".txt": "text/plain", ".log": "text/plain", ".csv": "text/csv",
    ".md": "text/markdown",
    ".json": "application/json", ".har": "application/json", ".xml": "application/xml",
    ".yaml": "application/yaml", ".yml": "application/yaml",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".zip": "application/zip", ".tar": "application/x-tar",
    ".gz": "application/gzip", ".tgz": "application/gzip",
    ".7z": "application/x-7z-compressed", ".rar": "application/vnd.rar",
}

# 能在浏览器里当页面执行、带脚本的：不收。SVG 是 XML 文档，内嵌的脚本在同源页面里就能执行；
# MHTML 是存成一个文件的网页
REFUSED_EXTENSIONS = {".html", ".htm", ".xhtml", ".shtml", ".svg", ".svgz", ".mht", ".mhtml"}

OCTET_STREAM = "application/octet-stream"

# 像是个 MIME 类型的声明才采信：type/subtype，各一段
_MIME_TYPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*$")

# 预览支持的 MIME 类型：位图图片和 PDF。SVG 不在内（只下载）
IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp", "image/bmp"}
PDF_TYPE = "application/pdf"


class UnsupportedFileType(Exception):
    """这种扩展名的文件不收（网页、SVG 一类）。extension 是小写的扩展名，带点"""

    def __init__(self, extension: str):
        super().__init__(f"unsupported file type: {extension}")
        self.extension = extension


class FileTooLarge(ValueError):
    """读着读着超过了大小上限（limit 是那个上限，字节）"""

    def __init__(self, limit: int):
        super().__init__(f"文件过大（超过 {limit} 字节）")
        self.limit = limit


def get_backend_dir() -> Path:
    """获取 backend 目录绝对路径"""
    return Path(__file__).resolve().parent.parent.parent


def get_upload_dir() -> Path:
    """获取上传根目录绝对路径：{backend}/{UPLOAD_ROOT}/files"""
    upload_dir = get_backend_dir() / UPLOAD_ROOT / "files"
    upload_dir.mkdir(parents=True, exist_ok=True)
    return upload_dir


def build_storage_path(sha256: str) -> str:
    """构建相对存储路径：files/{sha256前2位}/{sha256}"""
    return f"files/{sha256[:2]}/{sha256}"


def resolve_physical_path(storage_path: str) -> Path:
    """storage_path 形如 'files/a3/a3f5...' → 返回 {UPLOAD_ROOT}/a3/a3f5..."""
    backend_dir = get_backend_dir()
    # 去掉前缀 "files/"
    rel = storage_path.removeprefix("files/")
    return backend_dir / UPLOAD_ROOT / rel


def content_type_for(name: str, declared: str = "") -> str:
    """按文件名的扩展名定类型（只看最后一个扩展名，不分大小写）。网页、SVG 一类抛 UnsupportedFileType。

    名单之外的扩展名沿用客户端声明的类型：这些多是平台不认识的业务格式（.ofd、.mp4……），
    执行时要原样发给被测系统，一律按二进制流发就改变了被测系统看到的东西。声明只在像是个
    MIME 类型、而且不是网页 / 图片 / PDF 这几类时才采信：能预览的只认名单，能带脚本的不认
    声明。没有声明、声明得不像，才按二进制流存"""
    extension = Path((name or "").strip()).suffix.lower()
    if extension in REFUSED_EXTENSIONS:
        raise UnsupportedFileType(extension)
    if extension in CONTENT_TYPES:
        return CONTENT_TYPES[extension]
    declared = (declared or "").strip().lower()
    if _MIME_TYPE_RE.fullmatch(declared) and not _is_active_or_previewable(declared):
        return declared
    return OCTET_STREAM


def _is_active_or_previewable(content_type: str) -> bool:
    """网页一类、SVG（都是能带脚本的文档），以及位图图片和 PDF（能预览的只认名单）"""
    return (content_type.startswith("image/") or content_type in _WEB_PAGE_TYPES
            or content_type == PDF_TYPE)


_WEB_PAGE_TYPES = {"text/html", "application/xhtml+xml"}


def digest_and_size(source: BinaryIO, max_bytes: int | None = None) -> tuple[str, int]:
    """边读边算 sha256、边数大小：超过 max_bytes 立刻停，不再往下读。返回（十六进制摘要, 字节数）"""
    hasher = hashlib.sha256()
    size = 0
    while True:
        chunk = source.read(_CHUNK)
        if not chunk:
            return hasher.hexdigest(), size
        size += len(chunk)
        if max_bytes is not None and size > max_bytes:
            raise FileTooLarge(max_bytes)
        hasher.update(chunk)


def store_physical_file(source: BinaryIO, physical: Path) -> None:
    """把上传的内容边读边写到磁盘：先写同目录下的临时文件，再原子替换到位。

    此前往目标路径直接写：写一半失败（磁盘满）会留下半截文件，之后同一份内容再传上来，
    看到文件已经在就不重写了，记录指向的就成了坏文件"""
    physical.parent.mkdir(parents=True, exist_ok=True)
    if physical.exists():              # 别的项目传过同一份内容：物理文件已经在，不重写
        return
    handle, temporary = tempfile.mkstemp(dir=physical.parent, prefix=".part-", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as target:
            shutil.copyfileobj(source, target, _CHUNK)
            # 先落到磁盘上再替换：记录提交之后掉电，文件不能是空的（记录指向的内容地址不会再重写）
            target.flush()
            os.fsync(target.fileno())
        # mkstemp 建的文件只有属主可读：改回和此前 write_bytes 留下的权限一样
        os.chmod(temporary, 0o644)
        try:
            os.replace(temporary, physical)
        except OSError:
            # 另一个请求刚写进了同一份内容（内容相同，路径也相同）：留着它的
            if not physical.exists():
                raise
    finally:
        Path(temporary).unlink(missing_ok=True)


def is_previewable(content_type: str) -> bool:
    """判断 MIME 类型是否支持浏览器内嵌预览（位图图片/PDF）。SVG 不预览"""
    return content_type in IMAGE_TYPES or content_type == PDF_TYPE


def remove_physical_files(storage_paths: list[str]) -> int:
    """删除物理文件（数据库提交成功后的收尾），返回实际删除的数量。

    文件不存在视为已清理；单个文件删除失败只跳过并打印，不中断其余清理——
    此时数据库记录已删，残留的孤儿文件不影响功能。"""
    removed = 0
    for storage_path in storage_paths:
        physical = resolve_physical_path(storage_path)
        try:
            if physical.exists():
                physical.unlink()
                removed += 1
        except Exception as e:  # noqa: BLE001
            logger.warning("[文件清理] 删除物理文件失败（忽略）: %s: %s", storage_path, e)
    return removed
