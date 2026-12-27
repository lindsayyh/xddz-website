#!/usr/bin/env python3
"""deploy.py 的本地测试：使用临时 Git 仓库和本机模拟的 FTP/HTTP 服务器，不接触正式服务器。

运行：python3 scripts/test_deploy.py（要创建临时 Git 仓库，Agent 需在沙箱外运行）
"""
import contextlib
import functools
import http.server
import io
import os
import re
import shutil
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import deploy  # noqa: E402

PASSWORD = "S3cret-test-pw"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256))


class FTPHandler(socketserver.BaseRequestHandler):
    """最小 FTPS 服务器。server.opts 控制编码和故障。"""

    def say(self, text):
        self.request.sendall((text + "\r\n").encode(self.server.opts["encoding"]))

    def disk(self, arg):
        path = arg if arg.startswith("/") else self.cwd.rstrip("/") + "/" + arg
        return os.path.join(self.server.root, *[p for p in path.split("/") if p])

    def data(self):
        conn, _ = self.pasv.accept()
        self.pasv.close()
        if not self.protected:
            self.server.plain.append("data")
            return conn
        return self.server.tls.wrap_socket(conn, server_side=True)

    def send_data(self, payload):
        self.say("150 ok")
        conn = self.data()
        conn.sendall(payload)
        if self.protected:
            with contextlib.suppress(OSError):
                conn.unwrap()
        conn.close()
        self.say("226 done")

    def handle(self):
        opts, self.cwd, self.protected, buffer = self.server.opts, "/", False, b""
        self.say("220 ready")
        while True:
            while b"\r\n" not in buffer:
                try:
                    chunk = self.request.recv(4096)
                except OSError:
                    return
                if not chunk:
                    return
                buffer += chunk
            line, buffer = buffer.split(b"\r\n", 1)
            cmd, _, arg = line.decode(opts["encoding"]).partition(" ")
            self.server.log.append((cmd, arg))
            if cmd in ("USER", "PASS") and not isinstance(self.request, ssl.SSLSocket):
                self.server.plain.append(cmd)
            if cmd == "AUTH":
                if opts.get("no_tls"):
                    self.say("502 SSL/TLS authentication not allowed")
                    continue
                self.say("234 ok")
                if opts.get("bad_tls"):
                    self.request.sendall(b"this is not TLS\r\n")
                    self.request.close()
                    return
                self.request = self.server.tls.wrap_socket(self.request, server_side=True)
            elif cmd == "USER":
                self.say("331 password")
            elif cmd == "PASS":
                self.say("230 ok" if arg == PASSWORD else "530 bad password " + arg)
            elif cmd == "PROT" and opts.get("no_prot"):
                self.say("536 not supported")
            elif cmd in ("PBSZ", "PROT", "TYPE"):
                self.protected = self.protected or (cmd, arg) == ("PROT", "P")
                self.say("200 ok")
            elif cmd == "PWD":
                self.say('257 "%s"' % self.cwd)
            elif cmd == "CWD":
                if os.path.isdir(self.disk(arg)):
                    self.cwd = arg
                    self.say("250 ok")
                else:
                    self.say("550 no such directory")
            elif cmd == "PASV":
                self.pasv = socket.socket()
                self.pasv.bind(("127.0.0.1", 0))
                self.pasv.listen(1)
                port = self.pasv.getsockname()[1]
                self.say("227 ok (10,0,0,9,%d,%d)" % divmod(port, 256))  # 故意返回内网 IP
            elif cmd == "NLST":
                names = os.listdir(self.disk(""))
                if names:
                    self.send_data("".join(n + "\r\n" for n in names).encode(opts["encoding"]))
                else:
                    self.pasv.close()
                    self.say("550 no files found")
            elif cmd == "RETR":
                path = self.disk(arg)
                if not os.path.isfile(path) or arg.endswith(opts.get("unreadable", "\0")):
                    self.pasv.close()
                    self.say("550 cannot read")
                else:
                    with open(path, "rb") as f:
                        self.send_data(f.read())
            elif cmd == "STOR":
                self.say("150 ok")
                conn, payload = self.data(), b""
                while True:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    payload += chunk
                conn.close()
                broken = arg.endswith(opts.get("drop", "\0"))
                if broken or arg.endswith(opts.get("corrupt", "\0")):
                    payload = payload[:len(payload) // 2]
                with open(self.disk(arg), "wb") as f:
                    f.write(payload)
                if broken:
                    self.request.close()
                    return
                self.say("226 done")
            elif cmd == "MKD":
                os.mkdir(self.disk(arg))
                self.say('257 "%s"' % arg)
            elif cmd == "QUIT":
                self.say("221 bye")
                return
            else:
                self.say("500 unknown")


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = daemon_threads = True

    def handle_error(self, request, client_address):
        pass


class QuietHTTP(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class DeployTest(unittest.TestCase):
    encoding, trusted = "utf-8", True  # trusted：测试证书是否在受信任根证书中
    plain = False

    @classmethod
    def setUpClass(cls):
        cls.certs = tempfile.mkdtemp()
        cls.pem = os.path.join(cls.certs, "a.pem")
        conf = os.path.join(cls.certs, "a.cnf")
        with open(conf, "w") as f:
            f.write("[req]\ndistinguished_name=dn\nx509_extensions=v3\nprompt=no\n[dn]\nCN=localhost\n"
                    "[v3]\nsubjectAltName=DNS:localhost\nbasicConstraints=CA:TRUE\n")
        subprocess.run(["/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                        "-config", conf, "-keyout", cls.pem + ".key", "-out", cls.pem],
                       check=True, stderr=subprocess.DEVNULL)
        cls.tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cls.tls_context.load_cert_chain(cls.pem, cls.pem + ".key")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.certs)

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.repo, self.ftproot = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "ftp")
        self.remote = os.path.join(self.ftproot, "wwwroot")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.repo)
        self.put("index.html", '<link href="styles.css"><img src="images/测试 图片.png"><a href="about.html">')
        self.put("about.html", "about v1")
        self.put("styles.css", "body{}")
        self.put("images/测试 图片.png", PNG)
        self.put(".gitignore", "images/*.png\n")
        self.git("init", "-q")
        self.git("add", "-f", "images/测试 图片.png")
        self.commit()
        shutil.copytree(self.repo, self.remote, ignore=shutil.ignore_patterns(".git*"))
        with open(os.path.join(self.remote, "legacy.asp"), "w") as f:
            f.write("keep me")

        self.ftpd = self.serve(Server(("127.0.0.1", 0), FTPHandler))
        self.ftpd.root, self.ftpd.log, self.ftpd.plain = self.ftproot, [], []
        self.ftpd.opts, self.ftpd.tls = {"encoding": self.encoding}, self.tls_context
        web = self.serve(Server(("127.0.0.1", 0), functools.partial(QuietHTTP, directory=self.remote)))
        port = self.ftpd.server_address[1]
        self.cfg = {"host": "localhost", "port": port, "user": "web", "remote_dir": "/wwwroot",
                    "encoding": self.encoding, "url": "http://127.0.0.1:%d" % web.server_address[1]}
        for name, value in (("REPO", self.repo), ("HOME", self.home), ("RETRY_WAIT", 0),
                            ("load_password", lambda cfg: PASSWORD),
                            ("CA_FILE", self.pem if self.trusted else deploy.CA_FILE)):
            patcher = mock.patch.object(deploy, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        if self.plain:
            self.ftpd.opts["no_tls"] = True
            self.cfg.update(protocol="ftp", plain_ftp_host="localhost")
        else:
            self.cfg.update(deploy.probe("localhost", port)[0])
            self.assertEqual(self.cfg["verify"], "ca" if self.trusted else "pin")
        deploy.save_json(deploy.home_path("config.json"), self.cfg)
        self.output = ""

    def tearDown(self):
        # 所有用例共同的安全要求：全程加密，不泄露密码，不发送删除或改名命令。
        if not self.plain:
            self.assertEqual(self.ftpd.plain, [])
        self.assertNotIn(PASSWORD, self.output)
        for folder, _, names in os.walk(self.home):
            for name in names:
                self.assertNotIn(PASSWORD.encode(), deploy.read_bytes(os.path.join(folder, name)))
        self.assertFalse({"DELE", "RMD", "RNFR", "RNTO"} & {c for c, _ in self.ftpd.log})
        self.assertEqual(self.online("legacy.asp"), b"keep me")

    def serve(self, server):
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def put(self, path, data):
        full = os.path.join(self.repo, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode("utf-8"))

    def git(self, *args):
        subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"] + list(args),
                       check=True, stdout=subprocess.DEVNULL)

    def commit(self):
        self.git("add", ".")
        self.git("commit", "-qm", "x")

    def online(self, path):
        full = os.path.join(self.remote, path)
        return deploy.read_bytes(full) if os.path.exists(full) else None

    def run_cli(self, *args, code=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            result = deploy.main(list(args))
        self.output += out.getvalue()
        self.assertEqual(result, code, out.getvalue())
        return out.getvalue()

    def plan(self, *args):
        return re.search(r"apply (p-\S+)", self.run_cli("plan", *args)).group(1)

    def baseline(self):
        self.assertIn("已记录为部署起点", self.run_cli("check", "--compare"))

    def stored(self):
        return [c for c, _ in self.ftpd.log if c in ("STOR", "MKD")]

    # ---------- 用例 ----------

    def test_full_cycle(self):
        self.baseline()
        self.put("about.html", '关于 v2 <img src="images/新 图.jpg">')
        self.put("images/新 图.jpg", PNG)
        self.put("en/index.html", "english")
        self.commit()
        plan = self.plan()
        self.assertEqual(self.stored(), [])  # 预览不写服务器
        out = self.run_cli("apply", plan)
        self.assertIn("线上验证通过", out)
        self.assertIn("关于 v2".encode("utf-8"), self.online("about.html"))
        self.assertEqual(self.online("images/新 图.jpg"), PNG)
        self.assertEqual(self.online("en/index.html"), b"english")
        order = [a.rsplit("/", 1)[-1] for c, a in self.ftpd.log if c == "STOR"]
        self.assertEqual(order[0], "新 图.jpg")
        self.assertIn("没有需要上传的文件", self.run_cli("plan"))
        self.run_cli("verify")

        backup = re.search(r"备份编号 (b-\S+)", out).group(1)
        preview = self.run_cli("rollback", backup)
        self.assertIn("en/index.html", preview)
        self.assertIn("v2".encode(), self.online("about.html"))  # rollback 只预览
        self.run_cli("apply", re.search(r"apply (p-\S+)", preview).group(1))
        self.assertEqual(self.online("about.html"), b"about v1")
        self.assertEqual(self.online("en/index.html"), b"english")  # 新增文件不删除
        self.assertIn("about.html", self.run_cli("plan"))  # 起点已退回

    def test_encoding_detection_and_discovery(self):
        ftp = deploy.connect(dict(self.cfg, encoding=None))
        try:
            self.assertEqual(deploy.find_site_dirs(ftp), ["/wwwroot"])
            self.assertEqual(deploy.detect_encoding(ftp, "/wwwroot"), self.encoding)
        finally:
            deploy.close(ftp)

    def test_setup(self):
        answers = ["localhost", str(self.cfg["port"]), "web", self.cfg["url"]]
        answers += ["", "什么", "“同意”。", "1"] if self.plain else ["1"] if self.trusted else ["y", "1"]
        os.remove(deploy.home_path("config.json"))
        with mock.patch("builtins.input", side_effect=answers), \
                mock.patch.object(deploy, "store_password"), \
                mock.patch.object(deploy.sys, "stdin", mock.Mock(isatty=lambda: True)):
            self.run_cli("setup")
        saved = deploy.load_config()
        self.assertEqual((saved["remote_dir"], saved["encoding"]), ("/wwwroot", self.encoding))
        self.assertEqual((saved["protocol"], saved.get("verify")),
                         ("ftp", None) if self.plain else ("ftps", "ca" if self.trusted else "pin"))

    def test_stale_plan_and_reuse(self):
        self.baseline()
        self.put("about.html", "v2")
        self.commit()
        plan = self.plan()
        self.put("about.html", "v3")
        self.assertIn("预览之后文件有改动", self.run_cli("apply", plan, code=2))
        self.commit()
        plan = self.plan()
        with open(os.path.join(self.remote, "about.html"), "w") as f:
            f.write("edited on server")
        self.assertIn("预览之后线上文件有变化", self.run_cli("apply", plan, code=2))
        self.assertEqual(self.stored(), [])
        self.assertIn("可能有人直接在服务器上改过", self.run_cli("plan"))
        plan = self.plan()
        self.run_cli("apply", plan)
        self.assertIn("已经执行过", self.run_cli("apply", plan, code=2))

    def test_upload_failures(self):
        self.baseline()
        self.put("about.html", "about version two")
        self.put("styles.css", "body{color:red}")
        self.commit()
        for fault in ("drop", "corrupt"):
            self.ftpd.opts[fault] = "about.html"
            out = self.run_cli("apply", self.plan(), code=2)
            self.assertIn("可能不完整：about.html", out)
            del self.ftpd.opts[fault]
            backup = re.search(r"rollback (b-\S+)", out).group(1)
            self.run_cli("apply", re.search(r"apply (p-\S+)", self.run_cli("rollback", backup)).group(1))
            self.assertEqual(self.online("about.html"), b"about v1")
            self.assertEqual(self.online("styles.css"), b"body{}")

    def test_backup_failure_uploads_nothing(self):
        self.baseline()
        self.put("about.html", "v2")
        self.commit()
        plan = self.plan()
        self.ftpd.opts["unreadable"] = "about.html"
        self.assertIn("线上文件没有任何改动", self.run_cli("apply", plan, code=2))
        self.assertIn("无法备份", self.run_cli("plan", code=2))
        self.assertEqual(self.stored(), [])

    def test_verification_failure(self):
        self.baseline()
        self.put("about.html", "v2")
        self.commit()
        plan = self.plan()
        with mock.patch.object(deploy, "fetch", return_value=(404, "", b"", "")):
            out = self.run_cli("apply", plan, code=1)
        self.assertIn("HTTP 404", out)
        self.assertIn("rollback b-", out)

    def test_refuses_unsafe_files(self):
        self.baseline()
        self.put("scripts/x.html", "x")
        self.commit()
        for bad in ("scripts/x.html", "../outside.html", ".gitignore"):
            self.assertIn("不是允许部署的网站文件", self.run_cli("plan", os.path.join(self.repo, bad), code=2))
        self.put("images/漏掉.png", PNG)  # 被 .gitignore 忽略
        self.put("about.html", '<img src="images/漏掉.png">')
        self.assertIn("还没有提交", self.run_cli("plan", code=2))
        self.commit()
        self.assertIn("images/漏掉.png", self.run_cli("plan", code=2))
        self.git("add", "-f", "images/漏掉.png")
        self.commit()
        self.assertIn("一起加入 plan", self.run_cli("plan", os.path.join(self.repo, "about.html"), code=2))
        self.run_cli("apply", self.plan())

    def test_force_rehearsal_with_identical_file(self):
        self.baseline()
        about = os.path.join(self.repo, "about.html")
        self.assertIn("没有需要上传的文件", self.run_cli("plan", about))
        out = self.run_cli("apply", self.plan(about, "--force"))
        backup = re.search(r"备份编号 (b-\S+)", out).group(1)
        preview = self.run_cli("rollback", backup, "--force")
        self.run_cli("apply", re.search(r"apply (p-\S+)", preview).group(1))
        self.assertEqual(self.stored(), ["STOR", "STOR"])
        self.assertEqual(self.online("about.html"), b"about v1")
        self.assertIn("没有需要上传的文件", self.run_cli("plan"))  # 部署起点不变

    def test_case_conflict(self):
        os.rename(os.path.join(self.remote, "about.html"), os.path.join(self.remote, "About.html"))
        self.assertIn("大小写", self.run_cli("plan", os.path.join(self.repo, "about.html"), code=2))

    def test_wrong_password_not_leaked(self):
        with mock.patch.object(deploy, "load_password", lambda cfg: PASSWORD + "x"):
            self.assertIn("登录失败（代码 530）", self.run_cli("check", code=2))

    def test_deleted_file_stays_online(self):
        self.baseline()
        os.remove(os.path.join(self.repo, "about.html"))
        self.put("index.html", '<link href="styles.css">')
        self.commit()
        out = self.run_cli("plan")
        self.assertIn("线上文件保持不动", out)
        self.assertEqual(self.online("about.html"), b"about v1")


    def assert_stops_before_login(self, message, cfg=None):
        if cfg:
            deploy.save_json(deploy.home_path("config.json"), cfg)
        self.ftpd.log.clear()
        self.assertIn(message, self.run_cli("check", code=2))
        self.assertFalse({"USER", "PASS"} & {c for c, _ in self.ftpd.log})

    def test_no_fallback_to_plain_ftp(self):
        for fault, message in (("no_tls", "拒绝了加密连接，服务器返回 502"), ("bad_tls", "TLS 握手失败")):
            self.ftpd.opts[fault] = True
            self.assert_stops_before_login(message)
            with self.assertRaisesRegex(deploy.DeployError, message):
                deploy.probe("localhost", self.cfg["port"])
            del self.ftpd.opts[fault]
        self.assert_stops_before_login("已停止。请重新运行 setup", dict(self.cfg, protocol="ftp"))
        self.assert_stops_before_login("已停止。请重新运行 setup", dict(self.cfg, verify="pin", fingerprint=None))

    def test_data_channel_must_be_encrypted(self):
        self.ftpd.opts["no_prot"] = True
        self.assertIn("不支持加密文件传输", self.run_cli("check", code=2))
        self.assertFalse({"NLST", "RETR", "STOR"} & {c for c, _ in self.ftpd.log})

    def test_bad_certificate_stops_before_login(self):
        if self.trusted:
            self.assert_stops_before_login("证书验证失败", dict(self.cfg, host="127.0.0.1"))  # 主机名不符
            with mock.patch.object(deploy, "CA_FILE", "/etc/ssl/cert.pem"):  # 不受信任的签发者
                self.assert_stops_before_login("证书验证失败", self.cfg)
        else:
            self.assert_stops_before_login("证书与首次确认的不一致", dict(self.cfg, fingerprint="0" * 64))


class PinnedGBKTest(DeployTest):
    """GBK 文件名 + 自签名证书（比对指纹）。"""

    encoding, trusted = "gbk", False


class PlainTest(DeployTest):
    """服务器不支持加密，且负责人已同意使用普通 FTP（GBK 文件名）。"""

    encoding, plain = "gbk", True
    test_no_fallback_to_plain_ftp = None
    test_data_channel_must_be_encrypted = None
    test_bad_certificate_stops_before_login = None

    def test_consent_is_required_and_bound_to_host(self):
        for cfg in (dict(self.cfg, plain_ftp_host=None), dict(self.cfg, plain_ftp_host="other.example")):
            self.assert_stops_before_login("已停止。请重新运行 setup", cfg)
        os.remove(deploy.home_path("config.json"))
        answers = ["localhost", str(self.cfg["port"]), "web", self.cfg["url"], "", "n"]
        with mock.patch("builtins.input", side_effect=answers), \
                mock.patch.object(deploy, "store_password") as store, \
                mock.patch.object(deploy.sys, "stdin", mock.Mock(isatty=lambda: True)):
            self.assertIn("您选择了取消", self.run_cli("setup", code=2))
        store.assert_not_called()
        self.assertFalse(os.path.exists(deploy.home_path("config.json")))

    def test_stops_when_server_gains_tls(self):
        del self.ftpd.opts["no_tls"]
        self.assert_stops_before_login("服务器现在支持加密了")


if __name__ == "__main__":
    unittest.main(warnings="ignore")
