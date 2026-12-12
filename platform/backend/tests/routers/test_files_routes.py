"""文件中心路由（routers/files.py）：上传 / 列表 / 详情 / 下载 / 预览 / 改名改分类 / 删除 / 批量删除 + 分类 CRUD。

真实的 app.main:app 跑在内存 SQLite 上：上传走 TestClient 的 multipart 请求，下载 / 预览读真实文件，
删除真的动磁盘。

物理文件的位置由 services/file_helpers.resolve_physical_path 按 UPLOAD_ROOT 拼出来。它在模块导入时
读配置（默认 uploads，相对 backend 目录——在仓库里），所以本文件用 autouse 夹具把它指到 pytest 的
tmp_path：任何用例都不可能往仓库里写文件。大小上限同样是导入时读死的 50MB，超限用例临时调成 1MB。
"""
import hashlib
import shutil
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError

from app import crud, models
from app.routers import files as files_router
from app.services import file_helpers
from app.crud.tree import descendant_ids
from app.services.file_helpers import build_storage_path

PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256))
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF\n"
TEXT = b"plain text body"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'

MB = 1024 * 1024


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _on_disk(content: bytes) -> Path:
    """这份内容在磁盘上的位置（与路由同一套解析）"""
    return file_helpers.resolve_physical_path(build_storage_path(_sha(content)))


def _upload(client, project_id, content=PNG, name="a.png", content_type="image/png", category_id=None):
    query = {"project_id": project_id}
    if category_id is not None:
        query["category_id"] = category_id
    return client.post("/api/files/upload", params=query,
                       files={"file": (name, content, content_type)})


def _raw_multipart(field, filename, content, content_type=None):
    """手工拼 multipart：httpx 的 files= 不肯发空文件名，而路由对空文件名有兜底（unnamed）"""
    boundary = "fin-upload-boundary"
    head = f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"'
    if filename is not None:
        head += f'; filename="{filename}"'
    if content_type:
        head += f"\r\nContent-Type: {content_type}"
    body = (head + "\r\n\r\n").encode() + content + f"\r\n--{boundary}--\r\n".encode()
    return body, {"Content-Type": f"multipart/form-data; boundary={boundary}"}


def _create_category(client, project_id, name, **extra):
    response = client.post("/api/file-categories", json={"project_id": project_id, "name": name, **extra})
    assert response.status_code == 200, response.text
    return response.json()


def _other_project(app_client, name="另一个项目"):
    with app_client.factory() as db:
        other = models.Project(name=name)
        db.add(other)
        db.commit()
        return other.id


def _file_rows(app_client):
    """test_files 全表的纯数值快照（不把 ORM 对象带出会话）"""
    with app_client.factory() as db:
        rows = db.query(models.TestFile).order_by(models.TestFile.id).all()
        return [{"id": r.id, "project_id": r.project_id, "name": r.name, "category_id": r.category_id,
                 "ref_count": r.ref_count, "storage_path": r.storage_path,
                 "created_by": r.created_by, "updated_by": r.updated_by, "created_at": r.created_at}
                for r in rows]


def _file_ids(app_client):
    return [row["id"] for row in _file_rows(app_client)]


def _category_ids(app_client):
    with app_client.factory() as db:
        return [c.id for c in db.query(models.FileCategory).order_by(models.FileCategory.id)]


def _op_logs(app_client, target_type="file"):
    """操作日志 → (action, target_id, target_name, detail, username)"""
    with app_client.factory() as db:
        return [(log.action, log.target_id, log.target_name, log.detail, log.username)
                for log in db.query(models.OperationLog)
                .filter(models.OperationLog.target_type == target_type)
                .order_by(models.OperationLog.id).all()]


def _files_on_disk(root):
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())


@pytest.fixture(autouse=True)
def storage(tmp_path, monkeypatch):
    """上传根目录 → tmp_path。autouse：没有它，任何一个上传用例都会写进仓库的 uploads/"""
    root = tmp_path / "uploads"
    monkeypatch.setattr(file_helpers, "UPLOAD_ROOT", root)
    assert file_helpers.resolve_physical_path("files/ab/abcd").is_relative_to(tmp_path)
    return root


@pytest.fixture()
def project_id(app_client):
    with app_client.factory() as db:
        project = models.Project(name="订单系统")
        db.add(project)
        db.commit()
        return project.id


@pytest.fixture()
def tester(app_client):
    """把替身登录用户（id=1 tester）写进库：审计名 created_by_name / updated_by_name 靠用户表回填"""
    with app_client.factory() as db:
        db.add(models.User(id=1, username="tester", password_hash="x", name="测试员", role="admin"))
        db.commit()
    return 1


@pytest.fixture()
def batch(app_client, project_id):
    """项目 A 四份文件 + 项目 B 一份：名称 / 类型 / 分类 / 上传人 / 时间各不相同，供条件组合用。
    创建时间写死（上传时是当前时间），列表顺序和时间条件才可断言。"""
    client = app_client.client
    other_id = _other_project(app_client)
    c1 = _create_category(client, project_id, "报告")["id"]
    c2 = _create_category(client, project_id, "照片")["id"]
    plan = [  # 文件名, 内容, 类型, 分类, 上传人, 创建时间
        ("report-1.pdf", PDF, "application/pdf", c1, 1, datetime(2026, 1, 1)),
        ("report-2.pdf", PDF + b"2", "application/pdf", c1, 2, datetime(2026, 2, 1)),
        ("photo.png", PNG, "image/png", c2, 1, datetime(2026, 3, 1)),
        ("report-3.pdf", PDF + b"3", "application/pdf", c2, 1, datetime(2026, 4, 1)),
        ("report-9.pdf", PDF + b"9", "application/pdf", None, 1, datetime(2026, 5, 1)),
    ]
    ids = []
    for name, content, content_type, category_id, _created_by, _created_at in plan:
        own_project = project_id if name != "report-9.pdf" else other_id
        response = _upload(client, own_project, content=content, name=name,
                           content_type=content_type, category_id=category_id)
        assert response.status_code == 200, response.text
        ids.append(response.json()["id"])
    with app_client.factory() as db:  # 请求都结束后再改：内存库只有一条连接，不与请求的会话交叉
        for file_id, (*_, created_by, created_at) in zip(ids, plan):
            row = db.get(models.TestFile, file_id)
            row.created_by, row.created_at = created_by, created_at
        db.commit()
    return SimpleNamespace(a=project_id, b=other_id, c1=c1, c2=c2,
                           f1=ids[0], f2=ids[1], f3=ids[2], f4=ids[3], g1=ids[4])


