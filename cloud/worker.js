/**
 * ClearMark 授权 Worker（Cloudflare 免费层 + KV）
 *
 * 端点：
 *   GET  /ping    健康探测
 *   POST /verify  激活码校验 + 授权下发（含机器码绑定）
 *   GET  /models  模型清单（id/名称/档位/版本/大小/下载地址/sha256）
 *   POST /usage   本地计数对账（仅记录数字）
 *
 * 安全：图片永不经过本 Worker，只处理机器码哈希、激活码、版本号、额度计数。
 */

const JSON_HEADERS = {
  "Content-Type": "application/json; charset=utf-8",
  "Access-Control-Allow-Origin": "*",   // 本地前端来自 127.0.0.1，按需收紧
  "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type",
};

// 版本档位定义（与本地 license_manager.py 的 PLAN_LIMITS 对应）
const PLANS = {
  free: { batch_max: 10, monthly_quota: 30 },
  basic: { batch_max: 50, monthly_quota: null },
  premium: { batch_max: 100, monthly_quota: null },
};
const VALID_PLANS = Object.keys(PLANS);

// 模型清单（正式发布后填真实 R2 地址与 sha256，留空仅作占位）
const MODEL_MANIFEST = [
  {
    id: "big-lama",
    name: "Big-LaMa 通用去水印",
    plan: "free",
    version: "1.0",
    size_mb: 196,
    url: "",     // TODO: 填 Cloudflare R2 公有地址
    sha256: "",  // TODO: 填真实 sha256，正式发布前不能留空
  },
  // 高级模型接入位：MAT / MI-GAN 商用协议未明确前不默认打包权重。
];

function json(body, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: JSON_HEADERS });
}

function nowSec() {
  return Math.floor(Date.now() / 1000);
}

/** 激活码规范化：去空格、转大写 */
function normalizeCode(code) {
  return String(code || "").replace(/\s+/g, "").toUpperCase();
}

/** 生成机器码哈希（前端传来的是哈希值，这里再归一化处理） */
function normalizeMachine(machineId) {
  return String(machineId || "").replace(/[^A-Za-z0-9]/g, "").toLowerCase();
}

export default {
  async fetch(request, env, ctx) {
    // CORS 预检单独处理
    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: JSON_HEADERS });
    }

    const url = new URL(request.url);
    const path = url.pathname;

    try {
      // ---------- GET /ping ----------
      if (path === "/ping" && request.method === "GET") {
        return json({ ok: true, service: "ClearMark-license", ts: nowSec() });
      }

      // ---------- POST /verify ----------
      if (path === "/verify" && request.method === "POST") {
        const body = await request.json().catch(() => ({}));
        const code = normalizeCode(body.code);
        const machineId = normalizeMachine(body.machine_id);

        if (!code || !machineId) {
          return json({ error: "激活码或机器码为空" }, 400);
        }

        // 读取码定义
        const definitionRaw = await env.CM_KV.get(`code:${code}`);
        if (!definitionRaw) {
          return json({ error: "激活码不存在" }, 403);
        }
        let definition;
        try {
          definition = JSON.parse(definitionRaw);
        } catch (e) {
          return json({ error: "激活码定义损坏" }, 500);
        }
        if (definition.active === false) {
          return json({ error: "激活码已停用", active: false }, 403);
        }
        const plan = definition.plan;
        if (!VALID_PLANS.includes(plan)) {
          return json({ error: "激活码版本非法" }, 500);
        }

        const durationDays = Number(definition.duration_days || 0);
        const offer = definition.offer || "subscription";
        const actKey = `act:${code}`;
        const actRaw = await env.CM_KV.get(actKey);
        let firstActivatedAt;

        if (actRaw) {
          // 已有激活记录：校验机器绑定
          const act = JSON.parse(actRaw);
          if (act.machine_id !== machineId) {
            return json(
              { error: "此激活码已绑定其他设备，如需更换请联系客服" },
              403
            );
          }
          firstActivatedAt = Number(act.first_activated_at || nowSec());
        } else {
          // 首次激活：写绑定记录
          firstActivatedAt = nowSec();
        }

        // 更新 last_seen（时钟回拨防护：云端以服务端时间为准）
        await env.CM_KV.put(
          actKey,
          JSON.stringify({
            machine_id: machineId,
            first_activated_at: firstActivatedAt,
            last_seen: nowSec(),
          })
        );

        // 到期计算：买断 expires_at=0；订阅按首次激活 + duration_days*86400
        const expiresAt = durationDays === 0 ? 0 : firstActivatedAt + durationDays * 86400;
        if (expiresAt !== 0 && nowSec() > expiresAt) {
          return json({ error: "激活码已过期", expires_at: expiresAt }, 403);
        }

        return json({
          ok: true,
          plan,
          offer,
          duration_days: durationDays,
          first_activated_at: firstActivatedAt,
          expires_at: expiresAt,
        });
      }

      // ---------- GET /models ----------
      if (path === "/models" && request.method === "GET") {
        return json({ models: MODEL_MANIFEST });
      }

      // ---------- POST /usage ----------
      if (path === "/usage" && request.method === "POST") {
        const body = await request.json().catch(() => ({}));
        const machineId = normalizeMachine(body.machine_id);
        if (!machineId) {
          return json({ error: "机器码为空" }, 400);
        }
        const month = new Date().toISOString().slice(0, 7); // YYYY-MM
        const key = `usage:${machineId}`;
        const raw = await env.CM_KV.get(key);
        let record = raw ? JSON.parse(raw) : {};
        if (record.month !== month) {
          record = { month, used: 0 }; // 跨月清零
        }
        const inc = Math.max(0, Math.min(1000, Number(body.count || 0))); // 只记录数字，防篡改
        record.used = Number(record.used || 0) + inc;
        record.updated_at = nowSec();
        await env.CM_KV.put(key, JSON.stringify(record));
        return json({ ok: true, used: record.used, month });
      }

      return json({ error: "Not Found" }, 404);
    } catch (err) {
      // 业务错误读出真实原因，不误报成连接失败
      return json({ error: "服务端错误: " + (err && err.message ? err.message : String(err)) }, 500);
    }
  },
};
