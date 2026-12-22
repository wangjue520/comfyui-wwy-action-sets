// 提示词里的 <lora:名字:强度>：
//   1. 在多行提示词框里打「<」弹出 LoRA 列表，接着打字筛选，回车 / Tab / 点一下插入
//   2. 跑完在「提示词 LoRA」节点上显示挂上了哪些、哪些没找到
import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

const TYPE = "WWYActionLora";
const MAX = 200;
const OPEN = /<(?:l(?:o(?:r(?:a(?::([^<>:\n]*))?)?)?)?|([^<>:\n]*))$/i;     // 光标前面是「<」「<lora:」「<名字」

let names = [];         // 不带扩展名的相对路径
let loaded = 0;
let box = null;         // { el, area, from, items, pick }
let lastMissing = "";

async function loadNames() {
    if (Date.now() - loaded < 15000) return;
    loaded = Date.now();
    try {
        const j = await (await api.fetchApi("/object_info/LoraLoader")).json();
        names = j.LoraLoader.input.required.lora_name[0].map((n) => n.replace(/\.[^./\\]+$/, "").replaceAll("\\", "/"));
    } catch (e) {
        console.warn("[提示词 LoRA] 读不到 LoRA 列表", e);
    }
}

const base = (n) => n.split("/").pop();
// 文件名没有重名就只写文件名（和 WebUI 一样），重名才带上文件夹
const tagName = (n) => (names.filter((x) => base(x) === base(n)).length > 1 ? n : base(n));

function close() {
    box?.el.remove();
    box = null;
}

function insert(name) {
    const { area, from } = box;
    close();
    area.focus();
    area.setSelectionRange(from, area.selectionStart);
    const text = `<lora:${tagName(name)}:1>`;
    // insertText 能用 Ctrl+Z 撤销；浏览器不支持时直接改
    if (!document.execCommand("insertText", false, text)) {
        area.setRangeText(text, area.selectionStart, area.selectionEnd, "end");
        area.dispatchEvent(new Event("input", { bubbles: true }));
    }
}

function mark(k) {
    const rows = [...box.el.children];
    box.pick = (k + rows.length) % rows.length;
    rows.forEach((r, i) => { r.style.background = i === box.pick ? "#3f789e" : ""; });
    rows[box.pick].scrollIntoView({ block: "nearest" });
}

async function update(area) {
    const m = OPEN.exec(area.value.slice(0, area.selectionStart));
    if (!m || !app.graph?._nodes?.some((n) => n.type === TYPE)) return close();
    await loadNames();
    if (document.activeElement !== area) return close();
    const words = (m[1] ?? m[2] ?? "").toLowerCase().split(/\s+/).filter(Boolean);
    const items = names.filter((n) => words.every((w) => n.toLowerCase().includes(w))).slice(0, MAX);
    close();
    if (!items.length) return;
    const el = document.createElement("div");
    el.className = "wwy-lora-list";
    const r = area.getBoundingClientRect();
    const below = window.innerHeight - r.bottom > 260;
    Object.assign(el.style, {
        position: "fixed", zIndex: 99999, left: `${Math.max(4, r.left)}px`, minWidth: "260px", maxWidth: "560px", maxHeight: "250px",
        overflowY: "auto", background: "#222", color: "#ddd", border: "1px solid #555", borderRadius: "4px", font: "13px sans-serif",
        ...(below ? { top: `${r.bottom + 2}px` } : { bottom: `${window.innerHeight - r.top + 2}px` }),
    });
    for (const n of items) {
        const row = document.createElement("div");
        row.textContent = n;
        Object.assign(row.style, { padding: "4px 8px", cursor: "pointer", whiteSpace: "nowrap" });
        row.addEventListener("pointerdown", (e) => { e.preventDefault(); e.stopPropagation(); insert(n); });
        el.append(row);
    }
    document.body.append(el);
    box = { el, area, from: m.index, items, pick: 0 };
    mark(0);
}

function onKey(e) {
    if (!box || e.target !== box.area || e.isComposing) return;
    if (e.key === "ArrowDown") mark(box.pick + 1);
    else if (e.key === "ArrowUp") mark(box.pick - 1);
    else if ((e.key === "Enter" && !e.ctrlKey && !e.metaKey) || e.key === "Tab") insert(box.items[box.pick]);
    else if (e.key === "Escape") close();
    else return;
    e.preventDefault();
    e.stopImmediatePropagation();
}

app.registerExtension({
    name: "wwy.PromptLora",
    setup() {
        document.addEventListener("input", (e) => {
            if (e.target?.tagName === "TEXTAREA" && !e.isComposing) update(e.target);
        }, true);
        window.addEventListener("keydown", onKey, true);
        document.addEventListener("pointerdown", (e) => { if (box && !box.el.contains(e.target)) close(); }, true);
        document.addEventListener("focusout", (e) => { if (box && e.target === box.area) close(); }, true);
        document.addEventListener("wheel", (e) => { if (box && !box.el.contains(e.target)) close(); }, true);
    },
    async beforeRegisterNodeDef(nodeType, nodeData) {
        if (nodeData.name !== TYPE) return;
        const created = nodeType.prototype.onNodeCreated;
        nodeType.prototype.onNodeCreated = function () {
            const r = created?.apply(this, arguments);
            const w = this.addWidget("text", "挂上的", "（还没运行）", () => {});
            w.serialize = false;
            w.options = { ...w.options, serialize: false };
            return r;
        };
        const executed = nodeType.prototype.onExecuted;
        nodeType.prototype.onExecuted = function (out) {
            executed?.apply(this, arguments);
            const w = this.widgets?.find((x) => x.name === "挂上的");
            if (w && out?.wwy_loras) {
                w.value = out.wwy_loras[0];
                w.callback?.(w.value);
                this.setDirtyCanvas?.(true, true);
            }
            // 整批跑的时候同一个问题只提醒一次
            const miss = (out?.wwy_missing || []).join("\n");
            if (miss && miss !== lastMissing) {
                app.extensionManager?.toast?.add({ severity: "warn", summary: "提示词 LoRA：没挂上", detail: miss, life: 10000 });
            }
            lastMissing = miss;
        };
    },
});
