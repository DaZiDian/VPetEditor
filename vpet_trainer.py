# -*- coding: utf-8 -*-
"""
VPet 修改器（Steam《虚拟桌宠模拟器》修改器）

用法：
    python vpet_trainer.py
    pythonw vpet_trainer.py          # 不弹黑框
    python vpet_trainer.py --selftest  # 无交互自检（不写存档）
    python vpet_trainer.py --livetest  # 无交互自检：游戏运行时改内存并还原

两种生效方式：
  1. 即时生效：游戏正在运行时点「连接游戏」，修改直接写进游戏内存，立刻看到效果；
  2. 写存档：游戏没开（或连接失败）时改存档文件，下次启动游戏生效。

功能：
  * 自动定位 Steam 游戏目录与 Saves 存档目录（优先有 exe 的安装目录）
  * 读取最新/指定存档：名字、金钱、等级、经验、体力、饱腹、口渴、心情、健康、好感度
  * 修改后按游戏规则重算 LinePutScript 存档 hash（与 VPet 源码 Sub.GetHashCode 一致）
  * 写入前自动备份到 backups/ 目录，原子写入
  * 内存瞬时修改：定位运行中游戏的 GameSave 对象，按等级上限截断后写入并回读校验

说明：数值型字段（money/exp/strength/...）在存档中是 ×1e9 的定点整数；
内存里是 double，两者相互独立，所以“立即应用”后会同时写一份存档保持一致。
"""

import os
import sys
import time
import traceback
import tkinter as tk
from datetime import datetime
from tkinter import filedialog, messagebox, ttk

import vpet_mem as vm
import vpet_save as vs

APP_DIR = os.path.dirname(os.path.abspath(__file__))
BACKUP_DIR = os.path.join(APP_DIR, "backups")
FONT = ("Microsoft YaHei UI", 10)
FONT_SMALL = ("Microsoft YaHei UI", 9)
GRAY = "#777777"
BLUE = "#1f6feb"


