# -*- coding: utf-8 -*-
"""
VPet（虚拟桌宠模拟器）存档读写核心库。

存档格式：LinePutScript（LPS）文本，逐行 "name#info:|sub#info:|..."，行间用 \n 分隔。
数值型属性（money/exp/strength/...）以 1e9 定点整数存放（FInt64）。
存档末尾有 `hash#<int64>:|ver#2:|`，校验方式见 LinePutScript.Sub.GetHashCode：
    hash = BitConverter.ToInt64(SHA512(UTF8(存档文本去掉 hash 行)), 0)
即 SHA512 前 8 字节按小端解释为有符号 64 位整数（与 VPet 源码 GameSave_v2.ToLPS 一致）。
只要重算并写回正确的 hash，游戏就不会把存档标记为“被修改”。

本模块的解析/序列化是“字符串级”的：未修改的存档可以逐字节还原，
因此对原始存档做回环测试时 hash 完全一致（见 test_lps.py）。
"""

import hashlib
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from datetime import datetime

SCALE = 1_000_000_000
GAME_EXE = "VPet-Simulator.Windows.exe"
SAVE_DIR_NAME = "Saves"
APP_ID = "1920960"


# --------------------------------------------------------------------------
# LPS 文本结构
# --------------------------------------------------------------------------
class LpsLine:
    """一行 LPS：name[#info]:| sub#info:| ...|<tail>"""

    __slots__ = ("name", "info", "subs", "tail")

    def __init__(self, name="", info="", subs=None, tail=""):
        self.name = name
        self.info = info
        self.subs = subs if subs is not None else []  # list[[name, info]]
        self.tail = tail

    # ---- sub 操作 ----
    def find(self, sub_name):
        for s in self.subs:
            if s[0] == sub_name:
                return s
        return None

    def get(self, sub_name, default=""):
        s = self.find(sub_name)
        return s[1] if s else default

    def set(self, sub_name, info):
        s = self.find(sub_name)
        if s is None:
            self.subs.append([sub_name, info])
        else:
            s[1] = info

    def remove(self, sub_name):
        before = len(self.subs)
        self.subs = [s for s in self.subs if s[0] != sub_name]
        return len(self.subs) != before

    # ---- 序列化 ----
    @staticmethod
    def _elem(name, info):
        return (name + "#" + info + ":|") if info != "" else (name + ":|")

    def to_text(self):
        out = self._elem(self.name, self.info)
        for s in self.subs:
            out += self._elem(s[0], s[1])
        return out + self.tail

    def copy(self):
        return LpsLine(self.name, self.info, [list(s) for s in self.subs], self.tail)

    def __repr__(self):
        return "LpsLine(%r, %r, %d subs)" % (self.name, self.info, len(self.subs))


def _parse_line(text):
    # 行尾可能是 "" / "\r" / 注释文本，用 ':|' 切分后最后一段就是尾部
    parts = text.split(":|")
    tail = parts.pop()
    head = parts[0] if parts else ""
    name, _, info = head.partition("#")
    line = LpsLine(name, info, tail=tail)
    for p in parts[1:]:
        n, _, i = p.partition("#")
        line.subs.append([n, i])
    return line


class Lps:
    def __init__(self, lines=None):
        self.lines = lines if lines is not None else []

    @classmethod
    def parse(cls, text):
        # 统一去掉结尾换行后再切分，避免产生空行；保留原始换行风格在 to_text 中还原
        raw = text
        self = cls()
        self._crlf = "\r\n" in raw
        norm = raw.replace("\r\n", "\n")
        if norm.endswith("\n"):
            self._trailing_nl = True
            norm = norm[:-1]
        else:
            self._trailing_nl = False
        for p in norm.split("\n"):
            self.lines.append(_parse_line(p))
        return self

    def to_text(self):
        nl = "\r\n" if getattr(self, "_crlf", False) else "\n"
        t = nl.join(l.to_text() for l in self.lines)
        if getattr(self, "_trailing_nl", False):
            t += nl
        return t

    def find(self, name):
        for l in self.lines:
            if l.name == name:
                return l
        return None

    def remove(self, name):
        n = len(self.lines)
        self.lines = [l for l in self.lines if l.name != name]
        return len(self.lines) != n

    def copy(self):
        c = Lps([l.copy() for l in self.lines])
        c._crlf = getattr(self, "_crlf", False)
        c._trailing_nl = getattr(self, "_trailing_nl", False)
        return c

    def __iter__(self):
        return iter(self.lines)


