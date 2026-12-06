# -*- coding: utf-8 -*-
"""存档自检：对 Saves 下所有存档做逐字节回环 + hash 校验 + 修改后重算 hash 再校验。

用法：
    python tests/test_save.py                # 自动探测游戏目录
    python tests/test_save.py "F:\\SteamLibrary\\steamapps\\common\\VPet"
"""
import glob
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import vpet_save as vs


def main():
    game = sys.argv[1] if len(sys.argv) > 1 else vs.find_game_dir()
    if not game:
        print("找不到游戏目录，请把 ...\\steamapps\\common\\VPet 作为参数传入")
        return 2
    sdir = vs.saves_dir(game)
    files = sorted(glob.glob(os.path.join(sdir, "*.lps")))
    if not files:
        print("目录里没有存档:", sdir)
        return 2
    ok_rt = ok_hash = bad = 0
    for p in files:
        try:
            s = vs.VPetSave(path=p)
            rt = s.lps.to_text() == s.text
            h = s.compute_hash() == s.stored_hash()
            if not rt:
                bad += 1
                print("ROUNDTRIP FAIL", os.path.basename(p))
                a, b = s.text, s.lps.to_text()
                for i in range(min(len(a), len(b))):
                    if a[i] != b[i]:
                        print("  first diff at", i, repr(a[i - 40:i + 40]), "!=", repr(b[i - 40:i + 40]))
                        break
            if rt:
                ok_rt += 1
            if h:
                ok_hash += 1
            else:
                print("HASH FAIL", os.path.basename(p), s.stored_hash(), s.compute_hash())
        except Exception as e:
            bad += 1
            print("ERROR", os.path.basename(p), type(e).__name__, e)

    print("\nreserialize ok: %d/%d   hash ok: %d/%d" % (ok_rt, len(files), ok_hash, len(files)))

    # 修改 + 重算 hash 的自检
    p = files[-1]
    s = vs.VPetSave(path=p)
    s.set_fixed("money", 123456.78)
    s.set_fixed("strength", 50)
    s.refresh_hash()
    s2 = vs.VPetSave(text=s.text)
    print("after edit money =", s2.raw_float("money"), "strength =", s2.raw_float("strength"))
    print("edited hash selfcheck:", s2.hash_ok(), s2.stored_hash() == s2.compute_hash())
    return 0 if (ok_rt == len(files) and ok_hash == len(files) and bad == 0) else 1


if __name__ == "__main__":
    sys.exit(main())
