import { api } from "../api.js";
const { ref, onMounted } = Vue;
export const StubsView = {
  setup() {
    const remote = ref(null); const exp = ref(null);
    const form = ref({ flag_id: 1, env_id: 3, use_shadow: false });
    const last = ref(null); const err = ref("");
    async function reload() {
      remote.value = await api("/api/stubs/remote-push");
      exp.value = await api("/api/stubs/experiment-bridge");
    }
    async function runPush() {
      err.value = ""; last.value = null;
      try {
        const res = await api("/api/stubs/remote-push/run", { method: "POST", body: JSON.stringify(form.value) });
        last.value = res;
        await reload();
      } catch (e) { err.value = e.message || String(e); }
    }
    async function promote(recordId) {
      err.value = "";
      try {
        const res = await api(`/api/stubs/remote-push/tokens/${recordId}/promote`, { method: "POST", body: "{}" });
        last.value = res;
        await reload();
      } catch (e) { err.value = e.message || String(e); }
    }
    async function touchExp() {
      err.value = "";
      try { await api("/api/stubs/experiment-bridge/link", { method: "POST", body: "{}" }); }
      catch (e) { err.value = e.message || String(e); }
    }
    onMounted(reload);
    return { remote, exp, form, last, err, runPush, promote, touchExp, reload };
  },
  template: `
  <div class="grid">
    <div class="panel span-7">
      <h2>远程配置推送（已接通）</h2>
      <p class="hint">正式区互斥：甲路径成功回执与同步令牌同事务双写，回写失败整笔回滚正式零增；
      乙路径先落影子令牌草案，正式令牌字段零改，确认后才升正。互斥资源「远程推送互斥」败方仅留痕并 409。</p>
      <div class="field"><label>开关ID</label><input type="number" v-model.number="form.flag_id" /></div>
      <div class="field"><label>环境ID</label><input type="number" v-model.number="form.env_id" /></div>
      <div class="field"><label><input type="checkbox" v-model="form.use_shadow" /> 乙路径：影子令牌草案（待确认升正）</label></div>
      <button class="btn" @click="runPush">执行远程推送</button>
      <div class="err" v-if="err">{{ err }}</div>
      <pre v-if="last" style="margin-top:0.8rem">{{ last }}</pre>
      <div v-if="remote" style="margin-top:0.8rem" class="muted">
        已确认正式令牌 {{ remote.confirmed_tokens }} 笔 · 影子草案 {{ remote.shadow_drafts }} 笔
      </div>
    </div>
    <div class="panel span-5">
      <h2>推送状态</h2>
      <pre>{{ remote }}</pre>
      <h2>实验平台桥接空桩</h2>
      <p class="muted">题面可点名；当前必须 501。</p>
      <pre>{{ exp }}</pre>
      <button class="btn secondary" @click="touchExp">尝试桥接</button>
    </div>
  </div>`
};