class TestUpload:
    def test_upload_stores_the_content_and_returns_the_record(self, app_client, project_id, storage):
        response = _upload(app_client.client, project_id, content=PNG, name="a.png")

        assert response.status_code == 200, response.text
        body = response.json()
        sha = _sha(PNG)
        assert body["project_id"] == project_id
        assert (body["name"], body["original_name"], body["content_type"]) == ("a.png", "a.png", "image/png")
        assert (body["size"], body["sha256"]) == (len(PNG), sha)
        assert body["storage_path"] == f"files/{sha[:2]}/{sha}"
        assert (body["ref_count"], body["category_id"]) == (1, None)
        assert (body["created_by"], body["updated_by"]) == (app_client.user.id, app_client.user.id)
        # 落盘位置与记录的 storage_path 一致，内容逐字节相同
        assert _files_on_disk(storage) == [f"{sha[:2]}/{sha}"]
        assert _on_disk(PNG).read_bytes() == PNG
        assert _op_logs(app_client) == [("upload", body["id"], "a.png", None, "tester")]

    def test_upload_into_a_category_fills_the_audit_names(self, app_client, project_id, tester):
        category_id = _create_category(app_client.client, project_id, "证件")["id"]

        body = _upload(app_client.client, project_id, content=PDF, name="id.pdf",
                       content_type="application/pdf", category_id=category_id).json()

        assert (body["category_id"], body["created_by"]) == (category_id, tester)
        assert (body["created_by_name"], body["updated_by_name"]) == ("测试员", "测试员")
        with app_client.factory() as db:
            stored = db.get(models.TestFile, body["id"])
            assert (stored.category_id, stored.ref_count, stored.size) == (category_id, 1, len(PDF))

    def test_uploading_the_same_content_again_reuses_the_record(self, app_client, project_id, storage):
        client = app_client.client
        first = _upload(client, project_id, content=PNG, name="a.png").json()

        second = _upload(client, project_id, content=PNG, name="again.png").json()

        sha = _sha(PNG)
        assert second["id"] == first["id"] and second["ref_count"] == 2
        assert second["updated_by"] == app_client.user.id
        assert _files_on_disk(storage) == [f"{sha[:2]}/{sha}"]  # 不重新落盘
        assert [(r["id"], r["ref_count"]) for r in _file_rows(app_client)] == [(first["id"], 2)]
        assert _op_logs(app_client) == [("upload", first["id"], "a.png", None, "tester")]  # 去重命中不记日志

    def test_the_same_content_in_another_project_gets_its_own_record(self, app_client, project_id, storage):
        other_id = _other_project(app_client)

        here = _upload(app_client.client, project_id, content=PNG).json()
        there = _upload(app_client.client, other_id, content=PNG).json()

        assert here["id"] != there["id"]
        assert (here["ref_count"], there["ref_count"]) == (1, 1)
        assert here["storage_path"] == there["storage_path"]  # 物理文件按内容全局共用
        assert _files_on_disk(storage) == [f"{_sha(PNG)[:2]}/{_sha(PNG)}"]

    def test_empty_file_is_rejected(self, app_client, project_id, storage):
        response = _upload(app_client.client, project_id, content=b"")

        assert response.status_code == 400
        assert response.json() == {"detail": "文件为空"}
        assert _file_rows(app_client) == [] and _files_on_disk(storage) == []

    def test_file_over_the_size_limit_is_rejected(self, app_client, project_id, storage, monkeypatch):
        monkeypatch.setattr(files_router, "_MAX_UPLOAD_SIZE_MB", 1)

        response = _upload(app_client.client, project_id, content=b"x" * (MB + 1), name="big.bin")

        assert response.status_code == 400
        assert response.json() == {"detail": "文件过大（超过 1MB）"}
        assert _file_rows(app_client) == [] and _files_on_disk(storage) == []

    def test_file_exactly_at_the_size_limit_is_accepted(self, app_client, project_id, monkeypatch):
        monkeypatch.setattr(files_router, "_MAX_UPLOAD_SIZE_MB", 1)

        response = _upload(app_client.client, project_id, content=b"x" * MB, name="edge.bin")

        assert response.status_code == 200, response.text
        assert response.json()["size"] == MB

    def test_the_type_comes_from_the_extension_not_from_the_client(self, app_client, project_id):
        """此前记的是客户端声明的 Content-Type，没有任何限制：声明什么就记什么（审计 SEC-10）"""
        cases = [
            ("a.png", "text/html", "image/png"),
            ("notes.bin", "image/png", "application/octet-stream"),
            ("data.csv", "application/vnd.ms-excel", "text/csv"),
            ("payload", "image/png", "application/octet-stream"),
            ("clip.mp4", "video/mp4", "video/mp4"),            # 名单之外的业务格式：沿用声明的类型
        ]
        for name, declared, expected in cases:
            body = _upload(app_client.client, project_id, content=name.encode(), name=name,
                           content_type=declared).json()
            assert (body["name"], body["content_type"]) == (name, expected)

    @pytest.mark.parametrize("name, extension", [
        ("page.html", ".html"), ("page.HTM", ".htm"), ("logo.svg", ".svg"), ("x.xhtml", ".xhtml"), ("mail.mht", ".mht")])
    def test_web_pages_and_svgs_are_refused(self, app_client, project_id, storage, name, extension):
        """能在浏览器里当页面执行、带脚本的（HTML 一类、SVG）不收：声明成别的类型也没用"""
        response = _upload(app_client.client, project_id, content=SVG, name=name, content_type="text/plain")

        assert response.status_code == 400
        assert response.json() == {"detail": f"不支持上传网页或 SVG 文件（{extension}）"}
        assert _file_rows(app_client) == [] and _files_on_disk(storage) == []

    def test_svgs_uploaded_before_this_version_are_download_only(self, app_client, project_id):
        """发版之前传进来的 SVG：不再预览（它是 XML 文档，内嵌脚本能同源执行），照样能下载"""
        with app_client.factory() as db:
            db.add(models.TestFile(project_id=project_id, name="logo.svg", original_name="logo.svg",
                                   content_type="image/svg+xml", size=len(SVG), sha256=_sha(SVG),
                                   storage_path=build_storage_path(_sha(SVG)), ref_count=1))
            db.commit()
            file_id = db.query(models.TestFile).one().id
        _on_disk(SVG).parent.mkdir(parents=True, exist_ok=True)
        _on_disk(SVG).write_bytes(SVG)

        preview = app_client.client.get(f"/api/files/{file_id}/preview")
        download = app_client.client.get(f"/api/files/{file_id}/download")

        assert (preview.status_code, preview.json()) == (415, {"detail": "不支持预览的类型：image/svg+xml"})
        assert (download.status_code, download.content) == (200, SVG)
        assert download.headers["content-disposition"].startswith("attachment")
        assert download.headers["x-content-type-options"] == "nosniff"

    @pytest.mark.parametrize("missing", ["project_id", "file"])
    def test_project_and_file_are_required(self, app_client, missing):
        query, files = {"project_id": 1}, {"file": ("a.png", PNG, "image/png")}
        query.pop(missing, None)
        files.pop(missing, None)
        response = app_client.client.post("/api/files/upload", params=query or None, files=files or None)

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"
        assert missing in response.json()["detail"]

    def test_upload_for_a_project_that_does_not_exist_is_refused(self, app_client, project_id, storage):
        """项目不存在：拒绝，磁盘上也不留东西。此前物理文件在记录之前就已落盘，这一次拒绝会留下一个
        没人引用的文件"""
        response = _upload(app_client.client, project_id + 1000, content=PNG)

        assert response.status_code == 409
        assert response.json()["code"] == "data_conflict"
        assert _file_rows(app_client) == [] and _files_on_disk(storage) == []

    def test_uploading_into_a_category_of_another_project_is_refused(self, app_client, project_id, storage):
        """分类不属于这个项目：拒绝。此前照收——文件挂在了别的项目的分类下，分类树里看不到它"""
        foreign = _create_category(app_client.client, _other_project(app_client), "别的项目的分类")

        response = _upload(app_client.client, project_id, content=PNG, category_id=foreign["id"])

        assert response.status_code == 400
        assert response.json() == {"code": "bad_request", "detail": "分类不属于这个项目"}
        assert _file_rows(app_client) == [] and _files_on_disk(storage) == []

    def test_a_failed_disk_write_leaves_no_record_and_no_half_written_file(self, app_client, project_id, storage,
                                                                          monkeypatch):
        """落盘失败：不留记录（顺序是记录写进事务 → 落盘 → 最后提交），也不留半截文件。
        此前往目标路径直接写，写一半失败（磁盘满）会留下坏文件，之后同一份内容再传上来，
        看到文件已经在就不重写了"""

        def write_half_then_die(source, target, length=None):
            target.write(b"half")
            raise OSError("disk full")

        with monkeypatch.context() as patch:
            patch.setattr(shutil, "copyfileobj", write_half_then_die)
            response = _upload(app_client.client, project_id, content=PNG)

        assert response.status_code == 500
        assert _file_rows(app_client) == [] and _files_on_disk(storage) == []

        # 同一份内容再传：成功，盘上是完整的文件
        assert _upload(app_client.client, project_id, content=PNG).status_code == 200
        assert _on_disk(PNG).read_bytes() == PNG

    def test_part_without_a_content_type_is_stored_as_octet_stream(self, app_client, project_id):
        response = app_client.client.post("/api/files/upload", params={"project_id": project_id},
                                          files={"file": ("notes.bin", b"\x00\x01")})

        assert response.status_code == 200, response.text
        assert response.json()["content_type"] == "application/octet-stream"

    def test_part_with_an_empty_file_name_is_stored_as_unnamed(self, app_client, project_id):
        body, headers = _raw_multipart("file", "", b"abc")

        response = app_client.client.post("/api/files/upload", params={"project_id": project_id},
                                          content=body, headers=headers)

        assert response.status_code == 200, response.text
        assert (response.json()["name"], response.json()["original_name"]) == ("unnamed", "unnamed")

    def test_a_plain_member_can_upload(self, app_client, project_id):
        app_client.app.dependency_overrides[app_client.get_current_user] = lambda: models.User(
            id=2, username="member", name="成员", role="member")

        response = _upload(app_client.client, project_id, content=TEXT, name="t.txt", content_type="text/plain")

        assert response.status_code == 200, response.text
        assert response.json()["created_by"] == 2

    def test_anonymous_upload_is_rejected(self, app_client, project_id):
        app_client.app.dependency_overrides.pop(app_client.get_current_user)

        response = _upload(app_client.client, project_id, content=TEXT, name="t.txt", content_type="text/plain")

        assert response.status_code == 401
        assert _file_rows(app_client) == []


