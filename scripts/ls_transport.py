"""本机 Language Server 专用的 HTTP(S) 传输；不使用代理或重定向。"""

import http.client
import ipaddress
import socket
import urllib.parse
import urllib.request


def _is_loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _split_loopback_url(url):
    if any(ord(char) < 33 or char == "\\" for char in url):
        raise ValueError("Language Server 地址包含非法字符。")
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme not in ("http", "https")
        or not _is_loopback(parsed.hostname)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or (parsed.port is not None and not 0 < parsed.port <= 65535)
    ):
        raise ValueError("Language Server 地址必须是 HTTP(S) 回环地址。")
    return parsed


def ls_base_url(raw):
    raw = raw.strip() if raw else "localhost:5387"
    raw = raw or "localhost:5387"
    parsed = _split_loopback_url(raw if "://" in raw else f"http://{raw}")
    if parsed.path not in ("", "/") or parsed.query:
        raise ValueError("Language Server 地址不得包含路径或查询参数。")
    host = parsed.hostname
    authority = f"[{host}]" if ":" in host else host
    if parsed.port is not None:
        authority += f":{parsed.port}"
    return f"{parsed.scheme}://{authority}"


def _connect_loopback(address, *args, **kwargs):
    host, port = address
    if not _is_loopback(host.lower()):
        raise ValueError("Language Server 连接目标不是回环地址。")
    if host.lower() != "localhost":
        return socket.create_connection(address, *args, **kwargs)
    try:
        return socket.create_connection(("127.0.0.1", port), *args, **kwargs)
    except OSError:
        return socket.create_connection(("::1", port), *args, **kwargs)


class _LoopbackConnection:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _connect_loopback


class _HTTPConnection(_LoopbackConnection, http.client.HTTPConnection):
    pass


class _HTTPSConnection(_LoopbackConnection, http.client.HTTPSConnection):
    pass


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_HTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_HTTPSConnection, req, context=self._context)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def ls_opener(url):
    _split_loopback_url(url)
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect(), _HTTPHandler(), _HTTPSHandler()
    )
