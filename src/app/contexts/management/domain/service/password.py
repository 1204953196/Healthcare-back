"""管理人员密码的校验与哈希。

只用标准库：PBKDF2-HMAC-SHA256 + 每次随机盐。没有引入额外的认证依赖，
因此不会给现有部署增加新的安装负担。
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets

PBKDF2_ITERATIONS = 200_000
USERNAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.-]{2,63}$")


def normalize_username(value: str) -> str:
    return value.strip().lower()


def validate_username(value: str) -> str:
    username = normalize_username(value)
    if not USERNAME_PATTERN.match(username):
        raise ValueError("用户名需为 3~64 位小写字母、数字、点、下划线或连字符，并以字母或数字开头。")
    return username


def validate_password(value: str) -> str:
    if len(value) < 8 or len(value) > 128:
        raise ValueError("密码长度需为 8~128 位。")
    if value != value.strip():
        raise ValueError("密码前后不能有空格。")
    classes = (
        any(char.islower() for char in value),
        any(char.isupper() for char in value),
        any(char.isdigit() for char in value),
        any(not char.isalnum() for char in value),
    )
    if sum(classes) < 2:
        raise ValueError("密码需至少包含小写字母、大写字母、数字或符号中的两类。")
    return value


def hash_password(value: str) -> str:
    """生成可直接入库的密码哈希串。"""
    password = validate_password(value)
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(value: str, encoded: str) -> bool:
    """校验明文密码与入库哈希。格式异常一律视为校验失败。"""
    try:
        algorithm, iterations_text, salt_hex, digest_hex = encoded.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        iterations = int(iterations_text)
        if iterations <= 0 or iterations > 1_000_000:
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
    except (AttributeError, TypeError, ValueError):
        return False

    if not salt or not expected:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", value.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)