class TestListAndDetail:
    def test_list_returns_only_the_project_newest_first_with_audit_names(self, app_client, project_id, tester):
        other_id = _other_project(app_client)
        with app_client.factory() as db:
            for pid, name, created_at in [
                (project_id, "old.png", datetime(2026, 1, 1)),
                (project_id, "new.png", datetime(2026, 3, 1)),
                (project_id, "middle.png", datetime(2026, 2, 1)),
                (other_id, "elsewhere.png", datetime(2026, 4, 1)),
            ]:
                content = name.encode()
                db.add(models.TestFile(project_id=pid, name=name, original_name=name,
                                       content_type="image/png", size=len(content), sha256=_sha(content),
                                       storage_path=build_storage_path(_sha(content)), created_by=1,
                                       created_at=created_at))
            db.commit()

        response = app_client.client.get("/api/files", params={"project_id": project_id})

        assert response.status_code == 200, response.text
        assert [f["name"] for f in response.json()] == ["new.png", "middle.png", "old.png"]
        assert {(f["project_id"], f["created_by"], f["created_by_name"]) for f in response.json()} == \
            {(project_id, 1, "测试员")}

    def test_list_filters_by_category_and_keyword(self, app_client, batch):
        client = app_client.client

        def names(**query):
            response = client.get("/api/files", params={"project_id": batch.a, **query})
            assert response.status_code == 200, response.text
            return [f["name"] for f in response.json()]

        # 创建时间写死：新的在前
        assert names() == ["report-3.pdf", "photo.png", "report-2.pdf", "report-1.pdf"]
        assert set(names(category_id=batch.c1)) == {"report-1.pdf", "report-2.pdf"}
        assert names(keyword="photo") == ["photo.png"]
        assert set(names(keyword="report")) == {"report-1.pdf", "report-2.pdf", "report-3.pdf"}
        assert set(names(keyword="report", category_id=batch.c2)) == {"report-3.pdf"}  # 条件之间 AND
        assert names(keyword="no-match") == []
        # 只看本项目：别的项目里的文件不出现；没有文件的项目是空列表
        foreign = client.get("/api/files", params={"project_id": batch.b}).json()
        assert [f["name"] for f in foreign] == ["report-9.pdf"]
        assert client.get("/api/files", params={"project_id": batch.a + 1000}).json() == []

    def test_uncategorised_sentinel_only_matches_files_without_a_category(self, app_client, project_id):
        client = app_client.client
        category_id = _create_category(client, project_id, "证件")["id"]
        loose = _upload(client, project_id, content=PNG, name="loose.png").json()["id"]
        _upload(client, project_id, content=PDF, name="filed.pdf", category_id=category_id)

        response = client.get("/api/files", params={"project_id": project_id, "category_id": 0})

        assert [f["id"] for f in response.json()] == [loose]

    def test_list_without_a_project_is_a_validation_error(self, app_client):
        response = app_client.client.get("/api/files")

        assert response.status_code == 422
        assert response.json() == {"code": "validation_error", "detail": "query.project_id: Field required"}

    def test_detail_returns_one_record_with_audit_names(self, app_client, project_id, tester):
        uploaded = _upload(app_client.client, project_id, content=PDF, name="id.pdf",
                           content_type="application/pdf").json()

        response = app_client.client.get(f"/api/files/{uploaded['id']}")

        assert response.status_code == 200, response.text
        assert response.json() == {**uploaded, "created_by_name": "测试员", "updated_by_name": "测试员"}

    @pytest.mark.parametrize("method, path", [
        ("GET", "/api/files/999999"),
        ("GET", "/api/files/999999/download"),
        ("GET", "/api/files/999999/preview"),
        ("PUT", "/api/files/999999"),
        ("DELETE", "/api/files/999999"),
    ])
    def test_unknown_file_is_404_on_every_endpoint(self, app_client, method, path):
        response = app_client.client.request(method, path,
                                             json={"name": "x.png"} if method == "PUT" else None)

        assert response.status_code == 404
        assert response.json() == {"detail": "文件不存在"}
        assert _op_logs(app_client) == []  # 什么都没改成：不留操作日志