def _dpi_aware():
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("VPet 修改器  v2.0（即时生效）")
        self.minsize(860, 680)

        self.game_dir = tk.StringVar(value="")
        self.save_choice = tk.StringVar(value="")
        self.info_var = tk.StringVar(value="")
        self.need_var = tk.StringVar(value="")
        self.status = tk.StringVar(value="就绪")
        self.live_status = tk.StringVar(value="状态：未连接（先启动游戏，再点「连接游戏」）")
        self.vars = {k: tk.StringVar(value="") for k in (
            "name", "host", "money", "level", "exp",
            "strength", "strengthFood", "strengthDrink",
            "feeling", "health", "likability",
        )}
        self.max_labels = {k: tk.StringVar(value="") for k in (
            "strength", "strengthFood", "strengthDrink", "feeling", "health", "likability",
        )}
        self.current = None      # vs.VPetSave
        self.save_map = {}       # 显示名 -> 路径
        self.live = None         # vm.LiveSave：已连接的游戏内存视图
        self.vars["level"].trace_add("write", lambda *a: self.update_max_labels())

        self._build()

        guess = vs.find_game_dir()
        if guess:
            self.game_dir.set(guess)
            self.refresh_saves()
        else:
            self._set_status("未能自动找到游戏目录，请点「浏览…」选择包含 Saves 的 VPet 文件夹")

        self.update_idletasks()
        self.geometry("%dx%d" % (max(980, self.winfo_reqwidth()), self.winfo_reqheight()))
        self.after(400, self.connect_live_quiet)

    # ------------------------------------------------------------------ UI
    def _build(self):
        root = ttk.Frame(self, padding=12)
        root.pack(fill="both", expand=True)

        # ---- 游戏目录 ----
        top = ttk.LabelFrame(root, text="游戏目录", padding=8)
        top.pack(fill="x")
        ttk.Entry(top, textvariable=self.game_dir, font=FONT).pack(
            side="left", fill="x", expand=True, padx=(0, 6))
        ttk.Button(top, text="浏览…", command=self.browse_game).pack(side="left", padx=2)
        ttk.Button(top, text="自动检测", command=self.autodetect).pack(side="left", padx=2)
        ttk.Button(top, text="刷新存档", command=self.refresh_saves).pack(side="left", padx=2)

        # ---- 存档 ----
        pick = ttk.LabelFrame(root, text="存档", padding=8)
        pick.pack(fill="x", pady=8)
        prow = ttk.Frame(pick)
        prow.pack(fill="x")
        self.save_combo = ttk.Combobox(prow, textvariable=self.save_choice, state="readonly",
                                       font=FONT)
        self.save_combo.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.save_combo.bind("<<ComboboxSelected>>", lambda e: self.load_save())
        ttk.Button(prow, text="重新载入", command=self.load_save).pack(side="left", padx=2)
        ttk.Button(prow, text="打开其他存档…", command=self.open_other).pack(side="left", padx=2)

        lrow = ttk.Frame(pick)
        lrow.pack(fill="x", pady=(8, 0))
        ttk.Label(lrow, textvariable=self.live_status, font=FONT_SMALL,
                  foreground=BLUE).pack(side="left")
        ttk.Button(lrow, text="读取实时值", command=self.pull_live).pack(side="right", padx=2)
        ttk.Button(lrow, text="连接游戏（即时生效）", command=self.connect_live).pack(
            side="right", padx=2)

        # ---- 基本信息 ----
        info = ttk.LabelFrame(root, text="基本信息", padding=10)
        info.pack(fill="x")
        ttk.Label(info, textvariable=self.info_var, font=FONT).pack(anchor="w", pady=(0, 6))

        row1 = ttk.Frame(info)
        row1.pack(fill="x")
        ttk.Label(row1, text="名字", font=FONT).pack(side="left")
        ttk.Entry(row1, textvariable=self.vars["name"], font=FONT, width=12).pack(
            side="left", padx=(4, 16))
        ttk.Label(row1, text="主人", font=FONT).pack(side="left")
        ttk.Entry(row1, textvariable=self.vars["host"], font=FONT, width=12).pack(
            side="left", padx=(4, 16))
        ttk.Label(row1, textvariable=self.need_var, font=FONT_SMALL,
                  foreground=GRAY).pack(side="left")

        row2 = ttk.Frame(info)
        row2.pack(fill="x", pady=(6, 0))
        ttk.Label(row2, text="金钱", font=FONT).pack(side="left")
        ttk.Entry(row2, textvariable=self.vars["money"], font=FONT, width=14,
                  justify="right").pack(side="left", padx=(4, 2))
        ttk.Label(row2, text="元", font=FONT_SMALL, foreground=GRAY).pack(side="left", padx=(0, 16))
        ttk.Label(row2, text="等级", font=FONT).pack(side="left")
        ttk.Entry(row2, textvariable=self.vars["level"], font=FONT, width=7,
                  justify="right").pack(side="left", padx=(4, 16))
        ttk.Label(row2, text="经验", font=FONT).pack(side="left")
        ttk.Entry(row2, textvariable=self.vars["exp"], font=FONT, width=14,
                  justify="right").pack(side="left", padx=(4, 2))

        # ---- 状态 ----
        stats = ttk.LabelFrame(root, text="状态（上限由等级决定，游戏内显示为 x/上限）", padding=10)
        stats.pack(fill="both", expand=True, pady=8)
        g = ttk.Frame(stats)
        g.pack(fill="x")
        g.columnconfigure(0, weight=1, uniform="s")
        g.columnconfigure(7, weight=1, uniform="s")

        def stat_row(r, c, label, key):
            ttk.Label(g, text=label, font=FONT).grid(row=r, column=c, sticky="w", padx=(0, 4), pady=4)
            ttk.Entry(g, textvariable=self.vars[key], font=FONT, width=10,
                      justify="right").grid(row=r, column=c + 1, sticky="w", pady=4)
            ttk.Label(g, textvariable=self.max_labels[key], font=FONT_SMALL,
                      foreground=GRAY).grid(row=r, column=c + 2, sticky="w", padx=(6, 20))

        stat_row(0, 0, "体力", "strength")
        stat_row(1, 0, "饱腹度", "strengthFood")
        stat_row(2, 0, "口渴度", "strengthDrink")
        stat_row(0, 4, "心情", "feeling")
        stat_row(1, 4, "健康", "health")
        stat_row(2, 4, "好感度", "likability")

        # ---- 按钮 ----
        ops = ttk.Frame(root)
        ops.pack(fill="x", pady=(2, 0))
        ttk.Button(ops, text="全部拉满", command=self.fill_max).pack(side="left", padx=3)
        ttk.Button(ops, text="金钱 100 万", command=lambda: self.set_money(1000000)).pack(side="left", padx=3)
        ttk.Button(ops, text="等级 +1", command=self.level_up).pack(side="left", padx=3)
        ttk.Button(ops, text="解除生病", command=lambda: self.vars["health"].set("100")).pack(side="left", padx=3)
        ttk.Button(ops, text="另存为…", command=lambda: self.write(save_as=True)).pack(side="right", padx=3)
        self.write_btn = ttk.Button(ops, text="写入存档", command=self.write)
        self.write_btn.pack(side="right", padx=3)

        # ---- 状态栏 ----
        bar = ttk.Frame(root)
        bar.pack(fill="x", pady=(10, 0))
        ttk.Label(bar, textvariable=self.status, font=FONT_SMALL, foreground="#333").pack(side="left")

        ttk.Label(root, text="提示：游戏开着→点「连接游戏」，改完「立即应用」立刻生效；游戏关着→「写入存档」，"
                             "下次启动生效。",
                  font=FONT_SMALL, foreground="#999", wraplength=920,
                  justify="left").pack(anchor="w", pady=(6, 0))

    # ------------------------------------------------------------- helpers
    def _set_status(self, msg):
        self.status.set("%s  %s" % (datetime.now().strftime("%H:%M:%S"), msg))

    def browse_game(self):
        p = filedialog.askdirectory(title="选择 VPet 游戏目录（包含 Saves 文件夹）")
        if p:
            self.game_dir.set(os.path.normpath(p))
            self.refresh_saves()

    def autodetect(self):
        p = vs.find_game_dir()
        if p:
            self.game_dir.set(p)
            self.refresh_saves()
        else:
            messagebox.showwarning("未找到", "没有找到游戏目录，请手动选择。")

    def refresh_saves(self, sync_live=True):
        g = self.game_dir.get().strip()
        self.save_map.clear()
        self.save_combo["values"] = []
        if not g or not os.path.isdir(g):
            self._set_status("游戏目录无效")
            return
        files = vs.list_saves(g)
        if not files:
            self._set_status("Saves 目录里没有 .lps 存档")
            return
        names = []
        for mtime, path, name in files:
            label = "%s   (%s)" % (name, time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime)))
            self.save_map[label] = path
            names.append(label)
        self.save_combo["values"] = names
        self.save_choice.set(names[0])
        self._set_status("找到 %d 个存档" % len(names))
        self.load_save(sync_live)

    def open_other(self):
        g = self.game_dir.get().strip()
        p = filedialog.askopenfilename(
            title="选择 .lps 存档",
            initialdir=vs.saves_dir(g) if g and os.path.isdir(g) else None,
            filetypes=[("LinePutScript 存档", "*.lps"), ("所有文件", "*.*")])
        if p:
            self.load_path(p)

    def load_path(self, path, sync_live=True):
        try:
            s = vs.VPetSave(path=path)
        except Exception as e:
            messagebox.showerror("读取失败", "%s\n\n%s" % (e, path))
            return
        self.current = s
        self.vars["name"].set(s.pet_name)
        self.vars["host"].set(s.host_name)
        self.vars["money"].set("%.2f" % s.raw_float("money"))
        self.vars["level"].set(str(s.level))
        self.vars["exp"].set("%.2f" % s.raw_float("exp"))
        for k in ("strength", "strengthFood", "strengthDrink", "feeling", "health", "likability"):
            self.vars[k].set("%.2f" % s.raw_float(k))
        self.info_var.set("宠物：%s        主人：%s        等级上限：%d" % (
            s.pet_name, s.host_name, 1000 + s.level_max * 100))
        self.update_max_labels()

        if s.hash_ok():
            h = "hash 校验通过 ✔"
        elif s.stored_hash() is None:
            h = "无 hash 行（写入时自动补上）"
        else:
            h = "hash 不一致（存档此前被手工改过，写入后会重新计算）"
        self._set_status("已载入 %s    %s" % (os.path.basename(path), h))
        if sync_live:
            self.connect_live_quiet()

    def load_save(self, sync_live=True):
        p = self.save_map.get(self.save_choice.get())
        if p:
            self.load_path(p, sync_live=sync_live)

    # ------------------------------------------------------- 即时生效（内存）
    def connect_live_quiet(self):
        """载入存档后自动尝试连接；连不上就安静地退回“写存档”模式。"""
        if self.live:
            return True
        if not self.current or not vm.find_pid():
            if not self.live:
                self.live_status.set("状态：未检测到运行中的游戏（改存档，下次启动生效）")
                try:
                    self.write_btn.config(text="写入存档")
                except tk.TclError:
                    pass
            return False
        return self.connect_live(silent=True)

    def connect_live(self, silent=False):
        pid = vm.find_pid()
        if self.live and pid and self.live.mem.pid == pid:
            self.pull_live()
            return True
        if self.live:
            try:
                self.live.mem.close()
            except Exception:
                pass
            self.live = None
        if not self.current:
            messagebox.showinfo("提示", "请先选择一个存档（用来定位游戏里的存档数据）。")
            return False
        if not pid:
            self.live_status.set("状态：未检测到运行中的游戏，请先启动游戏")
            self.write_btn.config(text="写入存档")
            if not silent:
                messagebox.showinfo("未检测到游戏",
                                    "没有找到运行中的《虚拟桌宠模拟器》。\n\n"
                                    "先启动游戏，再回来点「连接游戏」。")
            return False
        self._set_status("正在连接游戏进程 PID %d …" % pid)
        self.update_idletasks()
        lik = self.current.likability_max
        lv = self.current.level
        try:
            self.live = vm.attach(hint_likmax=lik, hint_level=lv)
        except Exception as e:
            self.live = None
            # 兜底：游戏里等级可能已经涨了，问一下当前等级再算好感上限
            if not silent:
                from tkinter import simpledialog
                now = simpledialog.askinteger(
                    "需要当前等级", "没能在游戏内存里定位到存档数据。\n\n"
                                  "请看一下游戏面板里的等级，填在下面（好感上限 = 存档上限 + 10×升级数）：",
                    initialvalue=lv, minvalue=1, maxvalue=12000, parent=self)
                if now and now != lv:
                    try:
                        self.live = vm.attach(hint_likmax=lik + 10 * (now - lv), hint_level=now)
                    except Exception:
                        self.live = None
            if self.live is None:
                self.live_status.set("状态：连接失败（%s）" % e)
                self.write_btn.config(text="写入存档")
                if not silent:
                    messagebox.showerror("连接失败",
                                         "%s\n\n也可先退出游戏，用「写入存档」方式修改。" % e)
                return False
        self.live_status.set("状态：已连接 PID %d —— 修改立即生效" % pid)
        self.write_btn.config(text="立即应用")
        self._set_status("已连接游戏（PID %d），改完点「立即应用」立刻生效" % pid)
        self.pull_live()
        return True

    def pull_live(self):
        """把游戏内存里的实时数值读回界面。"""
        if not self.live:
            if not self.connect_live(silent=True):
                return
        try:
            v = self.live.values()
        except Exception as e:
            self.live = None
            self.live_status.set("状态：内存读取失败（%s），请重新连接" % e)
            self.write_btn.config(text="写入存档")
            return
        self.vars["money"].set("%.2f" % v["money"])
        self.vars["exp"].set("%.2f" % v["exp"])
        self.vars["level"].set(str(v["Level"]))
        for k in ("strength", "strengthFood", "strengthDrink", "feeling", "health", "likability"):
            self.vars[k].set("%.2f" % v[k])
        self.update_max_labels()
        self._set_status("已读取游戏内实时数值：等级 %d，金钱 %.2f" % (v["Level"], v["money"]))

    def _lik_base(self):
        """返回 (等级基准, 好感上限基准)：连着游戏就用游戏里的，否则用存档里的。"""
        s = self.current
        lvbase, likbase = (s.level, s.likability_max) if s else (1, 100.0)
        if self.live:
            try:
                v = self.live.values()
                lvbase, likbase = v["Level"], v["LikabilityMax"]
            except Exception:
                self.live = None
        return lvbase, likbase

    def _caps(self, lv):
        s = self.current
        smax = s.strength_max(lv) if s else 100 + int((lv ** 0.75) * 4)
        fmax = s.feeling_max(lv) if s else 100 + int((lv ** 0.75) * 2)
        lvbase, likbase = self._lik_base()
        likmax = max(0.0, likbase + 10 * (lv - lvbase))
        return smax, fmax, likmax

    # ------------------------------------------------------------- 数值
    def update_max_labels(self):
        s = self.current
        if not s:
            return
        try:
            lv = int(float(self.vars["level"].get()))
        except (ValueError, tk.TclError):
            return
        if lv < 1:
            return
        smax, fmax, likmax = self._caps(lv)
        self.max_labels["strength"].set("上限 %d" % smax)
        self.max_labels["strengthFood"].set("上限 %d" % smax)
        self.max_labels["strengthDrink"].set("上限 %d" % smax)
        self.max_labels["feeling"].set("上限 %d" % fmax)
        self.max_labels["health"].set("上限 100")
        self.max_labels["likability"].set("上限 %d" % likmax)
        self.need_var.set("升级需要 %d 经验" % s.level_need(lv))

    def fill_max(self):
        s = self.current
        if not s:
            return
        try:
            lv = int(float(self.vars["level"].get()))
        except (ValueError, tk.TclError):
            lv = s.level
            self.vars["level"].set(str(lv))
        smax, fmax, likmax = self._caps(lv)
        for k in ("strength", "strengthFood", "strengthDrink"):
            self.vars[k].set(str(smax))
        self.vars["feeling"].set(str(fmax))
        self.vars["health"].set("100")
        self.vars["likability"].set("%.2f" % likmax)
        self.vars["exp"].set(str(s.level_need(lv) - 1))
        self.update_max_labels()
        self._set_status("已按当前等级上限填满（经验差 1 点升级）")

    def set_money(self, v):
        self.vars["money"].set("%.2f" % v)

    def level_up(self):
        s = self.current
        try:
            lv = int(float(self.vars["level"].get())) + 1
        except (ValueError, tk.TclError):
            return
        self.vars["level"].set(str(lv))
        self.vars["exp"].set("0")
        self.update_max_labels()
        self._set_status("等级改为 %d（升级需要经验 %d）" % (lv, s.level_need(lv) if s else 0))

    # ------------------------------------------------------------- 写入
    def collect(self):
        def num(key, label, lo=0.0, hi=1e9):
            raw = self.vars[key].get().strip().replace(",", "")
            try:
                v = float(raw)
            except ValueError:
                raise ValueError("「%s」不是有效数字：%r" % (label, raw))
            if v < lo or v > hi:
                raise ValueError("「%s」超出范围（%g ~ %g）：%s" % (label, lo, hi, v))
            return v

        try:
            level = int(float(self.vars["level"].get().strip()))
        except ValueError:
            raise ValueError("「等级」不是有效整数")
        if level < 1 or level > 12000:
            raise ValueError("「等级」超出范围（1 ~ 12000）")

        name = self.vars["name"].get().strip()
        host = self.vars["host"].get().strip()
        if not name:
            raise ValueError("名字不能为空")
        if "#" in name or "#" in host or ":|" in name or ":|" in host:
            raise ValueError("名字/主人里不能包含 # 或 :|")

        return dict(
            money=num("money", "金钱"),
            level=level,
            exp=num("exp", "经验", 0, 1e7),
            strength=num("strength", "体力"),
            strength_food=num("strengthFood", "饱腹度"),
            strength_drink=num("strengthDrink", "口渴度"),
            feeling=num("feeling", "心情"),
            health=num("health", "健康", 0, 100),
            likability=num("likability", "好感度"),
            name=name,
            host=host,
        )

    def _apply_live(self, values):
        """把 values 直接写进运行中的游戏内存，返回回读到的实际值。"""
        lv = values["level"]
        smax, fmax, likmax = self._caps(lv)
        live = self.live
        live.set_money(values["money"])
        live.set_exp(values["exp"])
        live.set_strength(min(values["strength"], smax))
        live.set_strength_food(min(values["strength_food"], smax))
        live.set_strength_drink(min(values["strength_drink"], smax))
        live.set_feeling(min(values["feeling"], fmax))
        live.set_health(min(max(values["health"], 0.0), 100.0))
        live.set_likability(min(values["likability"], likmax))
        live.set_likability_max(likmax)
        live.set_level(lv)
        time.sleep(0.05)
        return live.values()

    def write(self, save_as=False):
        if not self.current:
            messagebox.showinfo("提示", "请先选择一个存档。")
            return
        try:
            values = self.collect()
        except ValueError as e:
            messagebox.showwarning("输入有误", str(e))
            return

        live_msg = ""
        live_vals = None
        if self.live:
            try:
                live_vals = self._apply_live(values)
            except Exception as e:
                messagebox.showerror("即时修改失败", "%s\n\n%s" % (e, traceback.format_exc(limit=3)))
                return
            live_msg = ("游戏内已生效：金钱 %.2f、等级 %d、经验 %.2f、体力 %.2f、心情 %.2f、好感 %.2f"
                        % (live_vals["money"], live_vals["Level"], live_vals["exp"],
                           live_vals["strength"], live_vals["feeling"], live_vals["likability"]))
        elif vs.game_running()[0]:
            running, pids = vs.game_running()
            if not messagebox.askyesno(
                    "游戏正在运行",
                    "检测到游戏正在运行（PID %s），但没有连上它的内存。\n\n"
                    "游戏运行时存档会被它在退出时覆盖。\n\n"
                    "是否现在结束游戏并写入？" % ", ".join(map(str, pids))):
                return
            self._set_status("正在结束游戏…")
            self.update()
            if not vs.kill_game():
                messagebox.showerror("失败", "无法结束游戏进程，请手动退出后再试。")
                return

        target = self.current.path
        if save_as:
            target = filedialog.asksaveasfilename(
                title="另存为", defaultextension=".lps",
                initialdir=os.path.dirname(self.current.path),
                initialfile=os.path.basename(self.current.path),
                filetypes=[("LinePutScript 存档", "*.lps")])
            if not target:
                return

        # 内存模式下以回读到的实际值为准，保证存档与游戏内一致
        if live_vals:
            values.update(
                money=live_vals["money"], level=live_vals["Level"], exp=live_vals["exp"],
                strength=live_vals["strength"], strength_food=live_vals["strengthFood"],
                strength_drink=live_vals["strengthDrink"], feeling=live_vals["feeling"],
                health=live_vals["health"], likability=live_vals["likability"])

        # 按“目标等级”的上限截断，避免写入游戏会截断/溢出的值
        base = self.current
        smax, fmax, likmax = self._caps(values["level"])
        clipped = []
        for key, cap in (("strength", smax), ("strength_food", smax),
                         ("strength_drink", smax), ("feeling", fmax),
                         ("likability", likmax)):
            if values[key] > cap:
                values[key] = float(cap)
                clipped.append(key)

        try:
            s = vs.VPetSave(path=self.current.path)
            level, exp, ups = vs.apply_values(
                s, likability_max=(live_vals["LikabilityMax"] if live_vals else None), **values)
            s.save(path=target, backup_dir=None if save_as else BACKUP_DIR)
            if not save_as:
                vs.sync_latest_backup(self.game_dir.get().strip(), target)
        except Exception as e:
            messagebox.showerror("写入失败", "%s\n\n%s" % (e, traceback.format_exc(limit=3)))
            return

        # 重新读取并校验
        try:
            ok = vs.VPetSave(path=target).hash_ok()
        except Exception:
            ok = False
        self.load_path(target, sync_live=False)
        if not save_as and os.path.isdir(vs.saves_dir(self.game_dir.get().strip())) and \
                os.path.abspath(os.path.dirname(target)) == \
                os.path.abspath(vs.saves_dir(self.game_dir.get().strip())):
            self.refresh_saves(sync_live=False)
            if os.path.abspath(self.current.path) != os.path.abspath(target):
                self.load_path(target, sync_live=False)

        msg = "已写入 %s，hash %s" % (os.path.basename(target), "校验通过 ✔" if ok else "校验失败 ✘")
        if live_msg:
            msg = live_msg + "\n\n" + msg
        if ups:
            msg += "\n经验溢出，已自动升到 %d 级（剩余经验 %.2f）" % (level, exp)
        if clipped:
            names = {"strength": "体力", "strength_food": "饱腹度", "strength_drink": "口渴度",
                     "feeling": "心情", "likability": "好感度"}
            msg += "\n以下数值超过等级上限，已截断：" + "、".join(names.get(k, k) for k in clipped)
        self._set_status(msg.replace("\n", "   "))
        if save_as:
            messagebox.showinfo("完成", msg)
        else:
            messagebox.showinfo("完成", msg + "\n\n备份目录：\n" + BACKUP_DIR)


    def destroy(self):
        try:
            if self.live:
                self.live.mem.close()
        except Exception:
            pass
        self.live = None
        super().destroy()


