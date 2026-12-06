"""
Supabase 客户端封装
====================
统一通过官方 supabase SDK 操作数据与认证。

两种客户端：
  - 用户态客户端 get_user_client(access_token)
      注入用户的 Supabase access_token，PostgREST 自动应用 Row Level Security，
      保证「用户只能访问自己的数据」。
  - 管理态客户端 get_service_client()
      使用 service_role key，绕过 RLS，仅用于后台统计 / EDM / 工单等管理操作。

配置（环境变量，Render 中配置）：
  SUPABASE_URL               项目 URL
  SUPABASE_ANON_KEY         anon key（前端公开，受 RLS 约束）
  SUPABASE_SERVICE_ROLE_KEY service_role key（仅后端，绕过 RLS，严禁进前端）
  SUPABASE_JWT_SECRET       用于后端校验前端传来的 JWT（HS256）

未配置 SUPABASE_URL 时，using_supabase() 返回 False，db.py 自动回退 SQLite。
"""

import atexit
import os
import threading
from functools import lru_cache
from typing import Optional

SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip()
SUPABASE_ANON_KEY = os.getenv("SUPABASE_ANON_KEY", "").strip()
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
SUPABASE_JWT_SECRET = os.getenv("SUPABASE_JWT_SECRET", "").strip()

# 在沙箱/本地未配置 Supabase 时，避免 import 失败阻断启动
try:
    from supabase import Client, create_client
except Exception:  # pragma: no cover
    Client = None
    create_client = None


# Supabase Client 仍按请求创建，确保每个用户拥有独立的 Authorization 头。
# 只复用底层 HTTPX 连接池，避免每次请求重新创建连接池/TLS 状态。
_SHARED_HTTPX_CLIENT = None
_SHARED_HTTPX_CLIENT_LOCK = threading.Lock()


def _new_httpx_client():
    """创建共享的同步 HTTPX 连接池；延迟导入以兼容无 Supabase 的本地环境。"""
    import httpx
    return httpx.Client()


def _get_shared_httpx_client():
    """返回进程级 HTTPX 连接池。HTTPX Client 可安全地跨线程复用。"""
    global _SHARED_HTTPX_CLIENT
    if _SHARED_HTTPX_CLIENT is None:
        with _SHARED_HTTPX_CLIENT_LOCK:
            if _SHARED_HTTPX_CLIENT is None:
                _SHARED_HTTPX_CLIENT = _new_httpx_client()
    return _SHARED_HTTPX_CLIENT


def _close_shared_httpx_client():
    """进程退出时关闭共享连接池。"""
    client = _SHARED_HTTPX_CLIENT
    if client is not None:
        try:
            client.close()
        except Exception:
            pass


atexit.register(_close_shared_httpx_client)


def using_supabase() -> bool:
    """是否已配置 Supabase（生产环境为 True）。"""
    return bool(SUPABASE_URL and (SUPABASE_ANON_KEY or SUPABASE_SERVICE_ROLE_KEY))


def get_jwt_secret() -> str:
    """返回用于校验前端 JWT 的密钥；未配置返回空串。"""
    return SUPABASE_JWT_SECRET


def _create_supabase(url: str, key: str) -> "Client":
    """创建独立 Supabase 客户端，共享 HTTPX 连接池；兼容旧 SDK。"""
    import warnings
    opts = None
    try:
        from supabase import ClientOptions  # type: ignore
        try:
            # supabase-py >= 2.16 支持注入自定义 HTTPX Client。
            # 仅共享连接池，不共享 Supabase/PostgREST 客户端或用户 JWT 状态。
            opts = ClientOptions(httpx_client=_get_shared_httpx_client())
        except TypeError:
            # 旧版 SDK 不支持自定义 HTTPX Client，保留原有创建路径。
            try:
                opts = ClientOptions()
            except TypeError:
                try:
                    opts = ClientOptions(postgrest_client_timeout=20)
                except Exception:
                    opts = None
        except Exception:
            opts = None
    except Exception:
        opts = None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        if opts is not None:
            try:
                return create_client(url, key, options=opts)
            except TypeError:
                pass
            except Exception:
                pass
        return create_client(url, key)


@lru_cache(maxsize=1)
def _service_client() -> "Client":
    """管理态客户端（单例，service_role 绕过 RLS）。"""
    if create_client is None:
        raise RuntimeError("supabase SDK 未安装")
    if not (SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY):
        raise RuntimeError("缺少 SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY")
    return _create_supabase(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)


def get_service_client() -> "Client":
    """管理态客户端：统计 / EDM / 工单等需要绕过 RLS 的操作。"""
    return _service_client()


def get_user_client(access_token: str) -> "Client":
    """
    用户态客户端：注入 access_token，PostgREST 据此应用 RLS。
    每个请求创建独立 Supabase 客户端；只复用线程安全的 HTTPX 连接池。
    """
    if create_client is None:
        raise RuntimeError("supabase SDK 未安装")
    if not SUPABASE_URL:
        raise RuntimeError("缺少 SUPABASE_URL")
    key = SUPABASE_ANON_KEY or SUPABASE_SERVICE_ROLE_KEY
    client = _create_supabase(SUPABASE_URL, key)
    if access_token:
        # 让当前请求的 PostgREST 客户端携带用户 JWT；不修改共享 HTTPX 客户端头。
        try:
            client.postgrest.auth(access_token)
        except Exception:
            # 旧版本 SDK 可能没有 postgrest.auth，回退到 set_session
            try:
                client.auth.set_session(access_token, "")
            except Exception:
                pass
    return client