class TestDownloadAndPreview:
    def test_download_streams_the_content_under_its_current_name(self, app_client, project_id):
        client = app_client.client
        file_id = _upload(client, project_id, content=PDF, name="a.pdf",
                          content_type="application/pdf").json()["id"]
        assert client.put(f"/api/files/{file_id}", json={"name": "renamed.pdf"}).status_code == 200

        response = client.get(f"/api/files/{file_id}/download")

        assert response.status_code == 200
        assert response.content == PDF
        assert response.headers["content-type"] == "application/pdf"
        assert response.headers["content-length"] == str(len(PDF))
        assert response.headers["content-disposition"].startswith('attachment; filename="renamed.pdf"')

    def test_download_encodes_a_chinese_file_name_for_every_browser(self, app_client, project_id):
        file_id = _upload(app_client.client, project_id, content=PNG, name="证件.png").json()["id"]

        response = app_client.client.get(f"/api/files/{file_id}/download")

        assert response.status_code == 200
        assert "filename*=utf-8''%E8%AF%81%E4%BB%B6.png" in response.headers["content-disposition"]
        assert response.content == PNG

    def test_download_of_a_missing_record_or_a_missing_physical_file_is_404(self, app_client, project_id):
        client = app_client.client
        file_id = _upload(client, project_id, content=PDF).json()["id"]
        _on_disk(PDF).unlink()

        missing_record = client.get("/api/files/999999/download")
        missing_on_disk = client.get(f"/api/files/{file_id}/download")

        assert missing_record.status_code == 404 and missing_record.json() == {"detail": "文件不存在"}
        assert missing_on_disk.status_code == 404 and missing_on_disk.json() == {"detail": "物理文件已丢失"}

    @pytest.mark.parametrize("name, content_type, content", [
        ("p.png", "image/png", PNG), ("p.pdf", "application/pdf", PDF)])
    def test_preview_streams_images_and_pdfs(self, app_client, project_id, name, content_type, content):
        file_id = _upload(app_client.client, project_id, content=content, name=name,
                          content_type=content_type).json()["id"]

        response = app_client.client.get(f"/api/files/{file_id}/preview")

        assert response.status_code == 200
        assert response.content == content
        assert response.headers["content-type"] == content_type
        assert "p" in response.headers["content-disposition"]

    def test_preview_of_other_types_is_415_even_when_the_file_is_missing_on_disk(self, app_client, project_id):
        client = app_client.client
        present = _upload(client, project_id, content=TEXT, name="t.txt", content_type="text/plain").json()["id"]
        gone = _upload(client, project_id, content=TEXT + b"2", name="t2.txt",
                       content_type="text/plain").json()["id"]
        _on_disk(TEXT + b"2").unlink()

        for file_id in (present, gone):
            response = client.get(f"/api/files/{file_id}/preview")
            assert response.status_code == 415  # 类型不支持就不看磁盘
            assert response.json() == {"detail": "不支持预览的类型：text/plain"}

    def test_preview_of_a_missing_physical_file_is_404(self, app_client, project_id):
        file_id = _upload(app_client.client, project_id, content=PNG).json()["id"]
        _on_disk(PNG).unlink()

        response = app_client.client.get(f"/api/files/{file_id}/preview")

        assert response.status_code == 404
        assert response.json() == {"detail": "物理文件已丢失"}


class TestUpdate:
    def test_rename_keeps_the_category_when_category_id_is_omitted(self, app_client, project_id):
        client = app_client.client
        category_id = _create_category(client, project_id, "证件")["id"]
        file_id = _upload(client, project_id, content=PNG, category_id=category_id).json()["id"]

        response = client.put(f"/api/files/{file_id}", json={"name": "passport.png"})

        assert response.status_code == 200, response.text
        assert (response.json()["name"], response.json()["category_id"]) == ("passport.png", category_id)
        assert response.json()["original_name"] == "a.png"  # 显示名可改，上传时的原名不动
        assert response.json()["updated_by"] == app_client.user.id
        assert _op_logs(app_client)[-1][:3] == ("update", file_id, "passport.png")

    def test_recategorise_and_explicit_null_clears_the_category(self, app_client, project_id):
        client = app_client.client
        first = _create_category(client, project_id, "证件")["id"]
        second = _create_category(client, project_id, "票据")["id"]
        file_id = _upload(client, project_id, content=PNG, category_id=first).json()["id"]

        moved = client.put(f"/api/files/{file_id}", json={"category_id": second})
        cleared = client.put(f"/api/files/{file_id}", json={"name": "a.png", "category_id": None})

        assert (moved.status_code, moved.json()["category_id"], moved.json()["name"]) == (200, second, "a.png")
        assert (cleared.status_code, cleared.json()["category_id"]) == (200, None)
        with app_client.factory() as db:
            assert db.get(models.TestFile, file_id).category_id is None

    def test_assigning_a_category_that_does_not_exist_is_refused(self, app_client, project_id):
        file_id = _upload(app_client.client, project_id, content=PNG).json()["id"]

        response = app_client.client.put(f"/api/files/{file_id}", json={"category_id": 999999})

        assert response.status_code == 409
        assert response.json()["code"] == "data_conflict"
        with app_client.factory() as db:
            assert db.get(models.TestFile, file_id).category_id is None

    def test_assigning_a_category_of_another_project_is_refused(self, app_client, project_id):
        """分类存在，但属于别的项目：拒绝。此前照收——文件挂到了别的项目的分类下"""
        client = app_client.client
        foreign = _create_category(client, _other_project(app_client), "别的项目的分类")["id"]
        file_id = _upload(client, project_id, content=PNG).json()["id"]

        response = client.put(f"/api/files/{file_id}", json={"category_id": foreign})

        assert response.status_code == 400
        assert response.json() == {"code": "bad_request", "detail": "分类不属于文件所在的项目"}
        with app_client.factory() as db:
            assert db.get(models.TestFile, file_id).category_id is None

    @pytest.mark.parametrize("name", ["", "   ", "x" * 256])
    def test_a_blank_or_overlong_name_is_refused(self, app_client, project_id, name):
        """空白名称、超过列宽（255）的名称：拒绝，原名不动。此前空白名称照收，超长的到 MySQL 严格模式下是 500"""
        client = app_client.client
        file_id = _upload(client, project_id, content=PNG, name="a.png").json()["id"]

        response = client.put(f"/api/files/{file_id}", json={"name": name})

        assert response.status_code == 400
        assert response.json()["detail"] == ("文件名最长 255 个字符" if name.strip() else "文件名不能是空白")
        with app_client.factory() as db:
            assert db.get(models.TestFile, file_id).name == "a.png"

    def test_update_of_an_unknown_file_is_404(self, app_client):
        response = app_client.client.put("/api/files/999999", json={"name": "x.png"})

        assert response.status_code == 404
        assert response.json() == {"detail": "文件不存在"}


