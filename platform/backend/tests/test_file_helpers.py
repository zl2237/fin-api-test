"""文件中心纯函数单测：覆盖路径构建、类型判定、流式读取与落盘、预览类型判断等无 DB 依赖逻辑。

不覆盖完整 CRUD 流程（需 MySQL 环境），仅测试可独立验证的辅助函数。
"""
import hashlib
import io
from pathlib import Path

import pytest

from app.services.file_helpers import (
    CONTENT_TYPES,
    IMAGE_TYPES,
    PDF_TYPE,
    REFUSED_EXTENSIONS,
    FileTooLarge,
    UnsupportedFileType,
    build_storage_path,
    content_type_for,
    digest_and_size,
    is_previewable,
    resolve_physical_path,
    store_physical_file,
)

MB = 1024 * 1024


class ChunkedOnly:
    """只肯一块一块地给的「文件」：想一次性全读（read() / read(-1)）、或者一块要得太多都报错。
    用来钉住「边读边算、边读边写」——每次读的都不超过 max_chunk（默认 4MB）"""

    def __init__(self, content: bytes, max_chunk: int = 4 * MB):
        self._stream = io.BytesIO(content)
        self.max_chunk = max_chunk
        self.read_sizes: list[int] = []

    def read(self, size: int = -1) -> bytes:
        assert 0 < size <= self.max_chunk, f"想一次性读完（size={size}）"
        self.read_sizes.append(size)
        return self._stream.read(size)


class TestBuildStoragePath:
    def test_normal_sha256(self):
        sha = "a3f5b2c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e0f1a2"
        path = build_storage_path(sha)
        assert path == f"files/a3/{sha}"

    def test_short_sha256(self):
        sha = "ab1234"
        path = build_storage_path(sha)
        assert path == "files/ab/ab1234"


class TestResolvePhysicalPath:
    def test_resolve_normal_path(self):
        storage = "files/a3/a3f5b2..."
        physical = resolve_physical_path(storage)
        # 验证路径以 UPLOAD_ROOT/a3/... 结尾
        assert physical.name == "a3f5b2..."
        assert physical.parent.name == "a3"

    def test_resolve_already_relative(self):
        storage = "a3/a3f5b2..."
        physical = resolve_physical_path(storage)
        assert physical.name == "a3f5b2..."
        assert physical.parent.name == "a3"


