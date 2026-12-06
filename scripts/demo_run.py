# -*- coding: utf-8 -*-
"""光效演示全程：一条命令跑完（2026-12-02 封装，光效坑4 全程验证）。

python demo_run.py <job.json> [--record off]
job.json: {"edl": "edl.json", "tx": {"1": "tx.json/clip.json"}, "visual_plan": "out/visual_plan.json",
           "draft": "≤5字唯一名", "orig": "9:30", "banner_sub": "...", "kw_from": 1,
           "hotwords": [...](可选，不给就用 style.json 的)}
内部流程（无人值守）：
  0. 守卫：PYTHONIOENCODING 提醒；草稿已存在拒建（防叠两层）；live_run 的 --from 2 需要 layout，自动生成
  1. build_full(edl, empty_plan, empty_subs) 建裸草稿：视频+变速+音量+**滤镜文件级**（不再 UI 拖滤镜）
  2. make_layout 逻辑从 EDL+tx 重建 layout/state（build_full 不写 layout）
  3. root_meta 登记（首页可见）→ 启动 MKV 录屏（MKV 怎么杀都不丢 moov，完事 remux 成 mp4）
  4. live_run --from 2 --skip 3：接缝秀/滤镜幂等/字幕/9 组大字/收尾（录制约 30 分钟：剪映的速度）
  5. 停录屏 → remux MKV→MP4 → 打印产物清单
注意：录制的是剪映实机过程，期间**别碰这台电脑的屏幕和鼠标**；他的窗口盖住播放器 OCR 就会失效暂停。
"""
import json
import os
import pathlib
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import platform_env

PY = sys.executable


def minus(pauses, clip, s0, s1):
    rs = [(s0, s1)]
    for p0, p1 in sorted(pauses.get(clip, [])):
        nx = []
        for r0, r1 in rs:
            if p1 <= r0 or p0 >= r1:
                nx.append((r0, r1))
            else:
                if p0 > r0:
                    nx.append((r0, p0))
                if p1 < r1:
                    nx.append((p1, r1))
        rs = nx
    return [r for r in rs if r[1] - r[0] > 0.05]


def make_layout(E, words):
    sp = E.get("speed", 1.0)
    pauses = {int(k): v for k, v in E.get("pauses", {}).items()}

    def said(clip, t0, t1, n=9, tail=False):
        s = "".join(w["w"] for w in words.get(clip, []) if t0 <= w["s"] < t1).strip("，。,.!?！？ ")
        return s[-n:] if tail else s[:n]

    segs, t_us = [], 0
    for it in E["edl"]:
        c = it["clip"]
        for s0, s1 in minus(pauses, c, it["a"], it["b"]):
            tl_len = round((s1 - s0) * 1e6 / sp)
            segs.append({"clip": c, "src": [s0, s1], "start": t_us / 1e6, "end": (t_us + tl_len) / 1e6,
                         "part": it.get("part", "")})
            t_us += tl_len
    cuts = []
    for x, y in zip(segs, segs[1:]):
        if x["clip"] == y["clip"] and 0 <= y["src"][0] - x["src"][1] < 1.5:
            kind, ln = "气口", y["src"][0] - x["src"][1]
        elif x["clip"] == y["clip"] and y["src"][0] > x["src"][1]:
            kind, ln = "删段", y["src"][0] - x["src"][1]
        else:
            kind, ln = ("钩子提前" if x.get("part") == "HOOK" else "换序"), 0.0
        if ln < 0.05 and kind == "气口":
            continue
        cuts.append({"kind": kind, "len": round(ln, 2), "seam": x["end"],
                     "before": said(x["clip"], x["src"][1] - 2.5, x["src"][1] + 0.05, tail=True),
                     "after": said(y["clip"], y["src"][0] - 0.05, y["src"][0] + 2.5)})
    return {"save": {"status": "SUCCESS"}, "total": t_us / 1e6, "segments": segs, "cuts": cuts}


def register_draft(name):
    import copy
    base = platform_env.drafts_root()
    rm = os.path.join(base, "root_meta_info.json")
    d = json.load(open(rm, encoding="utf-8"))
    names = [x.get("draft_name") for x in d["all_draft_store"]]
    if name in names:
        return
    tmpl = d["all_draft_store"][0]
    e = copy.deepcopy(tmpl)
    meta = json.load(open(os.path.join(base, name, "draft_meta_info.json"), encoding="utf-8"))
    e["draft_id"] = meta.get("draft_id", e.get("draft_id"))
    e["draft_name"] = name
    e["draft_root_path"] = base
    e["tm_draft_create"] = int(os.path.getctime(os.path.join(base, name)) * 1e6)
    e["tm_draft_modified"] = int(os.path.getmtime(os.path.join(base, name)) * 1e6)
    d["all_draft_store"].append(e)
    json.dump(d, open(rm, "w", encoding="utf-8"), ensure_ascii=False)


