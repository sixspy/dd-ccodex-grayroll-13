import { api } from "../api.js";
const { ref, onMounted } = Vue;
export const HistoryView = {
  setup() {
    const items = ref([]); const err = ref("");
    async function reload() {
      try { items.value = (await api("/api/history")).items || []; }
      catch (e) { err.value = e.message || String(e); }
    }
    onMounted(reload);
    return { items, err, reload };
  },
  template: `
  <div class="panel">
    <h2>变更历史</h2>
    <p class="hint">同步状态：<b>已同步</b> 才是正式令牌；<b>影子草案待确认</b> 的令牌未升正，正式区零改，禁止假绿。</p>
    <div class="err" v-if="err">{{ err }}</div>
    <table>
      <thead><tr><th>时间动作</th><th>开关</th><th>环境</th><th>详情</th><th>同步状态</th><th>令牌</th><th>操作者</th></tr></thead>
      <tbody>
        <tr v-for="it in items" :key="it.id">
          <td>{{ it.action }}</td><td>{{ it.flag_key || '-' }}</td><td>{{ it.env_code || '-' }}</td>
          <td>{{ it.detail }}</td>
          <td>
            <span v-if="it.sync_state==='synced'" class="pill">已同步</span>
            <span v-else-if="it.sync_state==='shadow_draft'" class="pill danger">影子草案待确认</span>
            <span v-else class="muted">-</span>
          </td>
          <td>
            <code v-if="it.sync_token">{{ it.sync_token }}</code>
            <code v-else-if="it.draft_token" class="muted">草案:{{ it.draft_token }}</code>
            <span v-else class="muted">-</span>
          </td>
          <td>{{ it.actor }}</td>
        </tr>
      </tbody>
    </table>
    <button class="btn secondary" style="margin-top:0.7rem" @click="reload">刷新</button>
  </div>`
};
