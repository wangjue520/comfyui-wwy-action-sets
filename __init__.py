# -*- coding: utf-8 -*-
"""
随机动作集（角色 × 动作集批量）—— WebUI 脚本「随机动作集.py」的 ComfyUI 版。

  - 角色 txt：每个角色一段，角色之间空一行（一段里可以多行，会用逗号连起来）
  - 动作集文件夹：每个 txt 是一套动作，条与条之间空一行
  - 每个角色随机抽 N 套（同一角色不重复），这套的每一条都跑一遍
  - 每个「角色_动作集」存一个文件夹，里面附 prompts.txt

ComfyUI 一次运行只出一张，所以整批是「一张跑完再排下一张」（web/action_sets.js），不会把几百张图堆在内存里。
抽哪几套只由「抽取种子」决定，第几张对应哪个角色、哪一条，随时能算出来：中途停了可以接着跑。
"""
import hashlib
import json
import os
import random
import re

import numpy as np
from PIL import Image
from PIL.PngImagePlugin import PngInfo

import comfy.sd
import comfy.utils
import folder_paths
from comfy.cli_args import args

CATEGORY = "WWY 随机动作集"
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CHAR = r"示例\角色.txt"          # 相对路径从本插件的文件夹算起
DEFAULT_ACTIONS = r"示例\动作集"
POSITIONS = ["最前面", "最后面", "不用"]
PLAN_KEYS = ("角色txt", "动作集文件夹", "每个角色抽几套", "排除动作集", "抽取种子")
LORA_RE = re.compile(r"<lora:([^>]+)>", re.I)


# ---------------------------------------------------------------- 读 txt、排任务
def read_blocks(path):
    """按空行切段，每段内的多行用逗号连起来"""
    with open(path, "rb") as f:
        raw = f.read()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:          # 记事本存成 ANSI 的 txt
        text = raw.decode("gb18030", errors="replace")
    text = text.replace("\r\n", "\n")
    blocks = []
    for block in re.split(r"\n\s*\n", text):
        lines = [l.strip().strip(",").strip() for l in block.split("\n") if l.strip()]
        if lines:
            blocks.append(", ".join(lines))
    return blocks


def safe_name(s, limit=40):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", s).strip(" ._")
    return s[:limit].rstrip(" ._") or "未命名"


def join_prompt(*parts):
    return ", ".join(p.strip().strip(",").strip() for p in parts if p and p.strip().strip(","))


def clean_path(s):
    return (s or "").strip().strip('"').strip()


def input_path(s):
    s = clean_path(s)
    return os.path.join(HERE, *re.split(r"[\\/]", s)) if s and not os.path.isabs(s) else s


def build_plan(角色txt, 动作集文件夹, 每个角色抽几套, 排除动作集, 抽取种子):
    """排好全部任务：[{char, char_name, set, set_file, act, acts, action}]，一项 = 一张图"""
    char_file, action_dir = input_path(角色txt), input_path(动作集文件夹)
    if not os.path.isfile(char_file):
        raise ValueError(f"找不到角色 txt：{char_file or '（没填）'}")
    if not os.path.isdir(action_dir):
        raise ValueError(f"找不到动作集文件夹：{action_dir or '（没填）'}")
    characters = read_blocks(char_file)
    if not characters:
        raise ValueError("角色 txt 里没有内容")
    keys = [k.strip() for k in re.split(r"[,，]", 排除动作集 or "") if k.strip()]
    sets = sorted(f for f in os.listdir(action_dir)
                  if f.lower().endswith(".txt") and not any(k in f for k in keys))
    if not sets:
        raise ValueError("动作集文件夹里没有可用的 txt")
    n_sets = min(max(1, int(每个角色抽几套 or 1)), len(sets))

    rng = random.Random(int(抽取种子))
    cache, plan = {}, []
    for char in characters:
        for name in rng.sample(sets, n_sets):
            if name not in cache:
                cache[name] = read_blocks(os.path.join(action_dir, name))
            title = re.sub(r"_100$", "", os.path.splitext(name)[0])
            # 文件夹名用角色的第一个 tag；开头写的是 <lora:…> 时跳过它
            char_name = LORA_RE.sub("", char).strip(" ,").split(",")[0].strip() or "未命名"
            for k, action in enumerate(cache[name], 1):
                plan.append({"char": char, "char_name": char_name, "set": title, "set_file": name,
                             "act": k, "acts": len(cache[name]), "action": action})
    if not plan:
        raise ValueError("抽到的动作集都是空的")
    return plan


