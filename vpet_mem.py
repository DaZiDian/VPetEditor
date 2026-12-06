# -*- coding: utf-8 -*-
"""即时生效（内存）模块：定位并修改运行中 VPet 的存档对象。

布局来自对 Steam 版 VPet-Simulator.Windows.exe（.NET 8、x64，AppID 1920960）
的实际内存探测（2026-12-06 验证），以 LikabilityMax 字段地址 C 为基准：

    C-120  money           double
    C-112  exp             double
    C-104  strength        double
    C-80   strengthFood    double
    C-56   strengthDrink   double
    C-32   feeling         double
    C-16   health          double
    C-8    likability      double
    C+0    LikabilityMax   double
    C+16   Level           int32

定位方式：在进程内存里精确搜索 LikabilityMax 的 double（该值只在升级时变化，
每级 +10），再用周围字段做结构校验，避免误命中。
"""
import ctypes
import struct
from ctypes import wintypes as wt

PROCESS_VM_OPERATION = 0x0008
PROCESS_VM_READ = 0x0010
PROCESS_VM_WRITE = 0x0020
PROCESS_QUERY_INFORMATION = 0x0400

MEM_COMMIT = 0x1000
PAGE_GUARD = 0x100
READABLE = (0x04, 0x08, 0x40, 0x80)  # PAGE_READWRITE / WRITECOPY / EXECUTE_READWRITE / EXECUTE_WRITECOPY

GAME_EXE = "VPet-Simulator.Windows.exe"

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.OpenProcess.restype = wt.HANDLE
k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
k32.CloseHandle.argtypes = [wt.HANDLE]
k32.ReadProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                  ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
k32.ReadProcessMemory.restype = wt.BOOL
k32.WriteProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                   ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
k32.WriteProcessMemory.restype = wt.BOOL
k32.VirtualQueryEx.restype = ctypes.c_size_t
k32.VirtualQueryEx.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]


class MBI(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                ("AllocationProtect", wt.DWORD), ("_a", wt.DWORD),
                ("RegionSize", ctypes.c_size_t), ("State", wt.DWORD),
                ("Protect", wt.DWORD), ("Type", wt.DWORD), ("_b", wt.DWORD)]


class MemError(RuntimeError):
    pass


class MBI32(ctypes.Structure):
    _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wt.DWORD),
                ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", wt.DWORD),
                ("szExeFile", wt.WCHAR * 260)]


def find_pid(exe=GAME_EXE):
    """枚举进程，返回游戏 PID（找不到返回 None）。"""
    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
    if snap in (None, wt.HANDLE(-1).value, -1):
        return None
    try:
        pe = MBI32()
        pe.dwSize = ctypes.sizeof(MBI32)
        ok = k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            if pe.szExeFile.lower() == exe.lower():
                return int(pe.th32ProcessID)
            ok = k32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        k32.CloseHandle(snap)
    return None


def _f8(v):
    return struct.pack("<d", float(v))


def _unpack8(b):
    return struct.unpack("<d", b)[0]


class Memory:
    """一个进程的只读/读写内存访问器。"""

    def __init__(self, pid):
        self.pid = pid
        self.h = k32.OpenProcess(PROCESS_VM_READ | PROCESS_VM_WRITE |
                                 PROCESS_VM_OPERATION | PROCESS_QUERY_INFORMATION, False, pid)
        if not self.h:
            err = ctypes.get_last_error()
            raise MemError("打开游戏进程失败（错误码 %d），请以管理员身份运行，或确认游戏未以更高权限启动。" % err)

    def close(self):
        if self.h:
            k32.CloseHandle(self.h)
            self.h = None

    def read(self, addr, size):
        buf = ctypes.create_string_buffer(size)
        n = ctypes.c_size_t(0)
        if not k32.ReadProcessMemory(self.h, ctypes.c_void_p(addr), buf, size, ctypes.byref(n)) or not n.value:
            raise MemError("读取内存失败：0x%X" % addr)
        return buf.raw[:n.value]

    def write(self, addr, data):
        n = ctypes.c_size_t(0)
        if not k32.WriteProcessMemory(self.h, ctypes.c_void_p(addr), data, len(data), ctypes.byref(n)) or n.value != len(data):
            raise MemError("写入内存失败：0x%X（错误码 %d）" % (addr, ctypes.get_last_error()))
        return True

    def regions(self):
        addr = 0
        mbi = MBI()
        while True:
            got = k32.VirtualQueryEx(self.h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi))
            if not got:
                break
            base = mbi.BaseAddress or 0
            size = mbi.RegionSize
            if (mbi.State == MEM_COMMIT and mbi.Protect in READABLE
                    and not (mbi.Protect & PAGE_GUARD) and size):
                yield base, size
            addr = base + size
            if addr <= base:
                break

    def find_bytes(self, needle, limit=None):
        """按字节串搜索所有出现的地址。"""
        out = []
        CH = 4 << 20
        for base, size in self.regions():
            off = 0
            while off < size:
                n = min(CH, size - off)
                try:
                    data = self.read(base + off, n)
                except MemError:
                    break
                i = data.find(needle)
                while i != -1:
                    out.append(base + off + i)
                    if limit and len(out) >= limit:
                        return out
                    i = data.find(needle, i + 1)
                off += n - (len(needle) - 1) if n > len(needle) else n
        return out


