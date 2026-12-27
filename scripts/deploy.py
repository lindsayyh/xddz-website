#!/usr/bin/env python3
"""公司网站部署脚本（代替 FileZilla）。用法见 scripts/DEPLOY.md。

只依赖 Python 3.7+ 标准库，以及 macOS 自带的 security 和 curl。
脚本没有删除远程文件的功能。密码只存放在 macOS Keychain。
优先使用 Explicit FTPS，加密失败就停止，不会自动改用普通 FTP。
只有服务器明确拒绝加密、且网站负责人在 setup 中同意后，才对那一台服务器使用普通 FTP。
"""
import argparse
import datetime
import fcntl
import ftplib
import hashlib
import html
import json
import os
import posixpath
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.parse

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = os.path.expanduser("~/.xddz-deploy")
KEYCHAIN_SERVICE = "xddz-website-deploy"
DEFAULT_URL = "http://www.xddzjs.com"
CA_FILE = "/etc/ssl/cert.pem"  # macOS 自带的受信任根证书；python.org 版 Python 默认没有
TIMEOUT = 30
RETRY_WAIT = 2

ROOT_FILES = {"styles.css", "main.js"}
SITE_DIRS = {"images", "products", "literature", "tutorials", "en", "videos"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico"}
SITE_EXTS = IMAGE_EXTS | {".html", ".css", ".js", ".mp4", ".pdf"}


class DeployError(Exception):
    """可以直接展示给用户的错误。"""


class TLSRefused(DeployError):
    """服务器明确拒绝 AUTH TLS（不包括握手失败、证书错误或断线）。"""


# ---------- 本地工具 ----------

def sha256(data):
    return hashlib.sha256(data).hexdigest()


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def home_path(*parts):
    path = os.path.join(HOME, *parts)
    os.makedirs(HOME, mode=0o700, exist_ok=True)
    os.chmod(HOME, 0o700)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    return path


def write_private(path, data):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def save_json(path, value):
    write_private(path, json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8"))


def load_json(path, default=None):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_config():
    cfg = load_json(home_path("config.json"))
    if not cfg:
        raise DeployError("还没有配置服务器。请先在自己的终端运行：python3 scripts/deploy.py setup")
    return cfg


def load_record(kind, ident):
    if not re.match(r"^[A-Za-z0-9-]+$", ident):
        raise DeployError("编号格式不正确：%s" % ident)
    parts = ("plans", ident + ".json") if kind == "plan" else ("backups", ident, "manifest.json")
    record = load_json(home_path(*parts))
    if not record:
        raise DeployError("找不到编号：%s" % ident)
    return record


def new_id(prefix, seed):
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    digest = sha256((seed + str(time.time())).encode("utf-8"))[:6]
    return "%s-%s-%s" % (prefix, stamp, digest)


def git(*args):
    proc = subprocess.run(["git", "-C", REPO] + list(args),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode:
        raise DeployError("git %s 失败：%s" % (args[0], proc.stderr.decode("utf-8", "replace").strip()))
    return proc.stdout


def git_blob(commit, path):
    try:
        return git("cat-file", "blob", "%s:%s" % (commit, path))
    except DeployError:
        return None


def nfc(text):
    return unicodedata.normalize("NFC", text)


def split_z(data):
    return [nfc(x) for x in data.decode("utf-8").split("\0") if x]


def is_site_file(path):
    parts = path.split("/")
    if any(p in ("", ".", "..") or p.startswith(".") for p in parts):
        return False
    if "\\" in path or any(ord(c) < 32 for c in path) or path.startswith("images/archive/"):
        return False
    if len(parts) == 1:
        return path in ROOT_FILES or path.endswith(".html")
    return parts[0] in SITE_DIRS and posixpath.splitext(path)[1].lower() in SITE_EXTS


def tracked_files():
    return set(split_z(git("ls-files", "-z")))


def dirty_files():
    """有未提交改动（含未跟踪）的文件。"""
    out = split_z(git("status", "--porcelain", "-z", "--no-renames", "--untracked-files=all"))
    return {item[3:] for item in out}


def local_refs(path, data):
    """HTML/CSS 中引用的站内文件（相对于网站根目录）。"""
    text = data.decode("utf-8", "replace")
    if path.endswith(".html"):
        found = re.findall(r"""\b(?:src|href|poster)\s*=\s*["']([^"']+)["']""", text)
        for value in re.findall(r"""\bsrcset\s*=\s*["']([^"']+)["']""", text):
            found += [x.strip().rsplit(" ", 1)[0] for x in value.split(",")]
    elif path.endswith(".css"):
        found = []
    else:
        return set()
    found += re.findall(r"""url\(\s*["']?([^"')]+)["']?\s*\)""", text)
    refs = set()
    for raw in found:
        url = html.unescape(raw).strip()
        if re.match(r"^([a-zA-Z][a-zA-Z0-9+.-]*:|//|#)", url):
            continue
        url = urllib.parse.unquote(re.split(r"[?#]", url)[0])
        if not url or url.endswith("/"):
            continue
        base = "" if url.startswith("/") else posixpath.dirname(path)
        refs.add(nfc(posixpath.normpath(posixpath.join(base, url.lstrip("/")))))
    return refs


# ---------- 密码（只经过 macOS Keychain） ----------

def account(cfg):
    return "%s@%s:%s" % (cfg["user"], cfg["host"], cfg["port"])


def store_password(cfg):
    # -w 放在最后且不带值：由 security 直接提示输入，密码不经过本脚本和命令行参数。
    code = subprocess.call(["/usr/bin/security", "add-generic-password", "-U",
                            "-s", KEYCHAIN_SERVICE, "-a", account(cfg), "-w"])
    if code:
        raise DeployError("密码没有保存成功（两次输入可能不一致）。请重新运行 setup。")


def load_password(cfg):
    proc = subprocess.run(["/usr/bin/security", "find-generic-password",
                           "-s", KEYCHAIN_SERVICE, "-a", account(cfg), "-w"],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if proc.returncode:
        raise DeployError("无法从 Keychain 读取密码。请运行 setup；如果由 Agent 运行，需要允许它在沙箱外执行。")
    return proc.stdout.decode("utf-8").rstrip("\n")


# ---------- FTPS ----------

def tls_context(verify):
    """verify="ca"：校验证书链和主机名；"pin"：由 Client.check_pin 比对已确认的证书指纹。"""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # 默认校验证书链和主机名
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2  # 数据连接需要复用会话
    if verify == "ca":
        ctx.load_verify_locations(cafile=CA_FILE)
    else:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


class Client(ftplib.FTP_TLS):
    """控制连接统一用 latin-1 透传字节，文件名编码由 wire() 单独处理。"""

    encoding = "latin-1"
    pin = None
    plain = False  # 仅在 setup 中同意使用普通 FTP 后为 True
    name_encoding = None

    def check_pin(self, sock):
        if self.pin and sha256(sock.getpeercert(True)) != self.pin:
            raise DeployError("服务器证书与首次确认的不一致，已停止，未发送密码。请先向服务商核实。")

    def makepasv(self):
        if self.af == socket.AF_INET6:
            return super().makepasv()
        # 老服务器常返回内网 IP，始终使用控制连接的地址。
        return self.sock.getpeername()[0], ftplib.parse227(self.sendcmd("PASV"))[1]

    def ntransfercmd(self, cmd, rest=None):
        if self.plain:
            return ftplib.FTP.ntransfercmd(self, cmd, rest)
        if not (self._prot_p and isinstance(self.sock, ssl.SSLSocket)):
            raise DeployError("连接没有加密，已拒绝传输。")
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        try:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
            self.check_pin(conn)
        except BaseException:
            conn.close()
            raise
        return conn, size

    def wire(self, path):
        if path.isascii():
            return path
        if not self.name_encoding:
            raise DeployError("还不确定服务器的中文文件名编码，不能处理：%s" % path)
        return path.encode(self.name_encoding).decode("latin-1")

    def transfer(self, cmd, data=None):
        conn = self.transfercmd(cmd)
        try:
            chunks = []
            if data is None:
                while True:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
            else:
                conn.sendall(data)
            try:
                if not self.plain:
                    conn.unwrap()
            except OSError:
                pass  # 老服务器常不规范关闭 TLS；内容由回读比对保证
        finally:
            conn.close()
        self.voidresp()
        return b"".join(chunks)

    def raw_names(self, directory):
        """目录中的文件名（latin-1 透传）；目录不存在时返回 None。"""
        try:
            self.cwd(self.wire(directory))
        except ftplib.error_perm:
            return None
        self.voidcmd("TYPE A")
        try:
            data = self.transfer("NLST")
        except (ftplib.error_perm, ftplib.error_temp) as exc:
            if str(exc)[:3] in ("550", "450"):  # 不少服务器用它表示空目录
                return []
            raise
        lines = data.decode("latin-1").replace("\r\n", "\n").split("\n")
        # 不按反斜杠拆分：GBK 汉字的第二个字节可能就是反斜杠。
        return [x.rsplit("/", 1)[-1] for x in lines if x and x not in (".", "..")]

    def names(self, directory):
        raw = self.raw_names(directory)
        if raw is None:
            return None
        return [nfc(x.encode("latin-1").decode(self.name_encoding or "ascii", "replace")) for x in raw]

    def read(self, path):
        """文件内容；文件不存在或不可读时返回 None。"""
        self.voidcmd("TYPE I")
        try:
            return self.transfer("RETR " + self.wire(path))
        except ftplib.error_perm as exc:
            if str(exc)[:3] == "550":
                return None
            raise

    def write(self, path, data):
        self.voidcmd("TYPE I")
        self.transfer("STOR " + self.wire(path), data)


def secure(host, port, verify, pin=None):
    """建立加密的控制连接，尚未登录。任何失败都直接抛出错误，不会退回普通 FTP。"""
    ftp = Client(context=tls_context(verify), timeout=TIMEOUT)
    ftp.pin = pin
    try:
        ftp.connect(host, port)
        try:
            ftp.auth()
        except ftplib.error_perm as exc:
            raise TLSRefused("%s（%s）拒绝了加密连接，%s。已停止，未发送密码。"
                              % (host, ftp.sock.getpeername()[0], describe(exc)))
        except ssl.SSLCertVerificationError:
            raise
        except (OSError, EOFError, ftplib.Error) as exc:
            raise DeployError("加密连接没有建立成功，TLS 握手失败（%s）。已停止，未发送密码。" % describe(exc))
        ftp.check_pin(ftp.sock)
        return ftp
    except BaseException:
        ftp.close()
        raise


def open_plain(host, port):
    """普通 FTP 的控制连接，尚未登录。每次先确认服务器仍然不支持加密。"""
    ftp = Client(timeout=TIMEOUT)
    ftp.plain = True
    try:
        ftp.connect(host, port)
        try:
            ftp.voidcmd("AUTH TLS")
        except ftplib.error_perm:
            return ftp
        raise DeployError("服务器现在支持加密了，已停止，未发送密码。请重新运行 setup 切换到加密连接。")
    except BaseException:
        ftp.close()
        raise


def open_control(cfg):
    if cfg.get("protocol") == "ftp" and cfg.get("plain_ftp_host") == cfg["host"]:
        return open_plain(cfg["host"], cfg["port"])
    verify, pin = cfg.get("verify"), cfg.get("fingerprint")
    if cfg.get("protocol") != "ftps" or not (verify == "ca" or verify == "pin" and pin):
        raise DeployError("配置既不是经过证书验证的 FTPS，也没有同意过对这台服务器使用普通 FTP，已停止。请重新运行 setup。")
    try:
        return secure(cfg["host"], cfg["port"], verify, pin)
    except ssl.SSLCertVerificationError as exc:
        raise DeployError("服务器证书验证失败（%s）。已停止，未发送密码。" % exc.verify_message)


def connect(cfg):
    ftp = open_control(cfg)
    ftp.name_encoding = cfg.get("encoding")
    try:
        password = load_password(cfg)
        try:
            ftp.login(cfg["user"].encode("utf-8").decode("latin-1"),
                      password.encode("utf-8").decode("latin-1"), secure=not ftp.plain)
        except ftplib.Error as exc:
            # 不转述服务器原文，避免其中带有登录信息。
            raise DeployError("登录失败（代码 %s）。请检查用户名和密码后重新运行 setup。" % str(exc)[:3])
        try:
            if not ftp.plain:
                ftp.prot_p()
        except ftplib.Error as exc:
            raise DeployError("服务器不支持加密文件传输（PROT P），%s。已停止。" % describe(exc))
        return ftp
    except BaseException:
        ftp.close()
        raise


def close(ftp):
    try:
        ftp.quit()
    except (OSError, EOFError, ftplib.Error):
        ftp.close()


def probe(host, port):
    """测试加密连接并检查证书，不发送用户名和密码。不支持加密时抛出错误。"""
    try:
        with socket.create_connection((host, port), timeout=TIMEOUT) as s:
            first = s.recv(256)
    except OSError as exc:
        raise DeployError("连不上 %s:%s（%s）。请检查地址和端口。" % (host, port, describe(exc)))
    if not first.startswith(b"220"):
        raise DeployError("%s:%s 不是 FTP 服务。请检查地址和端口。" % (host, port))
    found, reason = {"protocol": "ftps", "verify": "ca"}, None
    try:
        ftp = secure(host, port, "ca")
    except ssl.SSLCertVerificationError as exc:
        found["verify"], reason = "pin", exc.verify_message
        ftp = secure(host, port, "pin")  # 只为取得证书指纹，由用户确认后才会登录
        found["fingerprint"] = sha256(ftp.sock.getpeercert(True))
    close(ftp)
    return found, reason


def detect_encoding(ftp, remote_dir):
    """用 images/ 下已有的中文文件名判断编码；无法判断时返回 None。"""
    raw = ftp.raw_names(posixpath.join(remote_dir, "images")) or []
    raw = [x.encode("latin-1") for x in raw if not x.isascii()]
    local = {p.split("/")[1] for p in tracked_files() if p.startswith("images/")}
    scores = {}
    for enc in ("utf-8", "gbk"):
        scores[enc] = sum(nfc(x.decode(enc, "replace")) in local for x in raw)
    best = max(scores, key=scores.get)
    return best if scores[best] else None


def find_site_dirs(ftp):
    """只读查找含 index.html 的目录，最多向下两层。"""
    start = ftp.pwd()
    queue, seen, hits = [(start, 0)], set(), []
    while queue and len(seen) < 60:
        directory, depth = queue.pop(0)
        if directory in seen:
            continue
        seen.add(directory)
        names = ftp.raw_names(directory)
        if names is None:
            continue
        if "index.html" in {n.lower() for n in names}:
            hits.append(directory)
            continue
        if depth < 2:
            queue += [(posixpath.join(directory, n), depth + 1)
                      for n in names if n.isascii() and "." not in n]
    return hits


# ---------- setup / check ----------

def ask(prompt, default=None):
    while True:
        try:
            value = input("%s%s：" % (prompt, "（直接回车 = %s）" % default if default else "")).strip()
            return value or default or ""
        except UnicodeDecodeError:  # 用退格键修改中文时，终端可能留下半个字符
            print("没有识别出输入，请再输入一次。")


def confirm(prompt):
    """必须明确回答；没看懂就再问，不默认同意也不直接退出。"""
    while True:
        answer = ask(prompt + " 同意输入 y，取消输入 n").strip("\"'“”‘’。.， ").lower()
        if answer in ("y", "yes", "同意", "是"):
            return
        if answer in ("n", "no", "不同意", "否", "取消"):
            raise DeployError("您选择了取消，没有保存任何内容。")
        print("没有识别出您的回答，请只输入一个字母 y 或 n，然后按回车。")


def cmd_setup(args):
    if not sys.stdin.isatty():
        raise DeployError("setup 需要由您本人在终端中运行。")
    old = load_json(home_path("config.json"), {})
    print("请打开 FileZilla 的“站点管理器”，照着填写。随时可按 Ctrl+C 退出。\n")
    host = re.sub(r"^\w+://", "", ask("服务器地址（主机）", args.host or old.get("host"))).strip("/")
    port = ask("端口", str(old.get("port", 21)))
    user = ask("用户名", args.user or old.get("user"))
    if not host or not user or not port.isdigit():
        raise DeployError("地址、端口或用户名没有填对，请重新运行 setup。")
    cfg = {"host": host, "port": int(port), "user": user,
           "url": ask("网站网址", old.get("url", DEFAULT_URL)).rstrip("/")}

    print("\n正在测试加密连接并检查证书（不发送密码）……")
    try:
        found, reason = probe(host, cfg["port"])
    except TLSRefused as exc:
        print(exc)
        print("这台服务器只能用普通 FTP：密码和文件在网络上不加密，与现在用 FileZilla 上传相同。")
        confirm("是否对这台服务器使用普通 FTP？")
        found, reason = {"protocol": "ftp", "plain_ftp_host": host}, None
    if found["protocol"] == "ftp":
        pass
    elif found["verify"] == "ca":
        print("加密连接正常，证书有效，且与服务器地址一致。")
    else:
        print("加密连接正常，但证书没有通过自动验证：%s" % reason)
        print("证书指纹 SHA-256：\n  %s" % ":".join(re.findall("..", found["fingerprint"].upper())))
        print("请与 FileZilla 证书窗口中的 SHA-256 指纹核对。完全一致才能信任；不确定就取消。")
        confirm("是否核对一致，以后只信任这个证书？")
    cfg.update(found)

    print("\n请输入密码（会提示输入两次，屏幕上不会显示任何字符，属正常现象）")
    store_password(cfg)

    print("\n正在登录并查找网站目录（只读）……")
    ftp = connect(cfg)
    try:
        hits = find_site_dirs(ftp)
        for i, directory in enumerate(hits, 1):
            print("  %d. %s" % (i, directory))
        choice = ask("输入网站目录的序号，或直接输入完整路径", "1" if len(hits) == 1 else None)
        if choice.isdigit() and 1 <= int(choice) <= len(hits):
            choice = hits[int(choice) - 1]
        if not choice.startswith("/") or ftp.raw_names(choice) is None:
            raise DeployError("目录不存在：%s" % choice)
        cfg["remote_dir"] = posixpath.normpath(choice)
        cfg["encoding"] = detect_encoding(ftp, cfg["remote_dir"])
    finally:
        close(ftp)
    save_json(home_path("config.json"), cfg)
    print("\n配置完成。协议 %s，目录 %s，中文文件名编码 %s。\n请告诉 Agent：“setup 完成了”。"
          % (cfg["protocol"].upper(), cfg["remote_dir"], cfg["encoding"] or "未能确定"))


def cmd_check(args):
    cfg = load_config()
    head = git("rev-parse", "HEAD").decode().strip()
    ftp = connect(cfg)
    try:
        names = ftp.names(cfg["remote_dir"])
        if names is None:
            raise DeployError("远程目录不存在：%s" % cfg["remote_dir"])
        print("连接正常。协议 %s，目录 %s，共 %d 项，中文文件名编码 %s。"
              % (cfg["protocol"].upper(), cfg["remote_dir"], len(names), cfg["encoding"] or "未能确定"))
        print("  " + "  ".join(sorted(names)))
        if not args.compare:
            return 0
        print("正在逐个比对线上文件与提交 %s（只读）……" % head[:7])
        same, different, missing = 0, [], []
        for path in sorted(filter(is_site_file, tracked_files())):
            remote = ftp.read(posixpath.join(cfg["remote_dir"], path))
            if remote is None:
                missing.append(path)
            elif remote == git_blob(head, path):
                same += 1
            else:
                different.append(path)
    finally:
        close(ftp)
    print("相同 %d，不同 %d，线上没有 %d" % (same, len(different), len(missing)))
    for label, items in (("不同", different), ("线上没有", missing)):
        for path in items:
            print("  [%s] %s" % (label, path))
    if not different and not missing:
        save_json(home_path("state.json"), {"commit": head})
        print("线上与当前提交一致，已记录为部署起点。")
    return 0


# ---------- plan / rollback ----------

def upload_order(path):
    ext = posixpath.splitext(path)[1].lower()
    rank = 2 if ext == ".html" else 1 if ext in (".css", ".js") else 0
    return rank, path == "index.html", path


def build_plan(cfg, ftp, sources, extra, force=False):
    """sources: [(path, 本地绝对路径, 上次版本的 sha256 或 None)]"""
    listings, entries, same, warnings, new_dirs = {}, [], [], [], []

    def listing(directory):
        if directory not in listings:
            listings[directory] = ftp.names(directory)
        return listings[directory]

    def exists(path):
        directory, name = posixpath.split(posixpath.join(cfg["remote_dir"], path))
        return name in (listing(directory) or [])

    for path, source, known in sorted(sources, key=lambda s: upload_order(s[0])):
        data = read_bytes(source)
        target = posixpath.join(cfg["remote_dir"], path)
        directory, name = posixpath.split(target)
        listed = listing(directory)
        if listed is None:
            missing = directory
            while missing != cfg["remote_dir"] and listing(missing) is None:
                if missing not in new_dirs:
                    new_dirs.append(missing)
                missing = posixpath.dirname(missing)
        for other in listed or []:
            if other != name and other.lower() == name.lower():
                raise DeployError("线上已有仅大小写不同的文件 %s，可能误覆盖，已停止：%s" % (other, target))
        remote = ftp.read(target)
        if remote is None and name in (listed or []):
            raise DeployError("线上文件存在但读不出来，无法备份，已停止：%s" % target)
        if remote == data and not force:
            same.append(path)
            continue
        if remote is not None and known and sha256(remote) != known:
            warnings.append("线上的 %s 与上次部署的版本不同，可能有人直接在服务器上改过" % path)
        entries.append({"path": path, "source": source, "target": target, "size": len(data),
                        "sha256": sha256(data), "action": "新增" if remote is None else "覆盖",
                        "remote_sha256": None if remote is None else sha256(remote)})

    included = {s[0] for s in sources}
    for entry in entries:
        for ref in sorted(local_refs(entry["path"], read_bytes(entry["source"])) - included):
            if exists(ref):
                continue
            message = "%s 引用的 %s 线上没有，也不在本次计划中" % (entry["path"], ref)
            if ref.endswith(".html"):
                warnings.append(message)
            else:
                raise DeployError(message + "。请把它一起加入 plan。")

    plan = dict(extra, files=entries, new_dirs=sorted(new_dirs, key=len), target=account(cfg), used=False)
    plan["id"] = new_id("p", json.dumps(entries))
    return plan, same, warnings


def show_plan(plan, same, warnings):
    if plan["new_dirs"]:
        print("将新建远程目录：")
        for directory in plan["new_dirs"]:
            print("  " + directory)
    print("待上传 %d 个文件：" % len(plan["files"]))
    for e in plan["files"]:
        print("  [%s] %s（%.1f KB）\n         -> %s" % (e["action"], e["path"], e["size"] / 1024, e["target"]))
    if same:
        print("线上内容已相同，跳过 %d 个：%s" % (len(same), "、".join(same)))
    for text in warnings:
        print("注意：" + text)


def finish_plan(plan, same, warnings):
    show_plan(plan, same, warnings)
    if not plan["files"]:
        print("没有需要上传的文件。")
        return 0
    save_json(home_path("plans", plan["id"] + ".json"), plan)
    print("\n以上只是预览，尚未上传。网站负责人确认后运行：\n  python3 scripts/deploy.py apply %s" % plan["id"])
    return 0


def cmd_plan(args):
    cfg = load_config()
    state = load_json(home_path("state.json"), {})
    base = args.since or state.get("commit")
    if base:
        base = git("rev-parse", "--verify", base + "^{commit}").decode().strip()
    head = git("rev-parse", "HEAD").decode().strip()
    tracked, dirty = tracked_files(), dirty_files()

    if args.files:
        paths = []
        for name in args.files:
            path = nfc(os.path.relpath(os.path.abspath(name), REPO)).replace(os.sep, "/")
            if not is_site_file(path):
                raise DeployError("不是允许部署的网站文件：%s" % name)
            if path not in paths:
                paths.append(path)
        blocked = [p for p in paths if p in dirty or p not in tracked]
    else:
        if not base:
            raise DeployError("还没有部署起点。请先运行 check --compare，或指定文件，或使用 --since 提交号。")
        changed = split_z(git("diff", "--name-only", "-z", "--no-renames", "--diff-filter=d", base, head))
        removed = split_z(git("diff", "--name-only", "-z", "--no-renames", "--diff-filter=D", base, head))
        paths = [p for p in changed if is_site_file(p)]
        blocked = [p for p in dirty if is_site_file(p)]
        for path in filter(is_site_file, removed):
            print("注意：%s 本地已删除，线上文件保持不动" % path)
    if blocked:
        raise DeployError("以下文件还没有提交到 Git，请先提交（被忽略的 PNG 用 git add -f）：\n  "
                          + "\n  ".join(sorted(blocked)))

    sources = []
    for path in paths:
        source = os.path.join(REPO, *path.split("/"))
        if os.path.islink(source) or not os.path.isfile(source):
            raise DeployError("不是普通文件：%s" % path)
        absent = sorted(r for r in local_refs(path, read_bytes(source)) if r not in tracked)
        if absent:
            raise DeployError("%s 引用了本地没有或未纳入 Git 的文件（注意大小写）：\n  %s" % (path, "\n  ".join(absent)))
        old = git_blob(base, path) if base else None
        sources.append((path, source, None if old is None else sha256(old)))

    commit = None if args.files else head
    ftp = connect(cfg)
    try:
        plan, same, warnings = build_plan(cfg, ftp, sources, {"kind": "deploy", "commit": commit}, args.force)
    finally:
        close(ftp)
    if commit and not plan["files"]:
        save_json(home_path("state.json"), {"commit": commit})
    return finish_plan(plan, same, warnings)


def cmd_rollback(args):
    cfg = load_config()
    manifest = load_record("backup", args.backup_id)
    if manifest["target"] != account(cfg):
        raise DeployError("这个备份属于另一台服务器。")
    sources = [(e["path"], home_path("backups", manifest["id"], "files", *e["path"].split("/")), e["sha256"])
               for e in manifest["files"] if e["action"] == "覆盖"]
    for path, source, _ in sources:
        entry = next(e for e in manifest["files"] if e["path"] == path)
        if not os.path.exists(source) or sha256(read_bytes(source)) != entry["remote_sha256"]:
            raise DeployError("备份文件缺失或损坏：%s" % path)
    added = [e["path"] for e in manifest["files"] if e["action"] == "新增"]
    ftp = connect(cfg)
    try:
        plan, same, warnings = build_plan(cfg, ftp, sources, {
            "kind": "rollback", "commit": manifest["previous_commit"], "of": manifest["id"]}, args.force)
    finally:
        close(ftp)
    if added:
        warnings.append("那次新增的文件会留在服务器上，由您决定是否处理：" + "、".join(added))
    return finish_plan(plan, same, warnings)


# ---------- apply / verify ----------

def cmd_apply(args):
    cfg = load_config()
    plan = load_record("plan", args.plan_id)
    if plan["used"]:
        raise DeployError("这个计划已经执行过，请重新生成。")
    if plan["target"] != account(cfg):
        raise DeployError("服务器配置已改变，请重新生成计划。")
    contents = {}
    for e in plan["files"]:
        expected = posixpath.join(cfg["remote_dir"], e["path"])
        if not is_site_file(e["path"]) or e["target"] != expected:
            raise DeployError("计划中的路径不正确，请重新生成计划。")
        data = read_bytes(e["source"]) if os.path.isfile(e["source"]) else b""
        if sha256(data) != e["sha256"]:
            raise DeployError("预览之后文件有改动，请重新生成计划：%s" % e["path"])
        contents[e["path"]] = data

    state = load_json(home_path("state.json"), {})
    ident = new_id("b", plan["id"])
    manifest_path = home_path("backups", ident, "manifest.json")
    manifest = {"id": ident, "plan": plan["id"], "kind": plan["kind"], "target": plan["target"],
                "previous_commit": state.get("commit"), "status": "备份中",
                "files": [dict(e, uploaded=False) for e in plan["files"]]}
    current = None
    ftp = connect(cfg)
    try:
        for e in manifest["files"]:
            remote = ftp.read(e["target"])
            if (None if remote is None else sha256(remote)) != e["remote_sha256"]:
                raise DeployError("预览之后线上文件有变化，请重新生成计划：%s" % e["path"])
            if remote is not None:
                write_private(home_path("backups", ident, "files", *e["path"].split("/")), remote)
        manifest["status"] = "上传中"
        save_json(manifest_path, manifest)
        plan["used"] = True
        save_json(home_path("plans", plan["id"] + ".json"), plan)
        print("已备份 %d 个线上文件，备份编号 %s"
              % (sum(e["action"] == "覆盖" for e in manifest["files"]), ident))

        for directory in plan["new_dirs"]:
            if ftp.names(directory) is None:
                ftp.mkd(ftp.wire(directory))
        for e in manifest["files"]:
            current = e["path"]
            ftp.write(e["target"], contents[current])
            if ftp.read(e["target"]) != contents[current]:
                raise DeployError("上传后回读内容不一致")
            e["uploaded"] = True
            save_json(manifest_path, manifest)
            print("  已上传并校验：%s" % current)
            current = None
    except (Exception, KeyboardInterrupt) as exc:
        if manifest["status"] == "备份中":
            raise DeployError("上传前出错，线上文件没有任何改动。原因：%s" % describe(exc))
        manifest["status"] = "上传失败"
        save_json(manifest_path, manifest)
        done = [e["path"] for e in manifest["files"] if e["uploaded"]]
        todo = [e["path"] for e in manifest["files"] if not e["uploaded"] and e["path"] != current]
        raise DeployError("上传中断。原因：%s\n  已完成：%s\n  可能不完整：%s\n  未上传：%s\n恢复方法：\n  "
                          "python3 scripts/deploy.py rollback %s"
                          % (describe(exc), "、".join(done) or "无", current or "无", "、".join(todo) or "无", ident))
    finally:
        close(ftp)

    manifest["status"] = "已上传"
    save_json(manifest_path, manifest)
    if plan["kind"] == "rollback" or plan["commit"]:
        save_json(home_path("state.json"), {"commit": plan["commit"]} if plan["commit"] else {})
    print("上传完成，开始线上验证……")
    return verify(cfg, manifest)


def fetch(url):
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "body")
        proc = subprocess.run(["/usr/bin/curl", "-gsSL", "--max-time", "60", "-H", "Cache-Control: no-cache",
                               "-o", out, "-w", "%{http_code} %{content_type}", url],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if proc.returncode:
            return 0, "", b"", proc.stderr.decode("utf-8", "replace").strip()
        code, _, ctype = proc.stdout.decode("latin-1").partition(" ")
        return int(code), ctype, read_bytes(out) if os.path.exists(out) else b"", ""


def page_url(cfg, path):
    return cfg["url"] + "/" + urllib.parse.quote(path)


def check_url(cfg, path, expected=None):
    """返回问题描述；正常时返回 None。"""
    problem = None
    for attempt in range(3):
        if attempt:
            time.sleep(RETRY_WAIT)
        code, ctype, body, error = fetch(page_url(cfg, path))
        if code != 200:
            problem = error or "HTTP %s" % code
        elif posixpath.splitext(path)[1].lower() in IMAGE_EXTS and not ctype.startswith("image/"):
            problem = "返回的不是图片（%s）" % (ctype or "无类型")
        elif expected and sha256(body) != expected:
            problem = "线上内容与上传的不一致（可能是缓存，或远程目录不对）"
        else:
            return None
    return problem


def verify(cfg, manifest):
    problems, checked, pages = [], set(), []
    for e in manifest["files"]:
        checked.add(e["path"])
        problem = check_url(cfg, e["path"], e["sha256"])
        if problem:
            problems.append("%s：%s" % (e["path"], problem))
        if e["path"].endswith(".html"):
            pages.append(e["path"])
    for e in manifest["files"]:
        data = read_bytes(e["source"]) if os.path.isfile(e["source"]) else b""
        if sha256(data) != e["sha256"]:
            continue
        for ref in sorted(local_refs(e["path"], data)):
            if ref in checked or ref.endswith(".html"):
                continue
            checked.add(ref)
            problem = check_url(cfg, ref)
            if problem:
                problems.append("%s（被 %s 引用）：%s" % (ref, e["path"], problem))
    if problems:
        print("线上验证失败：\n  " + "\n  ".join(problems))
        print("如需恢复到上传前：\n  python3 scripts/deploy.py rollback %s" % manifest["id"])
        return 1
    print("线上验证通过，共检查 %d 个文件。备份编号 %s" % (len(checked), manifest["id"]))
    if pages:
        print("请用浏览器截图检查（桌面和手机尺寸）：")
        for path in pages:
            print("  " + page_url(cfg, path))
    return 0


def cmd_verify(args):
    cfg = load_config()
    ident = args.backup_id
    if not ident:
        root = home_path("backups", "x")
        done = sorted(d for d in os.listdir(os.path.dirname(root))
                      if os.path.exists(home_path("backups", d, "manifest.json")))
        if not done:
            raise DeployError("还没有部署记录。")
        ident = done[-1]
    return verify(cfg, load_record("backup", ident))


# ---------- 入口 ----------

def describe(exc):
    if isinstance(exc, KeyboardInterrupt):
        return "用户中断"
    if isinstance(exc, DeployError):
        return str(exc)
    if isinstance(exc, ftplib.Error):
        raw = str(exc).encode("latin-1", "replace")
        try:
            return "服务器返回 " + raw.decode("utf-8")
        except UnicodeDecodeError:
            return "服务器返回 " + raw.decode("gbk", "replace")
    return "%s %s" % (type(exc).__name__, exc)


def main(argv=None):
    parser = argparse.ArgumentParser(description="公司网站部署脚本，说明见 scripts/DEPLOY.md")
    sub = parser.add_subparsers(dest="command")
    sub.required = True
    p = sub.add_parser("setup", help="一次性配置（由本人在终端运行）")
    p.add_argument("--host", help="预填服务器地址")
    p.add_argument("--user", help="预填用户名（不要在命令行中写密码）")
    p.set_defaults(func=cmd_setup)
    p = sub.add_parser("check", help="只读测试连接")
    p.add_argument("--compare", action="store_true", help="逐个比对线上文件与当前提交")
    p.set_defaults(func=cmd_check)
    p = sub.add_parser("plan", help="预览（Dry Run），不上传")
    p.add_argument("files", nargs="*", help="只部署这些文件；省略则取上次部署以来的变化")
    p.add_argument("--since", help="改用指定提交作为起点")
    p.add_argument("--force", action="store_true", help="内容相同也上传，用于试传演练")
    p.set_defaults(func=cmd_plan)
    p = sub.add_parser("apply", help="执行已确认的计划")
    p.add_argument("plan_id")
    p.set_defaults(func=cmd_apply)
    p = sub.add_parser("verify", help="检查线上网站，默认检查最近一次部署")
    p.add_argument("backup_id", nargs="?")
    p.set_defaults(func=cmd_verify)
    p = sub.add_parser("rollback", help="生成恢复备份的计划，不直接上传")
    p.add_argument("backup_id")
    p.add_argument("--force", action="store_true", help="内容相同也恢复，用于演练")
    p.set_defaults(func=cmd_rollback)
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
        sys.stderr.reconfigure(encoding="utf-8")
    try:
        with open(home_path("lock"), "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise DeployError("另一个部署命令正在运行。")
            return args.func(args) or 0
    except (DeployError, OSError, EOFError, ftplib.Error, KeyboardInterrupt) as exc:
        print("错误：" + describe(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