def main():
    job_p = pathlib.Path(sys.argv[1])
    record = "--record" not in sys.argv or "off" not in sys.argv
    if not os.environ.get("PYTHONIOENCODING", "").lower().startswith("utf"):
        print("!! 提醒：最好带 PYTHONIOENCODING=utf-8 跑（GBK 控制台打印 ✅ 会崩）", flush=True)
    J = json.load(open(job_p, encoding="utf-8"))
    name = J["draft"]
    base = platform_env.drafts_root()
    if pathlib.Path(base, name).is_dir():
        raise SystemExit(f"草稿「{name}」已存在：再建会叠两层视频轨。删了它或换名（live_run 里也有这道护栏）。")

    wd = job_p.parent
    empty_plan = wd / "demo_empty_plan.json"
    empty_subs = wd / "demo_empty_subs.json"
    E = json.load(open(wd / J["edl"], encoding="utf-8"))
    # 空大字方案也要过 build_full 的总长护栏
    sp = E.get("speed", 1.0)
    pauses = {int(k): v for k, v in E.get("pauses", {}).items()}
    total = 0.0
    for it in E["edl"]:
        for s0, s1 in minus(pauses, it["clip"], it["a"], it["b"]):
            total += (s1 - s0) / sp
    json.dump({"total": round(total, 4), "keywords": []}, open(empty_plan, "w", encoding="utf-8"))
    json.dump([], open(empty_subs, "w", encoding="utf-8"))

    print(f"[1/5] build_full 建裸草稿「{name}」（滤镜文件级）…", flush=True)
    r = subprocess.run([PY, "-X", "utf8", str(HERE / "build_full.py"), str(wd / J["edl"]), str(empty_plan),
                        str(empty_subs), name], capture_output=True, text=True, encoding="utf-8")
    if r.returncode != 0:
        raise SystemExit("build_full 失败：" + (r.stderr or r.stdout)[-300:])
    print(r.stdout.strip()[-120:], flush=True)

    print("[2/5] 生成 layout/state…", flush=True)
    words = {int(k): [w for s in json.load(open(wd / v, encoding="utf-8"))["segments"] for w in s["words"]]
             for k, v in J["tx"].items()}
    lay = make_layout(E, words)
    json.dump(lay, open(job_p.with_suffix(".layout.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    json.dump({"layout": lay}, open(job_p.with_suffix(".state.json"), "w", encoding="utf-8"), ensure_ascii=False)
    print(f"      total {lay['total']:.2f}s · {len(lay['segments'])} 段 · {len(lay['cuts'])} 切点", flush=True)

    register_draft(name)
    print("[3/5] root_meta 已登记", flush=True)

    ff = platform_env.FF
    mkv = wd / f"live_record_{name}.mkv"
    mp4 = wd / f"live_record_{name}.mp4"
    rec = None
    if record:
        print("[4/5] 启动 MKV 录屏…", flush=True)
        rec = subprocess.Popen([str(ff), "-hide_banner", "-loglevel", "error", "-y", "-f", "gdigrab",
                                "-framerate", "30", "-video_size", "3840x2160", "-i", "desktop",
                                "-vf", "scale=1920:1080", "-c:v", "libx264", "-preset", "veryfast",
                                "-crf", "24", str(mkv)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(3)

    print("[5/5] live_run --from 2 --skip 3（约 30 分钟，别碰屏幕和鼠标）…", flush=True)
    t0 = time.time()
    r = subprocess.run([PY, "-X", "utf8", str(HERE / "live_run.py"), str(job_p), "--from", "2", "--skip", "3"],
                       capture_output=True, text=True, encoding="utf-8")
    out = (r.stdout or "") + (r.stderr or "")
    if rec:
        rec.terminate()
        try:
            rec.wait(10)
        except Exception:
            rec.kill()
        subprocess.run([str(ff), "-hide_banner", "-loglevel", "error", "-y", "-i", str(mkv), "-c", "copy",
                        str(mp4)], capture_output=True)
    tail = out.strip().splitlines()[-3:] if out.strip() else []
    print("live_run 输出尾部：", *tail, sep="\n  ", flush=True)
    ok = r.returncode == 0 and "DONE" in out
    print(f"\n{'✅ 全程跑通' if ok else '⏸ 中途暂停'} · 用时 {int(time.time()-t0)//60} 分 {int(time.time()-t0)%60} 秒", flush=True)
    print(f"草稿：{base}\\{name}", flush=True)
    if record:
        print(f"录屏：{mp4}", flush=True)
    if not ok:
        print("暂停后按 live_run 打印的 --from N 续跑（layout/state 都在）", flush=True)


if __name__ == "__main__":
    main()
