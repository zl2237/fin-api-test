"""接口定义的写入（crud/apis.py）：单个新增、批量新增。

批量导入整批一个事务、一次提交：任何一个出错，整批都不保存。此前导入是逐个新增、逐个提交——
第 2 个出错时第 1 个已经入库，接口导入了一半，还不告诉用户（审计 DATA-10）。"""
import pytest
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app import models, schemas
from app.crud import apis


@pytest.fixture()
def db(make_sqlite_engine):
    engine = make_sqlite_engine()
    models.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False)()      # 和应用里的会话一样关掉自动 flush
    session.add(models.Project(id=1, name="订单系统"))
    session.commit()
    yield session
    session.close()
    engine.dispose()


def _api(name, path, **more):
    return schemas.ApiCreate(project_id=1, name=name, code=path.strip("/").replace("/", "_"), method="POST",
                             path=path, **more)


def _commits_of(db):
    """数一数这个会话从现在起提交了几次"""
    counter = []

    def mark(_conn):
        counter.append(1)

    engine = db.get_bind()
    event.listen(engine, "commit", mark)

    def done():
        event.remove(engine, "commit", mark)
        return len(counter)
    return done


class TestCreatingInBatch:
    def test_a_batch_is_one_commit(self, db):
        done = _commits_of(db)

        objs = apis.create_apis(db, [_api("下单", "/order", fields=[{"key": "bl_no", "default_value": "BL1"}]),
                                     _api("改单", "/order/edit")], user_id=7)

        assert [o.name for o in objs] == ["下单", "改单"]
        assert done() == 1
        db.expire_all()
        assert [(a.name, a.created_by, a.updated_by, len(a.fields)) for a in db.query(models.ApiDefinition)] == [
            ("下单", 7, 7, 1), ("改单", 7, 7, 0)]

    def test_when_one_of_them_cannot_be_written_none_of_them_is_saved(self, db):
        """第 2 个写不进去（所属分组不存在）：第 1 个也不留下，连同它的字段"""
        with pytest.raises(IntegrityError):
            apis.create_apis(db, [_api("下单", "/order", fields=[{"key": "bl_no"}]),
                                  _api("坏分组", "/order/x", group_id=999999)], user_id=7)

        db.expire_all()
        assert db.query(models.ApiDefinition).count() == 0 and db.query(models.ApiField).count() == 0

    def test_the_session_is_usable_after_a_failed_batch(self, db):
        """失败后已经回滚：同一个会话还能接着用（请求后面可能还要写操作日志）"""
        with pytest.raises(IntegrityError):
            apis.create_apis(db, [_api("坏分组", "/order/x", group_id=999999)])

        assert apis.create_apis(db, [_api("下单", "/order")])[0].name == "下单"


class TestCreatingOne:
    def test_definition_and_fields_land_in_one_commit(self, db):
        """此前定义先提交一次、字段再提交一次"""
        done = _commits_of(db)

        obj = apis.create_api(db, _api("下单", "/order", fields=[{"key": "bl_no"}]), user_id=7)

        assert (obj.id, obj.name, len(obj.fields)) == (1, "下单", 1)
        assert done() == 1