# 整批跑的时候把任务表定住：中途往文件夹里加 txt、改 txt，都不会让后面的顺序错位
FROZEN = {}


def plan_key(d):
    return json.dumps([str(d[k]) for k in PLAN_KEYS], ensure_ascii=False)


def get_plan(d):
    return FROZEN.get(plan_key(d)) or build_plan(**{k: d[k] for k in PLAN_KEYS})


# ---------------------------------------------------------------- <lora:名字:强度>
_ALIAS = {}     # 完整路径 → (修改时间, 别名)


def lora_alias(path):
    """训练时写进文件的名字（ss_output_name）。WebUI 默认点卡片插入的就是它，可能和文件名不一样"""
    try:
        mtime = os.path.getmtime(path)
        if _ALIAS.get(path, (None,))[0] != mtime:
            alias = ""
            if path.lower().endswith(".safetensors"):
                with open(path, "rb") as f:
                    size = int.from_bytes(f.read(8), "little")
                    if size < 100_000_000:
                        alias = (json.loads(f.read(size)).get("__metadata__") or {}).get("ss_output_name") or ""
            _ALIAS[path] = (mtime, alias.strip().lower())
        return _ALIAS[path][1]
    except (OSError, ValueError):
        return ""


def find_lora(name):
    """返回（loras 里的相对路径, 找不到的原因）。先认路径，再认文件名，最后认文件里的别名"""
    name = name.strip().replace("\\", "/").lower()
    files = [(f, f.replace("\\", "/").lower()) for f in folder_paths.get_filename_list("loras")]
    for f, p in files:
        if name in (p, os.path.splitext(p)[0]):
            return f, ""
    for f, p in files:
        if name in (os.path.basename(p), os.path.splitext(os.path.basename(p))[0]):
            return f, ""
    hit = [f for f, _ in files if lora_alias(folder_paths.get_full_path("loras", f) or "") == name]
    if len(hit) == 1:
        return hit[0], ""
    return None, f"有 {len(hit)} 个文件都叫这个别名，请改写文件名" if hit else "找不到"


def parse_lora(body):
    """名字[:强度[:模型强度]]，也认 te= / unet=，和 WebUI 一样。返回（名字, 文本编码器强度, 模型强度）"""
    pos, named = [], {}
    for x in body.split(":"):
        k, eq, v = x.partition("=")
        if eq and pos:
            named[k.strip().lower()] = v
        else:
            pos.append(x)

    def num(v, default):
        try:
            return float(v)
        except (TypeError, ValueError):
            return default

    te = num(named.get("te"), num(pos[1] if len(pos) > 1 else None, 1.0))
    unet = num(named.get("unet"), num(pos[2] if len(pos) > 2 else None, te))
    return pos[0].strip(), te, unet


def strip_loras(text):
    """拿掉 <lora:…>，返回（干净的提示词, [(名字, 文本编码器强度, 模型强度)]）"""
    found = [parse_lora(m.group(1)) for m in LORA_RE.finditer(text or "")]
    if not found:
        return text, found
    parts = [p.strip() for p in LORA_RE.sub("", text).split(",")]
    return ", ".join(p for p in parts if p), found


