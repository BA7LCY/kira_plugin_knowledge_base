// 样例只在本地预览中启用；正式界面走同一套读写接口。
import { reactive, ref, shallowRef } from 'vue';
import { feedbackApi } from '../feedbackApi.js';
const seed = document.querySelector('script#kb-demo-seed');
export const demo = Boolean(seed && document.querySelector('meta[name="kb-local-demo"][content="review-preview"]'));
export const sources = demo ? JSON.parse(seed.textContent) : [];
export const inbox = reactive(demo ? [
  { id: 1101, status: '待处理', label: 'OCR 把 0 认成 O', question: '这份抄录里写的是什么型号？', answer: '笔记写的是 IC-73OO，请对照原厂手册。[1][2]', feedback: '第 [2] 条把数字 0 识别成了字母 O。', cites: [['原厂手册', '型号索引.md', 0], ['无线电笔记', '抄录样本.md', 0]] },
  { id: 1102, status: '待处理', label: '天调没给出操作段', question: '7300 怎么开启天调？', answer: '可以在设备上找到 TUNER 按键，配合菜单设置使用。[1]', feedback: '我要的是具体菜单和步骤，这条只提到按键。', cites: [['原厂手册', '天调操作.md', 0]] },
  { id: 1103, status: '待处理', label: '答成了另一台机器', question: '这台机器支持多大功率？', answer: '最大输出 100W，详见手册的规格表。[1]', feedback: '我问的是 IC-7300，回答像是别的型号。', cites: [['原厂手册', '型号索引.md', 1]] },
  { id: 1104, status: '待处理', label: '找不到出处', question: '这个报错代码是什么意思？', answer: '一般是供电不足，检查电源即可。[1]', feedback: '没告诉我这条说法来自哪份资料。', cites: [] },
  { id: 1105, status: '待处理', label: '巡检记录对不上', question: '三月的巡检是谁做的？', answer: '三月由值班组完成例行巡检。[1]', feedback: '记录里写的是四月，麻烦核对。', cites: [['值班记录', '2026-03-巡检.md', 0]] },
  { id: 1106, status: '待处理', label: '频段表少了一行', question: '40 米波段的范围是多少？', answer: '参考速查表里的常用频段即可。[1]', feedback: '速查表里 40 米那一行像是被截断了。', cites: [['无线电笔记', '频段速查.md', 0]] },
  { id: 1201, status: '弱反馈', label: '回答太笼统', question: '连不上网络怎么排查？', answer: '建议按常见问答里的顺序逐项检查。[1]', feedback: '不太对，没说我这种情况该先看哪一步。', cites: [['常见问答', '连接失败.md', 0]] },
  { id: 1202, status: '弱反馈', label: '没说页码', question: '这条笔记来自哪一页？', answer: '可以参考设备说明。[1]', feedback: '只想确认页码，回答没有给。', cites: [] },
  { id: 1301, status: '待复测', label: '改过一处型号', question: '铭牌上的型号怎么写？', answer: '铭牌标注 IC-7300。[1]', feedback: '上次说错了，改进后再看一次。', cites: [['原厂手册', '型号索引.md', 0]], decision: '资料有误' },
  { id: 1401, status: '已结案', label: '只是没开音量', question: '为什么没有声音？', answer: '检查音量和静音设置。[1]', feedback: '是我这边静音了，资料没问题。', cites: [['常见问答', '连接失败.md', 1]], decision: '无需处理' },
  { id: 1402, status: '已结案', label: '检索词不合适', question: 'IC7300 说明书在哪？', answer: '在原厂手册里检索即可。[1]', feedback: '换个关键词就找到了，不是资料问题。', cites: [['原厂手册', '型号索引.md', 0]], decision: '检索问题' },
] : []);
export const editing = ref(null), drafts = reactive({}), published = reactive({});
export const lastCorrection = shallowRef(null);
export const states = { pending: '待处理', weak: '弱反馈', retest: '待复测', closed: '已结案' };
export const decisions = { content_error: '资料有误', retrieval: '检索问题', answer_style: '回答问题', no_problem: '无需处理' };
export const origins = { model_tool: '模型提出', user_via_tool: '用户提出（模型转交）', sample: '演示样例' };
export const key = s => JSON.stringify([s.kb_id, s.doc_id, s.chunk_id]);
export function citations(ticket) {
  return (ticket?.cites || []).map(([kb, doc, idx]) => sources.find(s => s.kb_name === kb && s.doc_name === doc && s.chunk_index === idx)).filter(Boolean);
}
export function editSource(src, ticket = null) {
  const known = demo ? sources.find(s => key(s) === key(src)) : null;
  editing.value = { src: { ...src, ...known }, ticket };
}
export function current(s) { return published[key(s)] ?? s.content; }
export function diff(a, b) {
  let start = 0, end = 0;
  while (start < a.length && start < b.length && a[start] === b[start]) start++;
  while (end < a.length - start && end < b.length - start && a[a.length - 1 - end] === b[b.length - 1 - end]) end++;
  return [a.slice(0, start), a.slice(start, a.length - end), b.slice(start, b.length - end), end ? a.slice(-end) : ''];
}

const code = (map, label) => Object.keys(map).find(k => map[k] === label);
const sampleTicket = t => ({ ...t,
  status: code(states, t.status), decision: code(decisions, t.decision) || '', source: 'sample',
  snapshot: { question: t.question, answer: t.answer, query: t.question, limit: 5, sources: citations(t) },
});
export const client = demo ? {
  async listing(status, page, size) {
    const counts = Object.fromEntries(Object.entries(states).map(([k, v]) => [k, inbox.filter(t => t.status === v).length]));
    const rows = inbox.filter(t => t.status === states[status]);
    return { items: rows.slice((page - 1) * size, page * size).map(sampleTicket), total: rows.length, counts };
  },
  async ticket(id) { return sampleTicket(inbox.find(t => t.id === id)); },
  async update(id, body) {
    const t = inbox.find(t => t.id === id);
    Object.assign(t, { status: states[body.status], decision: decisions[body.decision], note: body.note });
    return sampleTicket(t);
  },
  async deleteTickets(ticketIds) {
    const indexes = ticketIds.map(id => inbox.findIndex(t => t.id === id));
    if (indexes.some(i => i < 0)) throw new Error('部分工单已不存在，请刷新列表后重试。');
    for (const i of indexes.sort((a, b) => b - a)) inbox.splice(i, 1);
    return { deleted_count: indexes.length };
  },
  async get(source) {
    const content = current(source);
    return { ...source, content, revision: content };
  },
  async save(source, { text, revision, feedback_id }) {
    if (current(source) !== revision) throw Object.assign(new Error('当前正文有变更，请重新核对。'), { status: 409 });
    published[key(source)] = text;
    delete drafts[key(source)];
    const ticket = inbox.find(t => t.id === feedback_id);
    if (ticket) Object.assign(ticket, { status: states.retest, decision: decisions.content_error });
    return { ...source, content: text, revision: text, feedback_moved_to_retest: !!ticket };
  },
} : feedbackApi;
