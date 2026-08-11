"""multipart/form-data 请求体封装。

ProxyScrape 的 register / verify-email 接口使用 multipart/form-data。
curl_cffi 通过 ``CurlMime`` 对象 + ``multipart=`` 参数生成请求体，
格式与浏览器原生 multipart 一致（已实测验证，boundary 样式、字段
分隔均与 HAR 抓包一致）。本模块封装这一用法，避免各 api 方法重复书写。
"""

from curl_cffi.curl import CurlMime


def encode_multipart(fields: dict) -> CurlMime:
    """把字段字典封装为 curl_cffi 的 multipart 参数。

    用法::

        client.request(
            "POST", path,
            multipart=encode_multipart({"email": ..., "password": ...}),
        )

    所有字段均为普通文本字段（无文件），对应浏览器 form-data 提交。
    """
    mime = CurlMime()
    for name, value in fields.items():
        mime.addpart(name, data=str(value).encode("utf-8"))
    return mime


def encode_multipart_file(
    *,
    field_name: str,
    file_path: str,
    filename: str | None = None,
    content_type: str | None = None,
    text_fields: dict | None = None,
) -> CurlMime:
    """封装 multipart 表单：一个文件字段 + 若干文本字段。

    供文件上传接口使用（如 Sub2API 节点上传）。``local_path`` 直接指定
    本地文件路径，curl_cffi 在请求时读取，不占用额外内存。
    """
    mime = CurlMime()
    for name, value in (text_fields or {}).items():
        mime.addpart(name, data=str(value).encode("utf-8"))
    mime.addpart(
        field_name,
        filename=filename or file_path.rsplit("/", 1)[-1].rsplit("\\", 1)[-1],
        local_path=file_path,
        content_type=content_type or "text/plain",
    )
    return mime