# ---------------------------------------------------------------- 节点
class WWYActionSets:
    @classmethod
    def INPUT_TYPES(cls):
        # 全部放在 optional：「界面提示词」要排在第一个口，这一组被跳过（bypass）时它才会原样穿到「提示词」
        return {"required": {}, "optional": {
            "界面提示词": ("STRING", {"forceInput": True, "tooltip": "接正面提示词（质量词那些）；不接就只用角色 + 动作"}),
            "角色txt": ("STRING", {"default": DEFAULT_CHAR, "tooltip": "角色 txt 的完整路径，每个角色之间空一行"}),
            "动作集文件夹": ("STRING", {"default": DEFAULT_ACTIONS, "tooltip": "里面每个 txt 是一套，条与条之间空一行"}),
            "每个角色抽几套": ("INT", {"default": 1, "min": 1, "max": 9999, "tooltip": "同一个角色不会抽到重复的"}),
            "界面提示词放在": (POSITIONS, {"default": "最前面"}),
            "排除动作集": ("STRING", {"default": "", "tooltip": "文件名包含这些词就跳过，用逗号分隔，可留空"}),
            "保存位置": ("STRING", {"default": "", "tooltip": "留空 = output\\随机动作集；也可以填别的盘的文件夹"}),
            "固定抽取结果": ("BOOLEAN", {"default": False, "label_on": "固定（用下面的种子）", "label_off": "每次开始重新抽",
                                     "tooltip": "打开后，「抽取种子」不变，抽到的动作集就不变"}),
            "抽取种子": ("INT", {"default": 1, "min": 0, "max": 2 ** 32 - 1, "control_after_generate": False,
                             "tooltip": "只决定每个角色抽到哪几套，不影响画图的种子"}),
            "第几张": ("INT", {"default": 1, "min": 1, "max": 9999999,
                            "tooltip": "直接点运行 = 只跑这一张；整批跑的时候会自动往后走"}),
        }}

    RETURN_TYPES = ("STRING", "WWY_ACTION")
    RETURN_NAMES = ("提示词", "动作集任务")
    FUNCTION = "run"
    CATEGORY = CATEGORY
    DESCRIPTION = "角色 txt × 随机抽的动作集 txt，一张一条。点「▶ 从头跑整批」会一张接一张跑完。"

    @classmethod
    def IS_CHANGED(cls, **kw):
        # txt 改了要重新跑；参数没变、txt 也没变就用缓存
        try:
            it = get_plan(kw)[int(kw["第几张"]) - 1]
            return hashlib.md5(json.dumps(it, ensure_ascii=False).encode("utf-8")).hexdigest()
        except Exception:
            return float("nan")

    def run(self, 界面提示词="", 角色txt=DEFAULT_CHAR, 动作集文件夹=DEFAULT_ACTIONS, 每个角色抽几套=1, 界面提示词放在="最前面",
            排除动作集="", 保存位置="", 固定抽取结果=False, 抽取种子=1, 第几张=1):
        plan = get_plan({"角色txt": 角色txt, "动作集文件夹": 动作集文件夹, "每个角色抽几套": 每个角色抽几套,
                         "排除动作集": 排除动作集, "抽取种子": 抽取种子})
        if not 1 <= 第几张 <= len(plan):
            raise ValueError(f"[随机动作集] 一共只有 {len(plan)} 张，「第几张」填了 {第几张}")
        it = plan[第几张 - 1]
        if 界面提示词放在 == "最前面":
            prompt = join_prompt(界面提示词, it["char"], it["action"])
        elif 界面提示词放在 == "最后面":
            prompt = join_prompt(it["char"], it["action"], 界面提示词)
        else:
            prompt = join_prompt(it["char"], it["action"])
        task = dict(it, prompt=prompt, root=clean_path(保存位置), index=第几张, total=len(plan))
        print(f"[随机动作集] {第几张} / {len(plan)}  {it['char_name']} × {it['set']}  第 {it['act']} / {it['acts']} 条", flush=True)
        return (prompt, task)


