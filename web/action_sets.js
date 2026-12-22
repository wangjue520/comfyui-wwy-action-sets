// 随机动作集：整批 = 一张跑完再排下一张。
// 不一次性排几百个任务（队列里每个任务都带整份工作流，网页会越来越卡），也不用 ComfyUI 的列表批量（几百张图会一起堆在内存里）。
import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

const TYPE = "WWYActionSets";
const PLAN_KEYS = ["角色txt", "动作集文件夹", "每个角色抽几套", "排除动作集", "抽取种子"];
const POLL_MS = 10000;

let batch = null;   // { node, index, total, items, promptId, waiting }

const widget = (node, name) => (node.widgets || []).find((w) => w.name === name);
const get = (node, name) => widget(node, name)?.value;

function set(node, name, value) {
    const w = widget(node, name);
    if (!w) return;
    w.value = value;
    w.callback?.(value, app.canvas, node);
    node.setDirtyCanvas?.(true, true);
}

function status(node, text) {
    set(node, "进度", text);
}

function toast(severity, detail) {
    app.extensionManager?.toast?.add({ severity, summary: "随机动作集", detail, life: severity === "error" ? 15000 : 6000 });
}

async function post(path, body) {
    const r = await api.fetchApi(path, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}),
    });
    if (!r.ok) throw new Error(`${path} ${r.status}`);
    return r.json();
}

function askPlan(node, extra) {
    const body = { ...extra };
    for (const k of PLAN_KEYS) body[k] = get(node, k);
    return post("/wwy_action_sets/plan", body);
}

const line = (b, i) => {
    const [char, name, act, acts] = b.items[i - 1];
    return `${i} / ${b.total}　${char} × ${name}　第 ${act} / ${acts} 条`;
};

function finish(text, severity) {
    const b = batch;
    batch = null;
    if (!b) return;
    clearInterval(b.timer);
    post("/wwy_action_sets/release").catch(() => {});
    status(b.node, text);
    if (severity) toast(severity, text);
}

async function start(node, resume) {
    if (batch) return toast("warn", "已经在跑了。要重来，先点「⏹ 停止」。");
    if (node.mode !== 0) return toast("warn", "这一组现在是关着的，先在功能开关里打开。");
    if (!resume) {
        if (!get(node, "固定抽取结果")) set(node, "抽取种子", Math.floor(Math.random() * 4294967295));
        set(node, "第几张", 1);
    }
    const b = (batch = { node, index: Number(get(node, "第几张")) || 1, promptId: null });
    let plan;
    try {
        plan = await askPlan(node, { freeze: true, resume });
    } catch (e) {
        plan = { error: `${e.message || e}` };
    }
    if (batch !== b) return;
    if (plan.error) return finish(plan.error, "error");
    if (b.index > plan.total) return finish(`一共只有 ${plan.total} 张，「第几张」填了 ${b.index}`, "error");
    b.total = plan.total;
    b.items = plan.items;
    if (plan.missing_loras.length) toast("warn", `找不到这些 LoRA，会跳过：${plan.missing_loras.join("、")}`);
    toast("info", `${plan.folders} 个文件夹，共 ${plan.total} 张${resume ? `，从第 ${b.index} 张接着跑` : ""}`);
    b.timer = setInterval(poll, POLL_MS);
    next();
}

async function next() {
    const b = batch;
    if (!b) return;
    if (b.index > b.total) return finish(`跑完了，共 ${b.total} 张`, "success");
    // 切到别的工作流时画布上的节点会被整个换掉，这时排队会排错工作流
    if (app.graph.getNodeById(b.node.id) !== b.node) return finish(`停在第 ${b.index} 张：工作流被切走了`, "warn");
    b.promptId = null;
    b.waiting = true;
    set(b.node, "第几张", b.index);
    status(b.node, `正在跑 ${line(b, b.index)}`);
    try {
        await app.queuePrompt(0, 1);
    } catch (e) {
        console.error("[随机动作集]", e);
    }
    if (batch !== b) return;
    b.waiting = false;
    if (!b.promptId) finish(`停在第 ${b.index} 张：没能排进队列，看网页上的报错`, "error");
    else if (b.early) settle(b.early.kind, b.early.id);
}