class TestDelete:
    def test_delete_removes_the_record_and_the_physical_file(self, app_client, project_id, storage):
        client = app_client.client
        file_id = _upload(client, project_id, content=PNG, name="a.png").json()["id"]

        response = client.delete(f"/api/files/{file_id}")

        assert response.status_code == 200
        assert response.json() == {"message": "已删除", "physical_removed": True}
        assert _file_rows(app_client) == []
        assert _files_on_disk(storage) == []
        assert client.get(f"/api/files/{file_id}").status_code == 404
        assert _op_logs(app_client)[-1][:3] == ("delete", file_id, "a.png")

    def test_deleting_one_copy_only_lowers_the_count(self, app_client, project_id, storage):
        """同一份内容传过两次（引用计数 2）：删一次只减计数，记录和物理文件都留着；
        最后一份副本删掉时记录才消失、物理文件才清。此前第一次删除就把记录整条删了，
        物理文件成了没人管的孤儿（审计 DATA-08）"""
        client = app_client.client
        file_id = _upload(client, project_id, content=PNG, name="a.png").json()["id"]
        _upload(client, project_id, content=PNG, name="again.png")  # ref_count → 2

        first = client.delete(f"/api/files/{file_id}")

        assert first.status_code == 200
        assert first.json() == {"message": "已删除 1 份副本（还剩 1 份）", "physical_removed": False}
        assert [(r["id"], r["ref_count"]) for r in _file_rows(app_client)] == [(file_id, 1)]
        assert _files_on_disk(storage) == [f"{_sha(PNG)[:2]}/{_sha(PNG)}"]

        last = client.delete(f"/api/files/{file_id}")

        assert last.json() == {"message": "已删除", "physical_removed": True}
        assert _file_rows(app_client) == [] and _files_on_disk(storage) == []

    def test_deleting_in_one_project_keeps_the_physical_file_another_project_still_uses(
            self, app_client, project_id, storage):
        """同一份内容两个项目各有一条记录，物理文件按内容全局共用。项目 A 删掉自己那份：
        物理文件必须留给项目 B。此前 A 只看自己这一条就删盘——B 里的文件立刻变成「物理文件已丢失」
        （审计 DATA-08）"""
        client = app_client.client
        other_id = _other_project(app_client)
        mine = _upload(client, project_id, content=PNG, name="a.png").json()["id"]
        theirs = _upload(client, other_id, content=PNG, name="b.png").json()["id"]

        response = client.delete(f"/api/files/{mine}")

        assert response.status_code == 200
        assert response.json() == {"message": "已删除；别的项目还在用同一份文件，服务器上的文件保留",
                                   "physical_removed": False}
        assert _file_ids(app_client) == [theirs]
        assert client.get(f"/api/files/{theirs}/download").content == PNG
        # B 也删掉之后，再没有记录指向这份内容，物理文件这才清掉
        assert client.delete(f"/api/files/{theirs}").json()["physical_removed"] is True
        assert _file_rows(app_client) == [] and _files_on_disk(storage) == []

    def test_a_failing_physical_cleanup_does_not_fail_the_request(self, app_client, project_id, caplog):
        client = app_client.client
        file_id = _upload(client, project_id, content=PNG).json()["id"]
        physical = _on_disk(PNG)
        physical.unlink()
        physical.mkdir()  # 目录不能 unlink：模拟清理失败
        (physical / "x").write_bytes(b"x")

        response = client.delete(f"/api/files/{file_id}")

        assert response.status_code == 200
        assert _file_rows(app_client) == []
        assert "[文件清理] 删除物理文件失败（忽略）" in caplog.text