class WWYActionLora:
    """WebUI 会认提示词里的 <lora:名字:强度>，ComfyUI 不认，这个节点补上"""

    def __init__(self):
        self.cache = {}

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"model": ("MODEL",), "clip": ("CLIP",), "提示词": ("STRING", {"forceInput": True})}}

    RETURN_TYPES = ("MODEL", "CLIP", "STRING")
    RETURN_NAMES = ("model", "clip", "提示词")
    FUNCTION = "run"
    CATEGORY = CATEGORY
    DESCRIPTION = ("和 WebUI 一样，用提示词里的 <lora:名字:强度> 挂 LoRA，再把它从提示词里拿掉。名字可以是文件名、"
                   "带文件夹的路径，或训练时写进文件的别名。没写就原样通过。在提示词框里打 < 会弹出 LoRA 列表。")

    @classmethod
    def IS_CHANGED(cls, **kw):
        # LoRA 文件夹变了要重新找一遍（刚才没找到的，可能已经放进去了）
        return hashlib.md5("|".join(folder_paths.get_filename_list("loras")).encode("utf-8")).hexdigest()

    def run(self, model, clip, 提示词):
        text, loras = strip_loras(提示词)
        used, ok, missing = {}, [], []
        for name, te, unet in loras:
            f, why = find_lora(name)
            if not f:
                missing.append(f"{name}（{why}）")
                continue
            if te == 0 and unet == 0:
                continue
            path = folder_paths.get_full_path_or_raise("loras", f)
            if path not in used:
                used[path] = self.cache.get(path) or comfy.utils.load_torch_file(path, safe_load=True)
            model, clip = comfy.sd.load_lora_for_models(model, clip, used[path], unet, te)
            ok.append(f"{os.path.splitext(os.path.basename(f))[0]} {unet:g}" + ("" if te == unet else f"（文本 {te:g}）"))
        self.cache = used       # 只留这一张用到的，换角色时旧的就放掉
        if loras:
            print(f"[提示词 LoRA] 挂上：{'、'.join(ok) or '无'}" + (f"；没挂上：{'、'.join(missing)}" if missing else ""), flush=True)
        status = "、".join(ok) or "无"
        if missing:
            status += "；没挂上：" + "、".join(missing)
        return {"ui": {"wwy_loras": [status], "wwy_missing": missing}, "result": (model, clip, text)}


class WWYActionSave:
    def __init__(self):
        self.compress_level = 4

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {
            "images": ("IMAGE",),
            "filename_prefix": ("STRING", {"default": "%year%-%month%-%day%/ComfyUI",
                                           "tooltip": "没接「动作集任务」（或者那一组关掉了）时用，和自带的保存图像一样"}),
        }, "optional": {
            "动作集任务": ("WWY_ACTION", {"tooltip": "接了就存进「角色_动作集」文件夹，并附 prompts.txt"}),
            "最终提示词": ("STRING", {"forceInput": True, "tooltip": "写进 prompts.txt 的提示词；不接就写角色 + 动作拼出来的那条"}),
        }, "hidden": {"prompt": "PROMPT", "extra_pnginfo": "EXTRA_PNGINFO"}}

    RETURN_TYPES = ("IMAGE",)
    RETURN_NAMES = ("images",)
    FUNCTION = "save"
    OUTPUT_NODE = True
    CATEGORY = CATEGORY
    DESCRIPTION = "随机动作集开着：存进「角色_动作集」文件夹。关着：和自带的保存图像一样。"

    def save(self, images, filename_prefix, 动作集任务=None, 最终提示词=None, prompt=None, extra_pnginfo=None):
        out = folder_paths.get_output_directory()
        task = 动作集任务
        if task:
            root = task["root"] or os.path.join(out, "随机动作集")
            if not os.path.isabs(root):
                root = os.path.join(out, root)
            folder = os.path.join(root, f"{safe_name(task['char_name'])}_{safe_name(task['set'])}")
            os.makedirs(folder, exist_ok=True)
            nums = [int(m.group(1)) for m in (re.match(r"(\d+)_", f) for f in os.listdir(folder)) if m]
            counter = max(nums, default=0) + 1
            names = [f"{counter + i:05d}_第{task['act']:03d}条.png" for i in range(len(images))]
        else:
            folder, base, counter, _, _ = folder_paths.get_save_image_path(
                filename_prefix, out, images[0].shape[1], images[0].shape[0])
            names = [f"{base.replace('%batch_num%', str(i))}_{counter + i:05}_.png" for i in range(len(images))]

        text = 最终提示词 or (task["prompt"] if task else "")
        results = []
        for image, name in zip(images, names):
            img = Image.fromarray(np.clip(255.0 * image.cpu().numpy(), 0, 255).astype(np.uint8))
            meta = None
            if not args.disable_metadata:
                meta = PngInfo()
                if prompt is not None:
                    meta.add_text("prompt", json.dumps(prompt))
                for k, v in (extra_pnginfo or {}).items():
                    meta.add_text(k, json.dumps(v))
                if task:
                    meta.add_itxt("wwy_action", json.dumps(
                        {"角色": task["char_name"], "动作集": task["set_file"], "第几条": task["act"], "提示词": text},
                        ensure_ascii=False))
            path = os.path.join(folder, name)
            img.save(path, pnginfo=meta, compress_level=self.compress_level)
            results.append(self._ui(path, img, out))
        if task:
            self._log(folder, task, names, text)
        return {"ui": {"images": results}, "result": (images,)}

    @staticmethod
    def _ui(path, img, out):
        """网页只能看 output / temp 里的图；存到别的盘时另放一张预览到 temp"""
        try:
            rel = os.path.relpath(path, out)
        except ValueError:      # 不在同一个盘
            rel = ".."
        if not rel.startswith(".."):
            return {"filename": os.path.basename(path), "subfolder": os.path.dirname(rel), "type": "output"}
        tmp = folder_paths.get_temp_directory()
        os.makedirs(tmp, exist_ok=True)
        name = f"wwy_action_{hashlib.md5(path.encode('utf-8')).hexdigest()[:12]}.png"
        img.save(os.path.join(tmp, name), compress_level=1)
        return {"filename": name, "subfolder": "", "type": "temp"}

    @staticmethod
    def _log(folder, task, names, text):
        path = os.path.join(folder, "prompts.txt")
        new = not os.path.exists(path)
        with open(path, "a", encoding="utf-8") as f:
            if new:
                f.write(f"角色：{task['char']}\n动作集：{task['set_file']}\n共 {task['acts']} 条\n")
            f.write(f"\n[{'、'.join(names)}]\n{text}\n")