function settle(kind, id) {
    const b = batch;
    if (!b) return;
    if (b.waiting) {        // 全是缓存时可能比 queuePrompt 返回得还早，先记下
        b.early = { kind, id };
        return;
    }
    b.early = null;
    if (id !== b.promptId) return;
    b.promptId = null;
    if (kind === "ok") {
        b.index += 1;
        next();
    } else if (kind === "stop") {
        finish(`停在第 ${b.index} 张：被中断了。点「↻ 接着跑」从这张继续`, "info");
    } else {
        finish(`停在第 ${b.index} 张：出错了。处理好后点「↻ 接着跑」`, "error");
    }
}

// 兜底：网页和 ComfyUI 的连接断过一下，完成的消息会丢，隔一会儿查一次历史
async function poll() {
    const id = batch?.promptId;
    if (!id || batch.waiting) return;
    try {
        const h = (await (await api.fetchApi(`/history/${id}`)).json())[id];
        if (!h?.status) return;
        const interrupted = (h.status.messages || []).some((m) => m[0] === "execution_interrupted");
        settle(h.status.completed ? "ok" : interrupted ? "stop" : "error", id);
    } catch (e) { /* ComfyUI 正忙或在重启，下次再查 */ }
}

app.registerExtension({
    name: "wwy.ActionSets",
    async setup() {
        // 记下整批里每一张的任务编号
        const queue = api.queuePrompt;
        api.queuePrompt = async function (number, data, ...rest) {
            const r = await queue.call(this, number, data, ...rest);
            const n = batch?.waiting && data?.output?.[String(batch.node.id)];
            if (n && n.class_type === TYPE && n.inputs["第几张"] === batch.index) batch.promptId = r?.prompt_id;
            return r;
        };
        api.addEventListener("execution_success", (e) => settle("ok", e.detail?.prompt_id));
        api.addEventListener("execution_error", (e) => settle("error", e.detail?.prompt_id));
        api.addEventListener("execution_interrupted", (e) => settle("stop", e.detail?.prompt_id));
    },
    async beforeRegisterNodeDef(nodeType, nodeData) {
        if (nodeData.name !== TYPE) return;
        const created = nodeType.prototype.onNodeCreated;
        nodeType.prototype.onNodeCreated = function () {
            const r = created?.apply(this, arguments);
            const node = this;
            const button = (label, fn) => {
                const w = node.addWidget("button", label, null, fn);
                w.serialize = false;
                w.options = { ...w.options, serialize: false };
            };
            button("▶ 从头跑整批", () => start(node, false));
            button("↻ 接着跑（从「第几张」开始）", () => start(node, true));
            button("⏹ 停止（跑完手上这张）", () => {
                if (batch?.node !== node || !batch.total) return;
                const { index, total } = batch;
                finish(`停了，手上的第 ${index} 张会跑完`, "info");
                if (index < total) set(node, "第几张", index + 1);      // 接着跑就从下一张开始
            });
            button("🔍 看看这一批有多少张", async () => {
                if (batch) return;
                try {
                    const p = await askPlan(node);
                    const i = Number(get(node, "第几张")) || 1;
                    status(node, p.error || `${p.folders} 个文件夹，共 ${p.total} 张` +
                        (i <= p.total ? `　现在：${line(p, i)}` : ""));
                } catch (e) {
                    status(node, `${e.message || e}`);
                }
            });
            const s = node.addWidget("text", "进度", "还没开始", () => {});
            s.serialize = false;
            s.options = { ...s.options, serialize: false };
            return r;
        };
        const removed = nodeType.prototype.onRemoved;
        nodeType.prototype.onRemoved = function () {
            if (batch?.node === this) finish(`停在第 ${batch.index} 张：工作流被切走了`, "warn");
            return removed?.apply(this, arguments);
        };
    },
});