class TestBatchDelete:
    def test_a_request_without_conditions_is_rejected(self, app_client, batch):
        response = app_client.client.post("/api/files/batch-delete", json={"project_id": batch.a})

        assert response.status_code == 400
        assert response.json() == {"detail": "至少需要一个过滤条件（ID/时间/名称/类型/上传人/分类）"}
        assert len(_file_rows(app_client)) == 5

    def test_dry_run_is_the_default_and_only_previews(self, app_client, project_id, storage):
        client = app_client.client
        ids = [_upload(client, project_id, content=PNG + bytes([i]), name=f"p{i}.png").json()["id"]
               for i in range(12)]

        response = client.post("/api/files/batch-delete",
                               json={"project_id": project_id, "content_type_prefix": "image/"})

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["dry_run"] is True and body["count"] == 12
        assert [s["id"] for s in body["sample"]] == ids[:10]  # 样例最多 10 条
        assert {k: v for k, v in body["sample"][0].items() if k != "created_at"} == {
            "id": ids[0], "name": "p0.png", "content_type": "image/png", "ref_count": 1}
        datetime.fromisoformat(body["sample"][0]["created_at"])
        assert len(_file_rows(app_client)) == 12 and len(_files_on_disk(storage)) == 12
        assert [log[0] for log in _op_logs(app_client)] == ["upload"] * 12  # 预览不记删除日志

    def test_conditions_are_combined_with_and_and_scoped_to_the_project(self, app_client, batch, storage):
        response = app_client.client.post("/api/files/batch-delete", json={
            "project_id": batch.a, "name_contains": "report", "content_type_prefix": "application/pdf",
            "category_id": batch.c1, "created_by": 1,
            "created_after": "2026-01-01T00:00:00", "created_before": "2026-12-31T23:59:59",
            "dry_run": False,
        })

        assert response.status_code == 200, response.text
        assert response.json() == {"dry_run": False, "deleted": 1, "decremented": 0, "physical_removed": 1}
        # f2 的上传人不同、f4 的分类不同、f3 类型不同、g1 在别的项目：都不动
        assert _file_ids(app_client) == [batch.f2, batch.f3, batch.f4, batch.g1]
        assert len(_files_on_disk(storage)) == 4
        # 批量删除只记一条日志：target_id 固定 0，条件写在名称里
        log = _op_logs(app_client)[-1]
        assert log[:2] == ("delete", 0) and log[3:] == (None, "tester")
        assert log[2].startswith("批量删除 1 个文件（条件: {")

    def test_ids_of_other_projects_are_ignored(self, app_client, batch):
        response = app_client.client.post("/api/files/batch-delete", json={
            "project_id": batch.a, "ids": [batch.f1, batch.f3, batch.g1, 999999], "dry_run": False})

        assert response.status_code == 200, response.text
        assert response.json() == {"dry_run": False, "deleted": 2, "decremented": 0, "physical_removed": 2}
        assert _file_ids(app_client) == [batch.f2, batch.f4, batch.g1]
        # 别的项目的文件照常可下载
        assert app_client.client.get(f"/api/files/{batch.g1}/download").content == PDF + b"9"

    def test_category_alone_selects_the_whole_category(self, app_client, batch):
        response = app_client.client.post("/api/files/batch-delete",
                                          json={"project_id": batch.a, "category_id": batch.c2})

        assert response.status_code == 200, response.text
        assert response.json()["count"] == 2
        assert {s["id"] for s in response.json()["sample"]} == {batch.f3, batch.f4}
        assert len(_file_rows(app_client)) == 5

    def test_a_file_with_copies_only_loses_one_copy_per_run(self, app_client, project_id, storage):
        """与单删同一语义：还有副本的只减计数，记录留在列表里；没有副本的删记录、清物理文件"""
        client = app_client.client
        shared = _upload(client, project_id, content=PNG, name="shared.png").json()["id"]
        _upload(client, project_id, content=PNG, name="again.png")  # ref_count → 2
        singles = [_upload(client, project_id, content=PDF + bytes([i]), name=f"s{i}.pdf").json()["id"]
                   for i in range(2)]

        response = client.post("/api/files/batch-delete", json={
            "project_id": project_id, "ids": [shared, *singles], "dry_run": False})

        assert response.status_code == 200, response.text
        assert response.json() == {"dry_run": False, "deleted": 2, "decremented": 1, "physical_removed": 2}
        assert [(r["id"], r["ref_count"]) for r in _file_rows(app_client)] == [(shared, 1)]
        assert _files_on_disk(storage) == [f"{_sha(PNG)[:2]}/{_sha(PNG)}"]

        again = client.post("/api/files/batch-delete",
                            json={"project_id": project_id, "ids": [shared], "dry_run": False})

        assert again.json() == {"dry_run": False, "deleted": 1, "decremented": 0, "physical_removed": 1}
        assert _file_rows(app_client) == [] and _files_on_disk(storage) == []

    def test_the_whole_batch_is_one_commit(self, app_client, batch):
        """一批一次提交：中途任何一条写不进去，整批都不删——不留「记录删了一半、已删的物理文件
        没人清」的状态（此前逐条提交）"""
        with app_client.factory() as db:
            commits = []

            def mark(_conn):
                commits.append(1)

            event.listen(db.get_bind(), "commit", mark)
            try:
                result = crud.delete_files(db, [db.get(models.TestFile, batch.f1), db.get(models.TestFile, batch.f3)])
            finally:
                event.remove(db.get_bind(), "commit", mark)

        assert result == {"deleted": 2, "decremented": 0,
                          "physical_paths": [build_storage_path(_sha(PDF)), build_storage_path(_sha(PNG))]}
        assert commits == [1]
        assert sorted(_file_ids(app_client)) == [batch.f2, batch.f4, batch.g1]

    def test_when_the_database_rejects_the_delete_nothing_is_deleted(self, app_client, batch):
        """数据库拒绝了这批删除（比如被别的数据引用）：异常原样抛出，什么都没删——已经减掉的
        副本计数也一起回滚（同一个事务）"""
        assert _upload(app_client.client, batch.a, content=PDF, name="again.pdf").status_code == 200   # f1 多了一份副本

        with app_client.factory() as db:
            def reject_delete(conn, cursor, statement, parameters, context, executemany):
                if statement.lstrip().upper().startswith("DELETE FROM TEST_FILES"):
                    raise IntegrityError(statement, parameters,
                                         Exception("(1451, 'Cannot delete or update a parent row')"))

            event.listen(db.get_bind(), "before_cursor_execute", reject_delete)
            try:
                rows = [db.get(models.TestFile, file_id) for file_id in (batch.f1, batch.f2, batch.f3)]
                with pytest.raises(IntegrityError):
                    crud.delete_files(db, rows)
            finally:
                event.remove(db.get_bind(), "before_cursor_execute", reject_delete)
                db.rollback()

        rows = {row["id"]: row["ref_count"] for row in _file_rows(app_client)}
        assert rows == {batch.f1: 2, batch.f2: 1, batch.f3: 1, batch.f4: 1, batch.g1: 1}

    def test_a_physical_file_another_project_still_uses_is_left_alone(self, app_client, project_id, storage):
        """别的项目还有同一份内容的记录：物理文件不能删"""
        client = app_client.client
        other_id = _other_project(app_client)
        mine = _upload(client, project_id, content=PNG).json()["id"]
        _upload(client, other_id, content=PNG)

        response = client.post("/api/files/batch-delete",
                               json={"project_id": project_id, "ids": [mine], "dry_run": False})

        assert response.json() == {"dry_run": False, "deleted": 1, "decremented": 0, "physical_removed": 0}
        assert _files_on_disk(storage) == [f"{_sha(PNG)[:2]}/{_sha(PNG)}"]

    def test_matching_nothing_deletes_nothing(self, app_client, batch):
        response = app_client.client.post("/api/files/batch-delete", json={
            "project_id": batch.a, "name_contains": "no-such-file", "dry_run": False})

        assert response.status_code == 200
        assert response.json() == {"dry_run": False, "deleted": 0, "decremented": 0, "physical_removed": 0}
        assert len(_file_rows(app_client)) == 5

    def test_a_failing_physical_cleanup_does_not_stop_the_batch(self, app_client, batch, caplog):
        """删不掉的那一个只跳过；physical_removed 数的是真正删掉的（此前数的是「该删的」，会偏大）"""
        physical = _on_disk(PDF)
        physical.unlink()
        physical.mkdir()
        (physical / "x").write_bytes(b"x")

        response = app_client.client.post("/api/files/batch-delete", json={
            "project_id": batch.a, "ids": [batch.f1, batch.f2], "dry_run": False})

        assert response.status_code == 200, response.text
        assert response.json() == {"dry_run": False, "deleted": 2, "decremented": 0, "physical_removed": 1}
        assert _file_ids(app_client) == [batch.f3, batch.f4, batch.g1]
        assert "[文件清理] 删除物理文件失败（忽略）" in caplog.text

    @pytest.mark.parametrize("payload", [
        {},
        {"ids": [1]},
        {"project_id": 1, "created_after": "not-a-date"},
    ])
    def test_malformed_requests_are_validation_errors(self, app_client, payload):
        response = app_client.client.post("/api/files/batch-delete", json=payload)

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"