# --------------------------------------------------------------------------
# hash
# --------------------------------------------------------------------------
def sub_hash(text):
    """LinePutScript Sub.GetHashCode(string)：SHA512 前 8 字节小端 int64。"""
    digest = hashlib.sha512(text.encode("utf-8")).digest()
    return struct.unpack("<q", digest[:8])[0]


# --------------------------------------------------------------------------
# 数值换算
# --------------------------------------------------------------------------
def fixed_to_float(s):
    return int(s) / SCALE


def float_to_fixed(v):
    return str(int(round(float(v) * SCALE)))


def _num(x):
    """把界面输入的浮点数规范成 LPS 里那种简洁写法（190 -> "190"）。"""
    if float(x) == int(x):
        return str(int(x))
    return repr(float(x))


# --------------------------------------------------------------------------
# 存档对象
# --------------------------------------------------------------------------
class SaveError(Exception):
    pass


class VPetSave:
    """一份存档：负责字段读写、hash 计算与落盘。"""

    def __init__(self, path=None, text=None):
        self.path = path
        if text is None:
            if path is None:
                raise SaveError("需要 path 或 text")
            with open(path, "rb") as f:
                b = f.read()
            if b.startswith(b"\xef\xbb\xbf"):
                b = b[3:]
            text = b.decode("utf-8")
        self.text = text
        self.lps = Lps.parse(text)
        self.vpet = self.lps.find("vpet")
        if self.vpet is None:
            raise SaveError("不是有效的 VPet 存档：缺少 vpet 行")

    # ---- 基本信息 ----
    @property
    def pet_name(self):
        return self.vpet.get("name")

    @property
    def host_name(self):
        return self.vpet.get("hostname")

    # ---- 原始字段 ----
    def raw(self, name, default=""):
        return self.vpet.get(name, default)

    def raw_float(self, name, default=0.0):
        v = self.vpet.get(name)
        if not v:
            return default
        try:
            return fixed_to_float(v)
        except (TypeError, ValueError):
            try:
                return float(v)
            except ValueError:
                return default

    def set_fixed(self, name, value):
        self.vpet.set(name, float_to_fixed(value))

    def set_int(self, name, value):
        self.vpet.set(name, str(int(value)))

    def set_num(self, name, value):
        self.vpet.set(name, _num(value))

    # ---- 游戏公式（与 GameSave_VPet 源码保持一致）----
    @property
    def level(self):
        return int(self.raw("Level", "1") or 1)

    @property
    def level_max(self):
        return int(self.raw("LevelMax", "0") or 0)

    def level_need(self, level=None):
        return 200 * (self.level if level is None else level) - 100

    def strength_max(self, level=None):
        lv = self.level if level is None else level
        return max(1, 100 + int((lv * (1 + self.level_max)) ** 0.75 * 4))

    def feeling_max(self, level=None):
        lv = self.level if level is None else level
        return max(1, 100 + int((lv * (1 + self.level_max)) ** 0.75 * 2))

    @property
    def likability_max(self):
        # 注意：LikabilityMax 是普通 double（存 "190"），不是 1e9 定点
        v = self.raw("LikabilityMax", "")
        try:
            return float(v) if v not in ("", None) else 100.0
        except (TypeError, ValueError):
            return 100.0

    @likability_max.setter
    def likability_max(self, value):
        self.set_num("LikabilityMax", value)

    # ---- hash ----
    def compute_hash(self, lps=None):
        l = (lps or self.lps).copy()
        l.remove("hash")
        return sub_hash(l.to_text())

    def stored_hash(self):
        h = self.lps.find("hash")
        if h is None:
            return None
        try:
            return int(h.info)
        except ValueError:
            return None

    def stored_ver(self):
        h = self.lps.find("hash")
        return h.get("ver") if h else None

    def hash_ok(self):
        sh = self.stored_hash()
        return sh is not None and self.stored_hash() == self.compute_hash()

    # ---- 写回 ----
    def refresh_hash(self):
        """重算并写回 hash 行（ver = 2）。"""
        new_hash = self.compute_hash()
        self.lps.remove("hash")
        line = LpsLine("hash", str(new_hash), [["ver", "2"]])
        self.lps.lines.append(line)
        self.text = self.lps.to_text()
        return new_hash

    def to_bytes(self):
        return self.text.encode("utf-8")

    def save(self, path=None, backup_dir=None):
        target = path or self.path
        if target is None:
            raise SaveError("没有目标路径")
        self.refresh_hash()
        if backup_dir and os.path.exists(target):
            os.makedirs(backup_dir, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            base = os.path.splitext(os.path.basename(target))[0]
            shutil.copy2(target, os.path.join(backup_dir, "%s_%s.bak.lps" % (base, stamp)))
        # 原子写：先写临时文件再替换
        d = os.path.dirname(os.path.abspath(target))
        fd, tmp = tempfile.mkstemp(suffix=".tmp", dir=d)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(self.to_bytes())
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        return target


# --------------------------------------------------------------------------
# 批量修改
# --------------------------------------------------------------------------
def apply_values(s, money=None, level=None, exp=None, strength=None,
                 strength_food=None, strength_drink=None, feeling=None,
                 health=None, likability=None, name=None, host=None,
                 likability_max=None):
    """把界面上的值写进存档对象 s（不落盘）。返回 (等级, 经验, 等级提升次数)。"""
    old_level = s.level
    old_lik_max = s.likability_max
    if name:
        s.vpet.set("name", str(name))
    if host:
        s.vpet.set("hostname", str(host))
    if level is None:
        level = old_level
    if exp is None:
        exp = s.raw_float("exp")
    exp = max(0.0, float(exp))
    level = max(1, int(level))

    # 经验溢出时自动升级（与游戏 Exp setter 行为一致）
    need = 200 * level - 100
    ups = 0
    while exp >= need and ups < 100000:
        exp -= need
        level += 1
        ups += 1
        need = 200 * level - 100

    if level != old_level:
        s.set_int("Level", level)
        s.set_num("LikabilityMax", old_lik_max + 10 * (level - old_level))
    if likability_max is not None:
        s.set_num("LikabilityMax", float(likability_max))
    s.set_fixed("exp", exp)

    if money is not None:
        s.set_fixed("money", max(0.0, float(money)))
    for name, value in (
        ("strength", strength),
        ("strengthFood", strength_food),
        ("strengthDrink", strength_drink),
        ("feeling", feeling),
        ("health", health),
        ("likability", likability),
    ):
        if value is not None:
            s.set_fixed(name, min(max(0.0, float(value)), 1e6))

    s.refresh_hash()
    return level, exp, ups


# --------------------------------------------------------------------------
# 环境探测
# --------------------------------------------------------------------------
def _vdf_paths(text):
    return re.findall(r'"path"\s+"([^"]+)"', text)


def find_game_dir():
    """依次用 Steam 库配置、注册表、常见路径探测游戏安装目录。"""
    steam_roots = []

    def add_root(p):
        if p and os.path.isdir(p) and p not in steam_roots:
            steam_roots.append(p)

    add_root(os.environ.get("ProgramFiles(x86)", "") + r"\Steam")
    add_root(os.environ.get("ProgramFiles", "") + r"\Steam")
    add_root(r"C:\Steam")
    add_root(r"D:\Steam")
    add_root(r"E:\Steam")
    add_root(r"F:\Steam")

    # 注册表里的 Steam 安装路径
    try:
        import winreg
        for hive, key in (
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam"),
        ):
            try:
                with winreg.OpenKey(hive, key) as k:
                    for name in ("SteamPath", "InstallPath"):
                        try:
                            v = winreg.QueryValueEx(k, name)[0]
                            add_root(v)
                        except OSError:
                            pass
            except OSError:
                pass
    except Exception:
        pass

    candidates = []
    for root in steam_roots:
        candidates.append(os.path.join(root, "steamapps", "common", "VPet"))
        vdf = os.path.join(root, "steamapps", "libraryfolders.vdf")
        if os.path.isfile(vdf):
            try:
                with open(vdf, "r", encoding="utf-8", errors="ignore") as f:
                    for lib in _vdf_paths(f.read()):
                        candidates.append(os.path.join(lib.replace("\\\\", "\\"),
                                                       "steamapps", "common", "VPet"))
            except OSError:
                pass

    # 注册表卸载/安装信息
    try:
        import winreg
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for key in (
                r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Steam App " + APP_ID,
                r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\Steam App " + APP_ID,
            ):
                try:
                    with winreg.OpenKey(hive, key) as k:
                        loc = winreg.QueryValueEx(k, "InstallLocation")[0]
                        candidates.append(loc)
                except OSError:
                    pass
    except Exception:
        pass

    # 排序：优先“有 exe + 有 Saves”的目录（老版本残留目录常常只剩存档没有 exe）
    best = None
    best_score = -1
    for c in candidates:
        if not c or not os.path.isdir(c):
            continue
        has_exe = os.path.isfile(os.path.join(c, GAME_EXE))
        has_saves = os.path.isdir(os.path.join(c, SAVE_DIR_NAME))
        score = (2 if (has_exe and has_saves) else 1 if has_saves else 0 if has_exe else -1)
        if score > best_score:
            best, best_score = c, score
    if best is not None:
        return os.path.abspath(best)
    return None


def saves_dir(game_dir):
    return os.path.join(game_dir, SAVE_DIR_NAME)


def list_saves(game_dir):
    d = os.path.join(game_dir, SAVE_DIR_NAME)
    if not os.path.isdir(d):
        return []
    out = []
    for n in os.listdir(d):
        if n.lower().endswith(".lps"):
            p = os.path.join(d, n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            out.append((st.st_mtime, p, n))
    out.sort(key=lambda x: x[0], reverse=True)
    return out


def latest_save(game_dir):
    s = list_saves(game_dir)
    return s[0][1] if s else None


def game_running():
    """返回 (是否运行, 进程 pid 列表)。"""
    try:
        import vpet_mem as vm
        pid = vm.find_pid()
        if pid:
            return True, [pid]
        return False, []
    except Exception:
        pass
    try:
        CREATE_NO_WINDOW = 0x08000000
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq " + GAME_EXE, "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=10,
            creationflags=CREATE_NO_WINDOW,
        ).stdout
    except Exception:
        return False, []
    pids = []
    for line in out.splitlines():
        line = line.strip()
        if line.startswith('"'):
            parts = [p.strip('"') for p in line.split('","')]
            if len(parts) >= 2 and parts[0].lower() == GAME_EXE.lower():
                try:
                    pids.append(int(parts[1]))
                except ValueError:
                    pass
    return bool(pids), pids


def kill_game():
    try:
        CREATE_NO_WINDOW = 0x08000000
        subprocess.run(["taskkill", "/IM", GAME_EXE], capture_output=True,
                       timeout=15, creationflags=CREATE_NO_WINDOW)
    except Exception:
        return False
    for _ in range(20):
        time.sleep(0.5)
        if not game_running()[0]:
            return True
    return not game_running()[0]


def sync_latest_backup(game_dir, save_path):
    """把刚写入的存档同步到 Saves_BKP 里最新的备份文件。

    游戏启动时会比对「当前存档」和它自己 Saves_BKP 里的最新备份，不一致就弹
    「存档不一致提示」。外部改档后同步一下备份就不会再弹。返回被覆盖的备份路径。
    """
    bkp = os.path.join(game_dir or "", "Saves_BKP")
    if not os.path.isdir(bkp) or not os.path.isfile(save_path):
        return None
    files = [os.path.join(bkp, n) for n in os.listdir(bkp) if n.lower().endswith(".lps")]
    if not files:
        return None
    newest = max(files, key=os.path.getmtime)
    try:
        with open(save_path, "rb") as f:
            data = f.read()
        with open(newest, "wb") as f:
            f.write(data)
        return newest
    except OSError:
        return None