class TestContentTypeFor:
    """类型按扩展名定（审计 SEC-10）：此前记的是客户端声明的 Content-Type，没有任何限制"""

    @pytest.mark.parametrize("name, expected", [
        ("a.png", "image/png"), ("A.PNG", "image/png"), ("photo.jpeg", "image/jpeg"),
        ("report.pdf", "application/pdf"),
        ("data.csv", "text/csv"), ("报文.xml", "application/xml"), ("trace.har", "application/json"),
        ("config.YML", "application/yaml"),
        ("明细.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        ("说明.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        ("pack.tar.gz", "application/gzip"), ("a.zip", "application/zip"),
        ("readme.txt", "text/plain"), ("run.log", "text/plain"),
        ("调用说明.md", "text/markdown"),
    ])
    def test_known_extensions_get_their_standard_type(self, name, expected):
        assert content_type_for(name) == expected

    @pytest.mark.parametrize("name", ["payload", ".hidden", "noext.bin", "报关单.ofd", "weird.xyz", "a.png."])
    def test_everything_else_is_a_byte_stream(self, name):
        """名单之外的和没有扩展名的：按二进制流存（只下载、不预览）"""
        assert content_type_for(name) == "application/octet-stream"

    @pytest.mark.parametrize("name", [
        "page.html", "page.HTM", "logo.svg", "LOGO.SVG", "logo.svgz", "x.xhtml", "a.shtml", "mail.mht", "mail.mhtml",
    ])
    def test_web_pages_and_svgs_are_refused(self, name):
        """能在浏览器里当页面执行、带脚本的（HTML 一类、SVG）：不收"""
        with pytest.raises(UnsupportedFileType) as caught:
            content_type_for(name)

        assert caught.value.extension == Path(name).suffix.lower()

    @pytest.mark.parametrize("name, declared, expected", [
        ("clip.mp4", "video/mp4", "video/mp4"),
        ("报关单.ofd", "application/x-ofd", "application/x-ofd"),
        ("payload", "Application/X-Payload", "application/x-payload"),
        ("a.bin", "not a mime", "application/octet-stream"),          # 声明得不像 MIME 类型
        ("a.bin", "image/png", "application/octet-stream"),           # 能预览的那几种只认名单
        ("a.bin", "image/svg+xml", "application/octet-stream"),
        ("a.bin", "text/html", "application/octet-stream"),         # 能带脚本的文档不认声明
    ])
    def test_unknown_extensions_keep_a_sensible_declared_type(self, name, declared, expected):
        """名单之外的多是平台不认识的业务格式，执行时原样发给被测系统：沿用声明的类型"""
        assert content_type_for(name, declared) == expected

    def test_the_declared_type_cannot_get_a_refused_file_in(self):
        with pytest.raises(UnsupportedFileType):
            content_type_for("page.html", "text/plain")

    def test_nothing_that_can_carry_script_is_a_previewable_type(self):
        assert not REFUSED_EXTENSIONS & CONTENT_TYPES.keys()
        assert "image/svg+xml" not in IMAGE_TYPES
        assert "image/svg+xml" not in CONTENT_TYPES.values()

    def test_the_images_in_the_table_are_exactly_the_previewable_ones(self):
        assert {kind for kind in CONTENT_TYPES.values() if kind.startswith("image/")} == IMAGE_TYPES

    def test_only_the_last_extension_counts(self):
        """「a.png.html」是网页，「a.html.png」是图片"""
        assert content_type_for("a.html.png") == "image/png"
        with pytest.raises(UnsupportedFileType):
            content_type_for("a.png.html")


class TestIsPreviewable:
    def test_image_types_previewable(self):
        for ct in IMAGE_TYPES:
            assert is_previewable(ct) is True, f"{ct} 应支持预览"

    def test_pdf_previewable(self):
        assert is_previewable(PDF_TYPE) is True

    def test_svg_is_not_previewable(self):
        """SVG 是 XML 文档，内嵌的脚本能在同源页面里执行（审计 SEC-10）：只下载、不预览"""
        assert is_previewable("image/svg+xml") is False

    def test_other_types_not_previewable(self):
        assert is_previewable("application/zip") is False
        assert is_previewable("application/octet-stream") is False
        assert is_previewable("text/plain") is False
        assert is_previewable("video/mp4") is False

    def test_empty_type_not_previewable(self):
        assert is_previewable("") is False


class TestDigestAndSize:
    def test_reads_in_chunks_and_gets_the_same_digest_as_hashlib(self):
        """6MB 的内容：一块最多 4MB，至少分两次读；摘要和一次读完的一样"""
        content = bytes(range(256)) * (24 * 1024)
        source = ChunkedOnly(content)

        digest, size = digest_and_size(source)

        assert digest == hashlib.sha256(content).hexdigest()
        assert size == len(content)
        assert len(source.read_sizes) >= 2

    def test_an_empty_source_is_empty(self):
        assert digest_and_size(ChunkedOnly(b"")) == (hashlib.sha256(b"").hexdigest(), 0)

    def test_stops_as_soon_as_the_limit_is_crossed(self):
        """超过上限就不再读：上限 1MB、内容 10MB，读完「上限 + 最多一块」就停了"""
        source = ChunkedOnly(b"x" * (10 * MB))

        with pytest.raises(FileTooLarge):
            digest_and_size(source, max_bytes=MB)

        assert sum(source.read_sizes) <= MB + 4 * MB

    def test_exactly_at_the_limit_is_fine(self):
        digest, size = digest_and_size(ChunkedOnly(b"y" * MB), max_bytes=MB)
        assert (digest, size) == (hashlib.sha256(b"y" * MB).hexdigest(), MB)


class TestStorePhysicalFile:
    def test_writes_the_content_in_chunks_and_leaves_no_temp_file_behind(self, tmp_path):
        content = bytes(range(256)) * (24 * 1024)
        target = tmp_path / "ab" / "abcdef"
        source = ChunkedOnly(content)

        store_physical_file(source, target)

        assert target.read_bytes() == content
        assert len(source.read_sizes) >= 2
        assert [path.name for path in target.parent.iterdir()] == ["abcdef"]

    def test_a_file_that_is_already_there_is_not_rewritten(self, tmp_path):
        """别的项目传过同一份内容：物理文件按内容共用，已经在就不动它"""
        target = tmp_path / "ab" / "abcdef"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"original")

        store_physical_file(ChunkedOnly(b"same content"), target)

        assert target.read_bytes() == b"original"

    def test_a_write_that_fails_halfway_leaves_nothing_behind(self, tmp_path, monkeypatch):
        """写一半失败（磁盘满）：不能留下半截文件——之后同一份内容再传上来，
        看到文件已经在就不重写了，记录指向的就成了坏文件"""
        import shutil

        target = tmp_path / "ab" / "abcdef"

        def write_half_then_die(source, out, length=None):
            out.write(b"half")
            raise OSError("disk full")

        monkeypatch.setattr(shutil, "copyfileobj", write_half_then_die)

        with pytest.raises(OSError):
            store_physical_file(ChunkedOnly(b"some content"), target)

        assert not target.exists()
        assert list(tmp_path.rglob("*")) == [tmp_path / "ab"]