class TestCategories:
    def test_category_lifecycle(self, app_client, project_id, tester):
        client = app_client.client

        created = client.post("/api/file-categories", json={"project_id": project_id, "name": "证件"})
        assert created.status_code == 200, created.text
        body = created.json()
        assert (body["name"], body["parent_id"], body["sort_order"], body["project_id"]) == \
            ("证件", None, 0, project_id)
        assert (body["created_by"], body["created_by_name"]) == (tester, "测试员")
        assert _op_logs(app_client, target_type="file_category") == [("create", body["id"], "证件", None, "tester")]

        renamed = client.put(f"/api/file-categories/{body['id']}", json={"name": "证件照", "sort_order": 5})
        assert (renamed.status_code, renamed.json()["name"], renamed.json()["sort_order"]) == (200, "证件照", 5)
        assert _op_logs(app_client, target_type="file_category")[-1][:3] == ("update", body["id"], "证件照")

        deleted = client.delete(f"/api/file-categories/{body['id']}")
        assert deleted.status_code == 200 and deleted.json() == {"message": "已删除"}
        assert _op_logs(app_client, target_type="file_category")[-1][:3] == ("delete", body["id"], "证件照")
        assert _category_ids(app_client) == []

    def test_list_is_scoped_to_the_project_and_ordered_by_sort_order_then_id(self, app_client, project_id):
        client = app_client.client
        ids = [_create_category(client, project_id, name, sort_order=order)["id"]
               for name, order in [("丙", 0), ("甲", 5), ("乙", 5)]]
        _create_category(client, _other_project(app_client), "别的项目的分类")

        response = client.get("/api/file-categories", params={"project_id": project_id})

        assert response.status_code == 200, response.text
        assert [c["id"] for c in response.json()] == ids
        assert all(c["project_id"] == project_id for c in response.json())
        assert client.get("/api/file-categories", params={"project_id": project_id + 1000}).json() == []
        assert client.get("/api/file-categories").status_code == 422

    def test_categories_form_a_tree(self, app_client, project_id):
        client = app_client.client
        root = _create_category(client, project_id, "根")["id"]
        child = _create_category(client, project_id, "叶", parent_id=root)["id"]
        grandchild = _create_category(client, project_id, "孙", parent_id=child)["id"]

        listed = {c["id"]: c for c in client.get("/api/file-categories", params={"project_id": project_id}).json()}

        assert listed[root]["parent_id"] is None
        assert (listed[child]["parent_id"], listed[grandchild]["parent_id"]) == (root, child)

    def test_moving_a_category_to_the_top_level_keeps_its_own_children(self, app_client, project_id):
        client = app_client.client
        root = _create_category(client, project_id, "根")["id"]
        child = _create_category(client, project_id, "叶", parent_id=root)["id"]
        grandchild = _create_category(client, project_id, "孙", parent_id=child)["id"]

        response = client.put(f"/api/file-categories/{child}", json={"parent_id": None})

        assert (response.status_code, response.json()["parent_id"]) == (200, None)
        with app_client.factory() as db:
            assert db.get(models.FileCategory, grandchild).parent_id == child
            assert db.get(models.FileCategory, root).parent_id is None

    def test_deleting_a_category_takes_its_descendants_with_it(self, app_client, project_id):
        client = app_client.client
        root = _create_category(client, project_id, "根")["id"]
        child = _create_category(client, project_id, "叶", parent_id=root)["id"]
        _create_category(client, project_id, "孙", parent_id=child)
        unrelated = _create_category(client, project_id, "无关")["id"]

        response = client.delete(f"/api/file-categories/{root}")

        assert response.status_code == 200 and response.json() == {"message": "已删除"}
        assert _category_ids(app_client) == [unrelated]
        assert client.delete(f"/api/file-categories/{child}").status_code == 404

    def test_an_overlong_category_name_and_a_missing_parent_are_refused(self, app_client, project_id):
        """名称超过列宽（100）的不要——到 MySQL 严格模式下会是 500；上级不存在由外键拦（409）"""
        client = app_client.client
        category_id = _create_category(client, project_id, "证件")["id"]

        created = client.post("/api/file-categories", json={"project_id": project_id, "name": "长" * 101})
        renamed = client.put(f"/api/file-categories/{category_id}", json={"name": "长" * 101})
        orphan = client.post("/api/file-categories",
                            json={"project_id": project_id, "name": "没爹的", "parent_id": 999999})

        assert (created.status_code, created.json()["detail"]) == (400, "分类名称最长 100 个字符")
        assert (renamed.status_code, renamed.json()["detail"]) == (400, "分类名称最长 100 个字符")
        assert orphan.status_code == 409 and orphan.json()["code"] == "data_conflict"
        assert _category_ids(app_client) == [category_id]

    @pytest.mark.parametrize("blank", ["", "   "])
    def test_a_blank_category_name_is_refused(self, app_client, project_id, blank):
        client = app_client.client
        created = client.post("/api/file-categories", json={"project_id": project_id, "name": blank})
        assert (created.status_code, created.json()["detail"]) == (400, "分类名称不能是空白")
        category_id = _create_category(client, project_id, "证件")["id"]
        renamed = client.put(f"/api/file-categories/{category_id}", json={"name": blank})
        assert (renamed.status_code, renamed.json()["detail"]) == (400, "分类名称不能是空白")
        assert _category_ids(app_client) == [category_id]

    def test_a_duplicate_name_under_the_same_parent_is_refused(self, app_client, project_id):
        """同一个非空上级下重名：数据库唯一约束兜底（创建后并发创建同名的也靠它）"""
        client = app_client.client
        parent = _create_category(client, project_id, "根")["id"]
        leaf = _create_category(client, project_id, "叶", parent_id=parent)["id"]

        twin = client.post("/api/file-categories", json={"project_id": project_id, "name": "叶",
                                                         "parent_id": parent})
        elsewhere = client.post("/api/file-categories", json={"project_id": project_id, "name": "叶"})

        assert twin.status_code == 409 and twin.json()["code"] == "duplicate"
        assert elsewhere.status_code == 200  # 换一个父分类就不算重名
        assert _op_logs(app_client, target_type="file_category") == [
            ("create", parent, "根", None, "tester"),
            ("create", leaf, "叶", None, "tester"),
            ("create", elsewhere.json()["id"], "叶", None, "tester"),
        ]

    def test_a_top_level_name_can_no_longer_be_duplicated(self, app_client, project_id):
        """两个顶层分类同名：拒绝。唯一约束对空的上级不生效（NULL 互不相等），此前可以建出两个同名的顶层分类"""
        client = app_client.client
        _create_category(client, project_id, "证件")

        response = client.post("/api/file-categories", json={"project_id": project_id, "name": "证件"})

        assert response.status_code == 409
        assert response.json() == {"code": "duplicate", "detail": "分类「证件」已经存在（同一个上级下不能重名）"}
        assert len(_category_ids(app_client)) == 1
        assert [log[0] for log in _op_logs(app_client, target_type="file_category")] == ["create"]  # 没记成创建成功

    @pytest.mark.parametrize("victim, fields, taken", [
        ("leaf", {"name": "兄弟"}, "兄弟"),      # 同一个上级（根）下已经有「兄弟」
        ("leaf", {"parent_id": None}, "叶"),    # 挪到顶层：顶层已经有「叶」
        ("root", {"name": "叶"}, "叶"),         # 改成顶层级已有的同名
    ])
    def test_renaming_or_moving_into_a_taken_name_is_refused(self, app_client, project_id, victim, fields, taken):
        """改名、换上级时同样查重：结果会和同一级已有的分类重名就拒绝，分类原样不动"""
        client = app_client.client
        _create_category(client, project_id, "叶")                       # 顶层的「叶」
        root = _create_category(client, project_id, "根")["id"]
        leaf = _create_category(client, project_id, "叶", parent_id=root)["id"]
        sibling = _create_category(client, project_id, "兄弟", parent_id=root)["id"]
        before = {c["id"]: (c["name"], c["parent_id"]) for c in
                  client.get("/api/file-categories", params={"project_id": project_id}).json()}

        response = client.put(f"/api/file-categories/{leaf if victim == 'leaf' else root}", json=fields)

        assert response.status_code == 409 and response.json()["code"] == "duplicate"
        assert response.json()["detail"] == f"分类「{taken}」已经存在（同一个上级下不能重名）"
        after = {c["id"]: (c["name"], c["parent_id"]) for c in
                 client.get("/api/file-categories", params={"project_id": project_id}).json()}
        assert after == before and sibling in after

    @pytest.mark.parametrize("which, detail", [
        ("self", "不能把分类移到它自己或它的子分类下面"),
        ("child", "不能把分类移到它自己或它的子分类下面"),
        ("foreign", "父分类不属于同一个项目"),
    ])
    def test_a_parent_that_would_break_the_tree_is_refused(self, app_client, project_id, which, detail):
        """上级不能是自己或自己的子分类（树就断了），也不能是别的项目的分类。此前都照收"""
        client = app_client.client
        root = _create_category(client, project_id, "根")["id"]
        child = _create_category(client, project_id, "叶", parent_id=root)["id"]
        foreign = _create_category(client, _other_project(app_client), "别的项目的分类")["id"]
        category_id, parent_id = {"self": (child, child), "child": (root, child), "foreign": (child, foreign)}[which]

        response = client.put(f"/api/file-categories/{category_id}", json={"parent_id": parent_id})

        assert response.status_code == 400 and response.json()["detail"] == detail
        # 新建时同样：上级是别的项目的分类 → 拒绝
        created = client.post("/api/file-categories",
                              json={"project_id": project_id, "name": "新", "parent_id": foreign})
        assert (created.status_code, created.json()["detail"]) == (400, "父分类不属于同一个项目")

    def test_a_tree_with_a_cycle_left_by_the_old_api_neither_hangs_nor_breaks(self, app_client, project_id):
        """改动前的接口允许把分类设成自己的上级、让两个分类互为上级。存量里留着这种行时：
        找后代不能一层层无限往下查（请求会一直挂着，占着线程和连接）；这种分类要能挪出来、能删"""
        client = app_client.client
        with app_client.factory() as db:
            self_parent = models.FileCategory(project_id=project_id, name="自指")
            first = models.FileCategory(project_id=project_id, name="甲")
            db.add_all([self_parent, first])
            db.flush()
            second = models.FileCategory(project_id=project_id, name="乙", parent_id=first.id)
            db.add(second)
            db.flush()
            self_parent.parent_id, first.parent_id = self_parent.id, second.id       # 自指；甲 ↔ 乙
            db.commit()
            self_id, first_id, second_id = self_parent.id, first.id, second.id
            assert descendant_ids(db, models.FileCategory, self_id) == []
            assert descendant_ids(db, models.FileCategory, first_id) == [second_id]

        normal = _create_category(client, project_id, "正常")["id"]
        moved = client.put(f"/api/file-categories/{first_id}", json={"parent_id": normal})
        assert moved.status_code == 200 and moved.json()["parent_id"] == normal
        assert client.delete(f"/api/file-categories/{self_id}").status_code == 200
        assert client.delete(f"/api/file-categories/{first_id}").status_code == 200      # 连同环上的「乙」

        assert _category_ids(app_client) == [normal]

    def test_a_category_that_still_has_files_cannot_be_deleted(self, app_client, project_id, storage):
        """分类（含子分类）里还有文件：拒绝，文件记录和物理文件都原样留着。此前删分类连带删掉文件记录，
        物理文件成了孤儿，引用这些文件的入参也随之失效"""
        client = app_client.client
        parent = _create_category(client, project_id, "根")["id"]
        child = _create_category(client, project_id, "叶", parent_id=parent)["id"]
        in_child = _upload(client, project_id, content=PNG, name="a.png", category_id=child).json()["id"]
        in_parent = _upload(client, project_id, content=PDF, name="b.pdf", category_id=parent).json()["id"]
        loose = _upload(client, project_id, content=TEXT, name="t.txt", content_type="text/plain").json()["id"]

        response = client.delete(f"/api/file-categories/{parent}")

        assert response.status_code == 409
        assert response.json() == {"code": "resource_in_use",
                                   "detail": "分类「根」或它的子分类里还有 2 个文件，请先把这些文件移走或删除"}
        assert _file_ids(app_client) == [in_child, in_parent, loose] and len(_files_on_disk(storage)) == 3
        assert len(_category_ids(app_client)) == 2
        assert [log[0] for log in _op_logs(app_client, target_type="file_category")] == ["create", "create"]  # 没记成删除

        for file_id in (in_child, in_parent):            # 把文件改成未分类之后，分类就能删了（子分类一并删）
            assert client.put(f"/api/files/{file_id}", json={"category_id": None}).status_code == 200
        assert client.delete(f"/api/file-categories/{parent}").status_code == 200

        assert _category_ids(app_client) == [] and _file_ids(app_client) == [in_child, in_parent, loose]
        assert len(_files_on_disk(storage)) == 3

    @pytest.mark.parametrize("method", ["put", "delete"])
    def test_unknown_category_is_404(self, app_client, method):
        response = app_client.client.request(method.upper(), "/api/file-categories/999999",
                                             json={"name": "x"} if method == "put" else None)

        assert response.status_code == 404
        assert response.json() == {"detail": "分类不存在"}
        assert _op_logs(app_client, target_type="file_category") == []