class LiveSave:
    """运行中的 GameSave_VPet 视图。C 为 LikabilityMax 地址。"""

    # 相对 LikabilityMax 地址的偏移
    OFF_MONEY = -120
    OFF_EXP = -112
    OFF_STRENGTH = -104
    OFF_FOOD = -80
    OFF_DRINK = -56
    OFF_FEELING = -32
    OFF_HEALTH = -16
    OFF_LIK = -8
    OFF_LIKMAX = 0
    OFF_LEVEL = 16

    def __init__(self, mem, addr):
        self.mem = mem
        self.addr = addr  # LikabilityMax 地址

    # ---- 读 ----
    def _d(self, off):
        return _unpack8(self.mem.read(self.addr + off, 8))

    def _i32(self, off):
        return struct.unpack("<i", self.mem.read(self.addr + off, 4))[0]

    def values(self):
        return {
            "money": self._d(self.OFF_MONEY),
            "exp": self._d(self.OFF_EXP),
            "strength": self._d(self.OFF_STRENGTH),
            "strengthFood": self._d(self.OFF_FOOD),
            "strengthDrink": self._d(self.OFF_DRINK),
            "feeling": self._d(self.OFF_FEELING),
            "health": self._d(self.OFF_HEALTH),
            "likability": self._d(self.OFF_LIK),
            "LikabilityMax": self._d(self.OFF_LIKMAX),
            "Level": self._i32(self.OFF_LEVEL),
        }

    # ---- 写 ----
    def _wd(self, off, v):
        self.mem.write(self.addr + off, _f8(v))

    def set_money(self, v, check=True):
        old = self._d(self.OFF_MONEY)
        self._wd(self.OFF_MONEY, v)
        if check and abs(self._d(self.OFF_MONEY) - v) > 1e-6:
            raise MemError("金钱写入校验失败")
        return old

    def set_exp(self, v):
        self._wd(self.OFF_EXP, v)

    def set_strength(self, v):
        self._wd(self.OFF_STRENGTH, v)

    def set_strength_food(self, v):
        self._wd(self.OFF_FOOD, v)

    def set_strength_drink(self, v):
        self._wd(self.OFF_DRINK, v)

    def set_feeling(self, v):
        self._wd(self.OFF_FEELING, v)

    def set_health(self, v):
        self._wd(self.OFF_HEALTH, v)

    def set_likability(self, v):
        self._wd(self.OFF_LIK, v)

    def set_likability_max(self, v):
        self._wd(self.OFF_LIKMAX, v)

    def set_level(self, v):
        self.mem.write(self.addr + self.OFF_LEVEL, struct.pack("<i", int(v)))


def _plausible(mem, addr, level_hint, likmax_hint):
    """结构校验：地址附近应当是一组存档字段。"""
    try:
        d = lambda off: _unpack8(mem.read(addr + off, 8))
        money = d(LiveSave.OFF_MONEY)
        exp = d(LiveSave.OFF_EXP)
        strength = d(LiveSave.OFF_STRENGTH)
        food = d(LiveSave.OFF_FOOD)
        drink = d(LiveSave.OFF_DRINK)
        feeling = d(LiveSave.OFF_FEELING)
        health = d(LiveSave.OFF_HEALTH)
        lik = d(LiveSave.OFF_LIK)
        likmax = d(LiveSave.OFF_LIKMAX)
        level = struct.unpack("<i", mem.read(addr + 16, 4))[0]
    except MemError:
        return None
    if not (0 <= money < 1e10 and 0 <= exp < 1e10):
        return None
    if not (0 <= strength <= 100000 and 0 <= food <= 100000 and 0 <= drink <= 100000):
        return None
    if not (0 <= feeling <= 100000 and 0 <= health <= 1000):
        return None
    if not (0 <= lik <= 1e9 and 0 <= likmax <= 1e9):
        return None
    if not (1 <= level <= 100000):
        return None
    score = 0
    if abs(likmax - likmax_hint) < 1e-6 or abs(likmax - likmax_hint) < 1e-3:
        score += 4
    if level == level_hint:
        score += 3
    elif level_hint < level <= level_hint + 200:
        score += 2
    if abs(money - 0) > 0:
        score += 1
    return score, dict(money=money, exp=exp, strength=strength, feeling=feeling,
                       health=health, lik=lik, likmax=likmax, level=level)


def attach(hint_likmax=None, hint_level=None, hint_money=None):
    """找到游戏并定位存档对象，返回 LiveSave。"""
    pid = find_pid()
    if not pid:
        raise MemError("没有找到运行中的 %s，请先启动游戏。" % GAME_EXE)
    mem = Memory(pid)
    if hint_likmax is None:
        raise MemError("缺少 LikabilityMax 提示值")
    needles = [_f8(hint_likmax)]
    if hint_level is not None:
        # 升级后 LikabilityMax 每级 +10：把可能的等级变化也纳入搜索
        needles += [_f8(hint_likmax + 10 * k) for k in range(1, 6)]
    cands = []
    for needle in needles:
        for a in mem.find_bytes(needle, limit=200):
            if a % 8 == 0 or a % 4 == 0:
                cands.append(a)
    best = None
    for a in set(cands):
        r = _plausible(mem, a, hint_level, hint_likmax)
        if not r:
            continue
        score, vals = r
        if best is None or score > best[0]:
            best = (score, a, vals)
    if best is None:
        mem.close()
        raise MemError("在游戏进程里没有找到存档数据（版本可能不匹配）。请先退出游戏，用“写入存档”方式修改。")
    score, addr, vals = best
    return LiveSave(mem, addr)