# ---------------------------------------------------------------- 网页按钮用的接口
def _register_routes():
    from aiohttp import web
    from server import PromptServer

    @PromptServer.instance.routes.post("/wwy_action_sets/plan")
    async def plan_route(request):
        """算出任务表。freeze = 整批开始，把任务表定住；接着跑时已经定住的就不重新算"""
        d = await request.json()
        try:
            key = plan_key(d)
            if d.get("freeze"):
                kept = FROZEN.get(key) if d.get("resume") else None
                plan = kept or build_plan(**{k: d[k] for k in PLAN_KEYS})
                FROZEN.clear()
                FROZEN[key] = plan
            else:
                plan = get_plan(d)
        except Exception as e:      # noqa: BLE001  路径没填对之类，原话交给网页显示
            return web.json_response({"error": str(e)})
        names = {x[0] for it in plan for x in strip_loras(it["char"] + "," + it["action"])[1]}
        return web.json_response({
            "total": len(plan),
            "folders": len({(it["char"], it["set_file"]) for it in plan}),
            "items": [[it["char_name"], it["set"], it["act"], it["acts"]] for it in plan],
            "missing_loras": sorted(n for n in names if not find_lora(n)[0]),
        })

    @PromptServer.instance.routes.post("/wwy_action_sets/release")
    async def release_route(request):
        FROZEN.clear()
        return web.json_response({"ok": True})


_register_routes()

NODE_CLASS_MAPPINGS = {"WWYActionSets": WWYActionSets, "WWYActionLora": WWYActionLora, "WWYActionSave": WWYActionSave}
NODE_DISPLAY_NAME_MAPPINGS = {
    "WWYActionSets": "随机动作集（角色 × 动作集批量）",
    "WWYActionLora": "提示词 LoRA（认 <lora:名字:强度>，和 WebUI 一样）",
    "WWYActionSave": "保存图像（按 角色_动作集 分文件夹）",
}
WEB_DIRECTORY = "./web"
__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS", "WEB_DIRECTORY"]
