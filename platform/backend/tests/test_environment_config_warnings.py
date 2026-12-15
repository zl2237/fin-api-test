"""环境配置的类型校验（services/environment_config.py，R4：先只警告不拦截）。

口径与 schemas._EnvConfigSpec 的注释同一份约定：
- 认识的键类型不对 → 警告（pydantic 宽松口径：数字串 "3307" 能当 int，不警告）
- 未认识的顶层键 → 警告（键名写错的值引擎根本不读）；login_body 豁免（键由被测系统定）
- common_headers 整列不校验
- 警告只是清单，值原样入库——不抛错、不改数据

另有一组对账测试：Spec 模型里标注 Secret() 的字段必须都命中 core/secret_fields
的脱敏键名规则——模型是密钥声明的唯一来源，规则漏了这里会红。
"""
from pydantic import BaseModel

from app.core.secret_fields import Secret, mask_environment_config
from app.schemas import (
    CipherKeyPairSpec,
    DbConfigSpec,
    NotifyConfigSpec,
    NotifyEmailSpec,
)
from app.services.environment_config import environment_config_warnings


# ==================== 警告清单 ====================
class TestWarningList:
    def test_a_clean_config_warns_nothing(self):
        payload = {
            "db_config": {"host": "10.0.0.8", "port": 3307, "user": "ro", "password": "s", "database": "biz"},
            "login_config": {
                "enabled": True,
                "login_mode": "session",
                "login_body": {"user": "u", "password": 123, "anything": [1, 2]},
                "auth_header_value_template": "Bearer ${token}",
                "captcha_url": "/captcha", "captcha_field": "code", "captcha_retry": 3,
                "auth_expire_codes": [405, "407"],
            },
            "notify_config": {
                "wecom_webhook": "http://wecom.example",
                "email": {"smtp_host": "smtp.example.com", "smtp_port": 465, "use_ssl": True,
                          "auth_code": "s", "recipients": ["a@example.com"]},
            },
            "cipher_config": {"key_pairs": [{"name": "k1", "public_key": "pub", "private_key": "pk"}]},
        }
        assert environment_config_warnings(payload) == []

    def test_numeric_strings_pass_lax_coercion(self):
        assert environment_config_warnings({"db_config": {"port": "3307"}}) == []

    def test_a_wrong_type_is_named_with_the_path(self):
        warnings = environment_config_warnings({"db_config": {"port": "abc"}, "login_config": {"captcha_retry": "x"}})
        assert any("db_config.port" in w and "整数" in w for w in warnings)
        assert any("login_config.captcha_retry" in w for w in warnings)

    def test_an_unknown_top_level_key_is_flagged(self):
        warnings = environment_config_warnings({"db_config": {"passwd": "s", "host": "h"}})
        assert any("passwd" in w and "db_config" in w for w in warnings)

    def test_login_body_keys_are_never_flagged(self):
        warnings = environment_config_warnings({"login_config": {"login_body": {"whatever_key": 1}}})
        assert warnings == []

    def test_common_headers_are_not_validated(self):
        assert environment_config_warnings({"common_headers": {"任何键": {"nested": 1}}}) == []

    def test_a_non_dict_value_is_reported_whole(self):
        warnings = environment_config_warnings({"db_config": "host=1"})
        assert any("db_config" in w and "对象" in w for w in warnings)

    def test_key_pair_items_are_named_with_their_index(self):
        warnings = environment_config_warnings(
            {"cipher_config": {"key_pairs": [{"name": "k", "public_key": "pub", "private_key": "pk"},
                                             {"name": 3, "private_key": "pk"}]}}
        )
        assert any("key_pairs[1].name" in w and "字符串" in w for w in warnings)

    def test_nested_email_errors_carry_the_full_path(self):
        warnings = environment_config_warnings({"notify_config": {"email": {"smtp_port": "x"}}})
        assert any("notify_config.email.smtp_port" in w and "整数" in w for w in warnings)

    def test_empty_or_missing_columns_stay_silent(self):
        assert environment_config_warnings({}) == []
        assert environment_config_warnings({"db_config": None, "notify_config": {}}) == []


# ==================== 密钥标注对账 ====================
def _marked_fields(model: type[BaseModel]) -> set[str]:
    return {name for name, field in model.model_fields.items()
            if any(isinstance(m, Secret) for m in field.metadata)}


class TestSecretAnnotations:
    """模型是密钥声明的唯一来源：标注过的字段必须命中脱敏规则，规则没盖住就红。"""

    def test_annotated_fields_are_exactly_the_known_credentials(self):
        assert _marked_fields(DbConfigSpec) == {"password"}
        assert _marked_fields(NotifyConfigSpec) == {"wecom_webhook"}
        assert _marked_fields(NotifyEmailSpec) == {"auth_code"}
        assert _marked_fields(CipherKeyPairSpec) == {"private_key"}

    def test_every_annotated_field_is_masked_by_the_rule(self):
        masked_db = mask_environment_config("db_config", {"password": "db-secret"})
        assert masked_db["password"] == "******"
        masked_notify = mask_environment_config(
            "notify_config", {"wecom_webhook": "wh", "email": {"auth_code": "mail-secret"}}
        )
        assert masked_notify["wecom_webhook"] == "******"
        assert masked_notify["email"]["auth_code"] == "******"
        masked_cipher = mask_environment_config(
            "cipher_config", {"key_pairs": [{"name": "k", "public_key": "pub", "private_key": "pk-secret"}]}
        )
        assert masked_cipher["key_pairs"][0]["private_key"] == "******"