def selftest():
    """无交互自检：构建界面 -> 载入最新存档 -> 试算修改 -> 校验（不写原档）。"""
    app = App()
    app.update()
    if not app.current:
        print("SELFTEST: no save loaded (game dir: %r)" % app.game_dir.get())
        app.destroy()
        return 2
    s = app.current
    print("loaded:", s.path)
    print("pet=%s host=%s money=%.2f level=%d exp=%.2f strength=%.2f/%.2f feeling=%.2f/%.2f"
          % (s.pet_name, s.host_name, s.raw_float("money"), s.level, s.raw_float("exp"),
             s.raw_float("strength"), s.strength_max(), s.raw_float("feeling"), s.feeling_max()))
    print("hash ok:", s.hash_ok(), "need:", s.level_need(), "likmax:", s.likability_max)
    print("need label:", app.need_var.get())

    app.fill_max()
    values = app.collect()
    s2 = vs.VPetSave(text=s.text)
    lv, exp, ups = vs.apply_values(s2, **values)
    ok = s2.hash_ok()
    print("after fill_max -> level=%d exp=%.2f hash_ok=%s" % (lv, exp, ok))
    back = vs.VPetSave(text=s2.text)
    print("readback: money=%.2f strength=%.2f food=%.2f drink=%.2f feeling=%.2f lik=%.2f/%.2f"
          % (back.raw_float("money"), back.raw_float("strength"),
             back.raw_float("strengthFood"), back.raw_float("strengthDrink"),
             back.raw_float("feeling"), back.raw_float("likability"), back.likability_max))
    app.destroy()
    return 0 if ok else 1


def livetest():
    """无交互自检：连接运行中的游戏 -> 改金钱 -> 回读校验 -> 还原（需游戏已启动）。"""
    app = App()
    app.update()
    if not app.connect_live(silent=True):
        print("LIVETEST: connect failed:", app.live_status.get())
        app.destroy()
        return 2
    live = app.live
    before = live.values()
    print("before:", {k: round(v, 3) for k, v in before.items()})
    target = 54321.25
    ok = False
    try:
        live.set_money(target)
        time.sleep(0.05)
        got = live.values()["money"]
        print("write money %.2f -> %.2f" % (target, got))
        ok = abs(got - target) < 0.01
        live.set_money(before["money"])
        time.sleep(0.05)
        print("restored money ->", round(live.values()["money"], 3))
    finally:
        app.destroy()
    print("LIVETEST:", "OK" if ok else "FAILED")
    return 0 if ok else 1


def main():
    _dpi_aware()
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    if "--livetest" in sys.argv:
        sys.exit(livetest())
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()
