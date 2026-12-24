"""Exercise the two packaged OpenSSL libraries in a local TLS 1.3 memory BIO."""

from __future__ import annotations

import ctypes as c
import os
import re
import sys
from pathlib import Path

# Public OpenSSL 3 API constants (ssl.h); no sockets are used.
SSL_CTRL_SET_MIN_PROTO_VERSION = 123
SSL_CTRL_SET_GROUPS_LIST = 92
TLS1_3_VERSION = 0x0304
SSL_FILETYPE_PEM = 1
SSL_ERROR_WANT_READ = 2
SSL_ERROR_WANT_WRITE = 3
C_PTR, C_INT, C_STR, C_LONG, C_SIZE = c.c_void_p, c.c_int, c.c_char_p, c.c_long, c.c_size_t


def bind(module, name, restype, *argtypes):
    function = getattr(module, name)
    function.restype = restype
    function.argtypes = list(argtypes)
    return function


def _expected_openssl_version() -> str:
    script = Path(__file__).resolve().with_name("bundle-appimage-openssl.sh")
    match = re.search(r"^version=([0-9.]+)\s*$", script.read_text(encoding="utf-8"), re.MULTILINE)
    if not match:
        raise RuntimeError(f"Could not read OpenSSL version from {script}")
    return match.group(1)


def handshake_probe(libdir: Path, group: str, cert: Path, key: Path) -> None:
    expected = _expected_openssl_version()
    crypto = c.CDLL(str(libdir / "libcrypto.so.3"), mode=os.RTLD_GLOBAL)
    ssl = c.CDLL(str(libdir / "libssl.so.3"))
    version = bind(crypto, "OpenSSL_version", C_STR, C_INT)(0).decode()
    print(f"Packaged TLS library: {version}")
    if version.split()[:2] != ["OpenSSL", expected]:
        raise RuntimeError(f"unexpected packaged OpenSSL version: {version} (expected {expected})")
    ctx_new = bind(ssl, "SSL_CTX_new", C_PTR, C_PTR)
    method = bind(ssl, "TLS_method", C_PTR)
    ctrl = bind(ssl, "SSL_CTX_ctrl", C_LONG, C_PTR, C_INT, C_LONG, C_PTR)
    ctx_free = bind(ssl, "SSL_CTX_free", None, C_PTR)
    use_cert = bind(ssl, "SSL_CTX_use_certificate_file", C_INT, C_PTR, C_STR, C_INT)
    use_key = bind(ssl, "SSL_CTX_use_PrivateKey_file", C_INT, C_PTR, C_STR, C_INT)
    ssl_new = bind(ssl, "SSL_new", C_PTR, C_PTR)
    ssl_free = bind(ssl, "SSL_free", None, C_PTR)
    bio_pair = bind(crypto, "BIO_new_bio_pair", C_INT, c.POINTER(C_PTR), C_SIZE, c.POINTER(C_PTR), C_SIZE)
    set_bio = bind(ssl, "SSL_set_bio", None, C_PTR, C_PTR, C_PTR)
    accept = bind(ssl, "SSL_set_accept_state", None, C_PTR)
    connect = bind(ssl, "SSL_set_connect_state", None, C_PTR)
    handshake = bind(ssl, "SSL_do_handshake", C_INT, C_PTR)
    get_error = bind(ssl, "SSL_get_error", C_INT, C_PTR, C_INT)
    get_tls = bind(ssl, "SSL_get_version", C_STR, C_PTR)
    finish = bind(ssl, "SSL_is_init_finished", C_INT, C_PTR)
    server, client = ctx_new(method()), ctx_new(method())
    sv = cl = None
    try:
        assert server and client, "could not allocate TLS contexts"
        for ctx in (server, client):
            assert ctrl(ctx, SSL_CTRL_SET_MIN_PROTO_VERSION, TLS1_3_VERSION, None) == 1
            group_arg = c.cast(C_STR(group.encode("ascii")), C_PTR)
            assert ctrl(ctx, SSL_CTRL_SET_GROUPS_LIST, 0, group_arg) == 1, f"TLS group rejected: {group}"
        assert use_cert(server, os.fsencode(cert), SSL_FILETYPE_PEM) == 1, "could not load fixture certificate"
        assert use_key(server, os.fsencode(key), SSL_FILETYPE_PEM) == 1, "could not load fixture key"
        sv, cl = ssl_new(server), ssl_new(client)
        assert sv and cl, "could not allocate TLS peers"
        server_bio, client_bio = C_PTR(), C_PTR()
        assert bio_pair(c.byref(server_bio), 0, c.byref(client_bio), 0) == 1
        set_bio(sv, server_bio, server_bio)
        set_bio(cl, client_bio, client_bio)
        accept(sv)
        connect(cl)
        for _ in range(30):
            for peer in (cl, sv):
                if not finish(peer):
                    result = handshake(peer)
                    if result != 1:
                        assert get_error(peer, result) in (SSL_ERROR_WANT_READ, SSL_ERROR_WANT_WRITE)
            if finish(sv) and finish(cl):
                break
        assert finish(sv) and finish(cl), "TLS handshake timed out"
        assert get_tls(sv) == get_tls(cl) == b"TLSv1.3"
        print(f"In-memory TLS 1.3 handshake passed with only {group} enabled")
    finally:
        if sv:
            ssl_free(sv)
        if cl:
            ssl_free(cl)
        if server:
            ctx_free(server)
        if client:
            ctx_free(client)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("The release probe must run without Python optimization")
    handshake_probe(Path(sys.argv[1]).resolve(), sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]))
